#!/usr/bin/env python3
"""Supervise the worker and its run-scoped review service inside the capsule."""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

import background_watch
import resource_client
from review import Reviews
from review_snapshot import atomic_json, git, text
from agent_cli import PROVIDERS, has_credentials
from run_settings import REVIEW_ENV


def progress(text, end="\n"):
    """A shutdown step for the person at the terminal; never fail the exit over it."""
    if not sys.stderr.isatty():
        return  # batch runs: nobody is watching, keep stderr.log free of it
    try:
        sys.stderr.write(text + end)
        sys.stderr.flush()
    except OSError:
        pass


def worker_start(repo):
    """The commit and working-tree state the worker starts from, for the review base.

    Nothing here may stop the session from starting: a file name that is not UTF-8 is kept
    visible with backslash escapes, and a missing or failing Git means a run without a commit.
    """
    try:
        return {
            "head": git(repo, "rev-parse", "HEAD"),
            "status": text(git(repo, "status", "--porcelain=v1", "-z", binary=True)),
            "recorded_at": time.time(),
        }
    except (subprocess.SubprocessError, OSError, ValueError):
        return {
            "head": None,
            "status": None,
            "recorded_at": time.time(),
            "error": "No committed Git repository; reviews capture only the brief and the included files",
        }


def update_antigravity_mcp_environment(path, server):
    """agy reads MCP servers only from ~/.gemini/config/mcp_config.json; keep the user's others."""
    try:
        document = json.loads(path.read_text())
    except (OSError, ValueError):
        document = {}
    if not isinstance(document, dict) or not isinstance(document.get("mcpServers"), dict):
        document = {"mcpServers": {}}
    document["mcpServers"]["cross-review"] = server
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, document)


def update_review_mcp(path, server):
    """Set the cross-review entry of the run's review-mcp.json and keep the servers run_settings
    registered beside it (the delegate server); a missing file starts empty."""
    try:
        document = json.loads(path.read_text())
    except FileNotFoundError:
        document = {"mcpServers": {}}
    if not isinstance(document, dict) or not isinstance(document.get("mcpServers"), dict):
        raise ValueError(f"{path} has no mcpServers object")  # noqa: TRY004 -- invalid file content
    document["mcpServers"]["cross-review"] = server
    atomic_json(path, document)


def update_codex_mcp_environment(path, environment):
    """Replace per-allocation connection settings without duplicating TOML tables."""
    text = path.read_text()
    document = tomllib.loads(text)
    current = document.get("mcp_servers", {}).get("cross-review", {}).get("env", {})
    values = {**current, **environment}
    if any(not isinstance(value, str) for value in values.values()):
        raise ValueError("Cross-review MCP environment values must be strings")

    def complete_prefix(offset):
        try:
            tomllib.loads(text[:offset])
            return True
        except tomllib.TOMLDecodeError:
            return False

    # A line resembling a header may be inside a multiline string or array.
    # Let the TOML parser distinguish it, and retain array tables as boundaries.
    headers = [
        header
        for header in re.finditer(
            r"(?m)^[ \t]*\[[^\n]+\][ \t]*(?:#[^\n]*)?(?:\n|$)", text
        )
        if complete_prefix(header.start())
    ]
    env_span = parent_span = None
    for index, header in enumerate(headers):
        if header.group().lstrip().startswith("[["):
            continue
        parsed = tomllib.loads(header.group())
        server = parsed.get("mcp_servers", {}).get("cross-review", {})
        end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
        if server == {"env": {}}:
            env_span = (header.start(), end)
            break
        if server == {} and "cross-review" in parsed.get("mcp_servers", {}):
            parent_span = (header.end(), end)
    if env_span:
        text = text[: env_span[0]] + text[env_span[1] :]
    elif parent_span:
        # TOML permits an inline env table or dotted env keys in the parent.
        start, end = parent_span
        body = text[start:end]
        assignments = list(
            re.finditer(
                r"(?m)^[ \t]*(?:env|\"env\"|'env')(?:\.[^=\n]+)?[ \t]*=[^\n]*(?:\n|$)",
                body,
            )
        )
        for assignment in reversed(assignments):
            if not complete_prefix(start + assignment.start()):
                continue
            stop = assignment.end()
            while stop < len(body) and not complete_prefix(start + stop):
                newline = body.find("\n", stop)
                stop = newline + 1 if newline >= 0 else len(body)
            body = body[: assignment.start()] + body[stop:]
        text = text[:start] + body + text[end:]
    text = text.rstrip() + "\n\n[mcp_servers.cross-review.env]\n"
    text += "".join(
        json.dumps(key, ensure_ascii=False)
        + " = "
        + json.dumps(value, ensure_ascii=False)
        + "\n"
        for key, value in values.items()
    )
    tomllib.loads(text)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(text)
        temporary.replace(path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def stop_delegations(announce):
    """Stop the delegation service before the container closes, so that a running turn records its patch as
    interrupted (delegate.end_session), and with announce report how many were interrupted (the host lists them
    with their patches after the container exits); a failure is reported but never fails the exit."""
    started = time.monotonic()
    if announce:
        progress("  委任サービスを停止しています…", end="")
    try:
        # Imported here: a fault in the delegation runtime must not keep cross-review from starting.
        import delegate

        interrupted = delegate.end_session()
    except Exception as error:  # noqa: BLE001 -- the rest of the clean-up must still run
        if announce:
            progress(" 失敗")
        try:
            sys.stderr.write("agentrun: 委任サービスを停止できませんでした: " + type(error).__name__ + ": "
                             + str(error) + "\n")
        except OSError:
            pass
        return
    if not announce:
        return
    progress(" " + ("使っていません" if interrupted is None else f"完了（{time.monotonic() - started:.1f} 秒）"))
    if interrupted:
        progress("  委任した作業 " + str(len(interrupted)) + " 件を中断しました（パッチは終了後に表示します）")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", required=True, choices=PROVIDERS)
    parser.add_argument("--run-dir", type=Path, default=Path("/runs"))
    parser.add_argument("--workspace", type=Path, default=Path("/workspace"))
    parser.add_argument(
        "--reviewer-store", type=Path, default=Path("/reviewer-sessions")
    )
    parser.add_argument("--cache-dir", type=Path, default=Path("/cache"))
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    run, repo = args.run_dir.resolve(), args.workspace.resolve()
    runtime_source = Path(__file__).resolve().parent
    runtime = Path(tempfile.mkdtemp(prefix="agentrun-review-", dir="/tmp"))
    endpoint = runtime / "review.sock"
    env = dict(
        os.environ,
        AGENT_REVIEW_SOCKET=str(endpoint),
        AGENTRUN_ROLE="worker",
        UV_CACHE_DIR=str(args.cache_dir / "uv"),
        PATH=str(runtime_source) + ":" + os.environ["PATH"],
    )
    if resource_client.announce():
        env["AGENTRUN_RESOURCE_HOLD"] = "1"
    # --cleanenv drops host variables; recover only the saved review settings.
    launch_file = run / "launch.json"
    if launch_file.is_file():
        launch = json.loads(launch_file.read_text())
        if launch.get("role") == "orchestrator":
            if (run / "overseer.json").exists():
                raise ValueError("An overseer cannot orchestrate")
            env["AGENTRUN_ROLE"] = "orchestrator"
        values = launch.get("review_env", {})
        env.update({key: value for key, value in values.items()
                    if key in REVIEW_ENV and isinstance(value, str)})
    env.setdefault("MCP_TIMEOUT", "120000")
    baseline = ({"head": None, "status": None, "recorded_at": time.time()}
                if env["AGENTRUN_ROLE"] == "orchestrator" else worker_start(repo))
    atomic_json(run / "reviews/worker-start.json", baseline)
    atomic_json(
        run / "reviews/auth-readiness.json",
        {provider: has_credentials(Path.home(), provider, env) for provider in PROVIDERS},
    )
    session = json.loads((run / "session.json").read_text())
    config = {
        "run": str(run),
        "repo": str(repo),
        "primary_agent": args.agent,
        "orchestrator": env["AGENTRUN_ROLE"] == "orchestrator",
        "worker_home": str(Path.home()),
        "reviewer_store": str(args.reviewer_store.resolve()),
        "installer": str(runtime_source / "install-agent.sh"),
        "cache": str(args.cache_dir / "review-cli"),
        "baseline": baseline,
        "mode": session["mode"],
        "run_id": session.get("run_id", run.name),
        "session_key": session.get("session_key"),
    }
    # Settings are named after the reviewer provider, not the worker provider.
    config["reviewer_settings"] = {
        provider: {key: env["AGENT_REVIEW_" + provider.upper() + "_" + key.upper()]
                   for key in ("model", "effort")
                   if env.get("AGENT_REVIEW_" + provider.upper() + "_" + key.upper())}
        for provider in PROVIDERS if provider != args.agent}
    if env.get("AGENT_REVIEW_ACTIVE_TIMEOUT"):
        config["active_timeout"] = int(env["AGENT_REVIEW_ACTIVE_TIMEOUT"])
    # Slurm owns the allocation lifetime, including extensions after startup.
    mcp_environment = {
        "AGENT_REVIEW_SOCKET": str(endpoint),
        "UV_CACHE_DIR": str(args.cache_dir / "uv"),
    }
    mcp_config = {
        "mcpServers": {
            "cross-review": {
                "command": str(runtime_source / "agent-review"),
                "args": ["mcp"],
                "env": mcp_environment,
            }
        }
    }
    update_review_mcp(run / "container_config/review-mcp.json", mcp_config["mcpServers"]["cross-review"])
    if args.agent == "codex":
        update_codex_mcp_environment(
            Path.home() / ".codex/config.toml", mcp_environment
        )
    elif args.agent == "antigravity":
        update_antigravity_mcp_environment(
            Path.home() / ".gemini/config/mcp_config.json", mcp_config["mcpServers"]["cross-review"]
        )
    atomic_json(runtime / "config.json", config)
    # Detached helpers must never inherit the worker's terminal streams.
    # Their diagnostics can arrive after the foreground UI or srun has exited.
    service_log = run / "live/review_service.log"
    service_log.parent.mkdir(parents=True, exist_ok=True)
    with service_log.open("a") as log:
        service = subprocess.Popen(
            [
                sys.executable,
                str(runtime_source / "review.py"),
                str(runtime / "config.json"),
                str(endpoint),
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    worker = None
    notifications = None
    interrupted = [None]

    def interrupted_handler(signum, _frame):
        # A terminal interrupt is already delivered to the foreground worker.
        # Keep the service alive while the CLI handles its normal Ctrl+C UI.
        if signum == signal.SIGINT and sys.stdin.isatty():
            return
        interrupted[0] = signum
        if worker and worker.poll() is None:
            worker.send_signal(signum)

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, interrupted_handler)
    try:
        deadline = time.monotonic() + 10
        while not endpoint.exists():
            if (
                service.poll() is not None
                or time.monotonic() > deadline
                or interrupted[0]
            ):
                raise RuntimeError(f"Review service failed to start; see {service_log}")
            time.sleep(0.05)
        worker = subprocess.Popen(command, env=env)
        notifications = background_watch.start(run)
        while worker.poll() is None:
            if interrupted[0] is not None:
                try:
                    worker.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    worker.kill()
            time.sleep(0.05)
        return worker.returncode if worker.returncode >= 0 else 128 - worker.returncode
    finally:
        if notifications is not None:
            notifications.stopping.set()
        started = time.monotonic()
        if worker is not None:
            # The host side waits for this marker to tell "container is closing" from "agent still running".
            try:
                (run / "live/agent_exited.txt").write_text(time.strftime("%Y-%m-%dT%H:%M:%S%z\n"))
            except OSError:
                pass
            progress("\r\nagentrun: エージェントが終了しました。後片付けをしています（Ctrl+C は効きません。数十秒お待ちください）")
            progress("  相互監査サービスを停止しています（最大 15 秒）…", end="")
        service.terminate()
        try:
            service.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(service.pid, signal.SIGKILL)
            service.wait(timeout=2)
        # Recover recorded children and incomplete states even if the service
        # was SIGKILLed and could not run its own finally block.
        Reviews(config).close()
        shutil.rmtree(runtime, ignore_errors=True)
        if worker is not None:
            progress(f" 完了（{time.monotonic() - started:.1f} 秒）")
        stop_delegations(worker is not None)
        if worker is not None:
            progress("  コンテナと Slurm のステップを閉じています（ジョブはそのまま）…"
                     if os.environ.get("AGENTRUN_SHARED_JOB") == "1" else "  コンテナと Slurm のジョブを閉じています…")


if __name__ == "__main__":
    sys.exit(main())
