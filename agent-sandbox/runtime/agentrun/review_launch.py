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

from review import Reviews
from review_snapshot import atomic_json, git, text
from agent_cli import CREDENTIALS, PROVIDERS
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

    The commit is read on its own: a slow or failing `git status` (a large untracked tree on a
    network file system) must not make the run look as if it had no commit, which would move the
    review base to the first commit. Nothing here may stop the session from starting.
    """
    baseline = {"head": None, "status": None, "recorded_at": time.time()}
    try:
        baseline["head"] = git(repo, "rev-parse", "HEAD")
    except (subprocess.SubprocessError, OSError, ValueError):
        baseline["error"] = "No committed Git repository; reviews capture only the brief and the included files"
        return baseline
    try:
        baseline["status"] = text(git(repo, "status", "--porcelain=v1", "-z", binary=True))
    except (subprocess.SubprocessError, OSError, ValueError) as error:
        baseline["status_error"] = "git status failed at worker start: " + str(error)[:500]
    return baseline


def active_timeout(value):
    """AGENT_REVIEW_ACTIVE_TIMEOUT in seconds, or None (with a note) when it is not a whole number."""
    if value is None or not value.strip():
        return None
    if re.fullmatch(r"[0-9]+", value.strip()):
        return int(value.strip())
    try:
        sys.stderr.write(
            f"agentrun: AGENT_REVIEW_ACTIVE_TIMEOUT={value!r} は秒数（0 以上の整数）ではないため使いません。"
            "相互監査の CLI 呼び出しには時間の上限を付けずに続けます。\n")
    except OSError:
        pass
    return None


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
    # --cleanenv drops host variables; recover only the saved review settings.
    launch_file = run / "launch.json"
    if launch_file.is_file():
        values = json.loads(launch_file.read_text()).get("review_env", {})
        env.update({key: value for key, value in values.items()
                    if key in REVIEW_ENV and isinstance(value, str)})
    env.setdefault("MCP_TIMEOUT", "120000")
    baseline = worker_start(repo)
    atomic_json(run / "reviews/worker-start.json", baseline)
    atomic_json(
        run / "reviews/auth-readiness.json",
        {
            "codex": (Path.home() / ".codex/auth.json").is_file()
            or bool(env.get("OPENAI_API_KEY") or env.get("CODEX_API_KEY")),
            "claude": (Path.home() / ".claude/.credentials.json").is_file()
            or bool(
                env.get("ANTHROPIC_API_KEY")
                or env.get("ANTHROPIC_AUTH_TOKEN")
                or env.get("CLAUDE_CODE_OAUTH_TOKEN")
            ),
            "antigravity": (Path.home() / CREDENTIALS["antigravity"][0]).is_file(),
        },
    )
    session = json.loads((run / "session.json").read_text())
    config = {
        "run": str(run),
        "repo": str(repo),
        "primary_agent": args.agent,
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
    timeout = active_timeout(env.get("AGENT_REVIEW_ACTIVE_TIMEOUT"))
    if timeout is not None:
        config["active_timeout"] = timeout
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
    atomic_json(run / "container_config/review-mcp.json", mcp_config)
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
            if interrupted[0] is not None:
                return 128 + interrupted[0]
            if service.poll() is not None or time.monotonic() > deadline:
                # The session is what the person asked for; the review service is a helper. Start
                # the worker without it (agent-review then reports that the service is not running)
                # rather than lose the allocation, and say so once.
                try:
                    sys.stderr.write(
                        "agentrun: 相互監査サービスの起動を確認できませんでした（相互監査は使えない可能性があります）。"
                        f"エージェントはこのまま起動します。詳細: {service_log}\n")
                    sys.stderr.flush()
                except OSError:
                    pass
                break
            time.sleep(0.05)
        worker = subprocess.Popen(command, env=env)
        while worker.poll() is None:
            if interrupted[0] is not None:
                try:
                    worker.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    worker.kill()
            time.sleep(0.05)
        return worker.returncode if worker.returncode >= 0 else 128 - worker.returncode
    finally:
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
        # was SIGKILLed and could not run its own finally block. A failure here is logged; the
        # temporary folder is still removed and the worker's exit code is kept.
        try:
            Reviews(config).close()
        except Exception as error:  # noqa: BLE001 -- clean-up must not replace the worker's result
            try:
                with service_log.open("a") as log:
                    log.write(f"review_launch: final review clean-up failed: {error}\n")
            except OSError:
                pass
        shutil.rmtree(runtime, ignore_errors=True)
        if worker is not None:
            progress(f" 完了（{time.monotonic() - started:.1f} 秒）")
            progress("  コンテナと Slurm のステップを閉じています（ジョブはそのまま）…"
                     if os.environ.get("AGENTRUN_SHARED_JOB") == "1" else "  コンテナと Slurm のジョブを閉じています…")


if __name__ == "__main__":
    sys.exit(main())
