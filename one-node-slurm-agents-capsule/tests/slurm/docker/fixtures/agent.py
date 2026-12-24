#!/usr/bin/env python3
"""Offline CLI boundary with native transcripts; never calls a model service."""

import copy
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import tomllib
import tty
import uuid
from pathlib import Path

AGENT = Path(sys.argv[0]).name
ARGS = sys.argv[1:]
assert AGENT in ("codex", "claude", "agy"), AGENT
# agentrun's name for the agent; Antigravity's CLI is called agy.
PROVIDER = "antigravity" if AGENT == "agy" else AGENT
HOME = Path.home()
AGY = HOME / ".gemini/antigravity-cli"
CREDENTIAL = HOME / {
    "codex": ".codex/auth.json",
    "claude": ".claude/.credentials.json",
    "agy": ".gemini/antigravity-cli/antigravity-oauth-token",
}[AGENT]
# Where each CLI keeps native conversations (agy: one brain/<id> directory each).
NATIVE = {"codex": HOME / ".codex/sessions", "claude": HOME / ".claude/projects", "agy": AGY / "brain"}[AGENT]


def option(*names):
    return next((ARGS[ARGS.index(name) + 1] for name in names if name in ARGS), None)


def emit_result(ident, result):
    if AGENT == "codex":
        Path(ARGS[ARGS.index("-o") + 1]).write_text(json.dumps(result))
        print(json.dumps({"type": "thread.started", "thread_id": ident}))
        print(json.dumps({"type": "turn.completed"}))
    elif AGENT == "agy":
        print(json.dumps({"event": "init", "conversation_id": ident, "init": {"cwd": str(Path.cwd())}}))
        print(json.dumps({"event": "result", "result": {"conversation_id": ident, "status": "SUCCESS",
                                                        "structured_output": result}}))
    else:
        print(
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "session_id": ident,
                    "structured_output": result,
                }
            )
        )


def transcript(ident, prompt, answer):
    if AGENT == "codex":
        path = HOME / f".codex/sessions/2026/10/21/rollout-{ident}.jsonl"
        records = [
            {
                "type": "session_meta",
                "payload": {"id": ident, "cwd": str(Path.cwd()), "source": "cli"},
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": prompt}],
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "exec_command",
                    "call_id": "fixture-command",
                    "arguments": json.dumps({"cmd": "printf offline-output"}),
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call_output",
                    "call_id": "fixture-command",
                    "output": "offline-output",
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": answer}],
                },
            },
        ]
    elif AGENT == "agy":
        # agy 1.5: steps in conversations/<id>.db, the readable log in brain/<id>/.
        path = AGY / "brain" / ident / ".system_generated/logs/transcript.jsonl"
        start = len(path.read_text().splitlines()) if path.exists() else 0
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        records = [
            {"step_index": start, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "created_at": stamp, "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>"},
            {"step_index": start + 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
             "created_at": stamp, "thinking": "fixture thought",
             "tool_calls": [{"name": "run_command", "args": {"CommandLine": "printf offline-output"}}]},
            {"step_index": start + 2, "source": "MODEL", "type": "GENERIC", "status": "DONE",
             "created_at": stamp, "content": "offline-output"},
            {"step_index": start + 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
             "created_at": stamp, "content": answer},
        ]
        (AGY / "conversations").mkdir(parents=True, exist_ok=True)
        (AGY / "conversations" / f"{ident}.db").touch()
    else:
        path = HOME / f".claude/projects/-workspace/{ident}.jsonl"
        records = [
            {
                "sessionId": ident,
                "cwd": str(Path.cwd()),
                "type": "user",
                "message": {"role": "user", "content": prompt},
            },
            {
                "sessionId": ident,
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "fixture-command",
                            "name": "Bash",
                            "input": {"command": "printf offline-output"},
                        }
                    ],
                },
            },
            {
                "sessionId": ident,
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "fixture-command",
                            "content": "offline-output",
                        }
                    ],
                },
            },
            {
                "sessionId": ident,
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": answer}],
                },
            },
        ]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        stream.writelines(json.dumps(entry) + "\n" for entry in records)
    return path


if AGENT == "agy" and ARGS == [] and "AGENTRUN_ROLE" not in os.environ:
    # agy has no login subcommand: agentrun opens it, and you sign in on its first screen.
    assert Path("/etc/capsule-test-cluster").exists()
    CREDENTIAL.parent.mkdir(parents=True, exist_ok=True)
    CREDENTIAL.write_text('{"synthetic":"offline-login"}')
    CREDENTIAL.chmod(0o600)
    (AGY / "installation_id").write_text("offline-installation\n")
    print("SYNTHETIC_LOGIN_OK")
    raise SystemExit(0)

if ARGS in (["login"], ["login", "--device-auth"], ["auth", "login"]):
    assert Path("/etc/capsule-test-cluster").exists()
    CREDENTIAL.parent.mkdir(parents=True, exist_ok=True)
    CREDENTIAL.write_text('{"synthetic":"offline-login"}')
    CREDENTIAL.chmod(0o600)
    if AGENT == "claude":
        (HOME / ".claude.json").write_text('{"hasCompletedOnboarding":true}')
        (HOME / ".claude.json").chmod(0o600)
    print("SYNTHETIC_LOGIN_OK")
    raise SystemExit(0)

if AGENT == "codex":
    temporary = HOME / ".codex/tmp"
    assert temporary.is_symlink() and temporary.is_dir(), temporary
    assert temporary.stat().st_dev == Path("/tmp").stat().st_dev
    assert temporary.stat().st_dev != HOME.stat().st_dev
    assert temporary.stat().st_mode & 0o777 == 0o700
if ARGS == ["--version"]:
    print(f"{AGENT} capsule-test-1")
    raise SystemExit(0)
if "--help" in ARGS:
    print(
        "--json --output-schema --ignore-user-config --ignore-rules --restricted --safe-mode "
        "--tools --strict-mcp-config --permission-prompts --json-schema "
        "--dangerously-bypass-approvals-and-sandbox --dangerously-bypass-hook-trust --skip-git-repo-check "
        "--dangerously-skip-permissions --output-format --setting-sources --settings --resume --plugin-dir",
        # agy prints its usage to stderr.
        file=sys.stderr if AGENT == "agy" else sys.stdout,
    )
    if AGENT == "agy":
        print("--output-format --conversation --settings --disable-slash-commands --print-timeout "
              "--input-format", file=sys.stderr)
    raise SystemExit(0)

if ARGS and ARGS[0] == "sandbox":
    assert 'sandbox_mode="read-only"' in ARGS
    # Reproduce the nested bind failure only for the orchestrator's captured investigation.
    if Path("source/code.py").is_file() and "hashes" in json.loads(Path("manifest.json").read_text()):
        print("bwrap: Can't bind mount /oldroot/ on /newroot/: Invalid argument", file=sys.stderr)
        raise SystemExit(1)
    print("CAPSULE_REVIEW_SANDBOX_READ_ONLY_OK")
    raise SystemExit(0)

if os.environ.get("AGENTRUN_ROLE") == "reviewer" and (
        ARGS[:2] == ["debug", "models"] or ARGS == ["models"]
        or (AGENT == "claude" and "--input-format" in ARGS)):
    # Reproduce each CLI's model list format without calling a model service.
    if AGENT == "agy":
        print("fixture-review-model\tFixture")
    elif AGENT == "codex":
        print(json.dumps({"models": [{"slug": "fixture-review-model", "display_name": "Fixture", "visibility": "list",
                                      "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}]}]}))
    else:
        request = json.loads(sys.stdin.readline())
        assert request["request"]["subtype"] == "initialize"
        print(json.dumps({"type": "control_response", "response": {
            "subtype": "success", "request_id": request["request_id"],
            "response": {"models": [{"value": "fixture-review-model", "displayName": "Fixture",
                                     "supportedEffortLevels": ["low", "high"]}]}}}))
    raise SystemExit(0)

if os.environ.get("AGENTRUN_ROLE") == "reviewer":
    assert "AGENT_REVIEW_SOCKET" not in os.environ
    assert not any("bypass" in value for value in ARGS)
    assert CREDENTIAL.is_file()
    if AGENT == "codex":
        assert 'sandbox_mode="read-only"' in ARGS
        assert any(a.startswith("mcp_servers.capsule-input.command=") for a in ARGS)
        inputs = next(json.loads(a.split("=", 1)[1]) for a in ARGS if a.startswith("mcp_servers.capsule-input.args="))
    elif AGENT == "agy":
        settings = json.loads(Path(option("--settings")).read_text())
        config = HOME / ".gemini/config/mcp_config.json"
        inputs = json.loads(config.read_text())["mcpServers"]["capsule-input"]["args"] if config.exists() else []
        assert "command(*)" in settings["permissions"]["deny"], settings
        assert "review_hook.py" in (HOME / ".gemini/config/hooks.json").read_text()
        assert "--json-schema" in ARGS and option("--input-format") == "stream-json"
    else:
        servers = json.loads(Path(option("--mcp-config")).read_text())["mcpServers"]
        inputs = servers.get("capsule-input", {}).get("args", [])
        assert ARGS[ARGS.index("--tools") + 1] == ("" if inputs else "Read,Glob,Grep")
        assert ("--safe-mode" in ARGS) == (not inputs) and "--restricted" in ARGS
    raw = sys.stdin.read()
    if AGENT == "agy":  # one stream-json user event carries the prompt
        raw = json.loads(raw.splitlines()[0])["message"]["content"]
    if "--grants" in inputs:
        # Use the generated CLI configuration, actual grant validation, server and receipt.
        # The only stub here replaces outgoing HTTPS, to keep the cluster fully offline.
        import asyncio
        from unittest.mock import patch

        sys.path[:0] = ["/opt/agentrun", "/opt/test-deps/lib/python3.12/site-packages"]
        import research_web
        import review_inputs

        server = review_inputs.server(Path.cwd(), inputs[inputs.index("--grants") + 1],
                                      grant_digest=inputs[inputs.index("--grant-digest") + 1])
        tools = {t.name for t in asyncio.run(server.list_tools())}
        assert not Path("source/code.py").exists()
        if raw.startswith("Public literature research."):
            assert "web_search" in tools and "read_data" not in tools
            assert not Path("source").exists() and "/data" not in raw
            article = "https://doi.org/10.1234/offline"
            with patch.object(research_web, "_run", return_value={"results": [{"url": article}]}):
                assert article in str(asyncio.run(server.call_tool("web_search", {"query": "public example"})))
        else:
            assert "read_data" in tools and "web_search" not in tools
            sample = asyncio.run(server.call_tool("read_data", {"path": "/data/measurements.tsv"}))
            assert "private-test-row" in str(sample)
            assert not any(p.name == "measurements.tsv" for p in Path.cwd().rglob("*"))
        emit_result(str(uuid.uuid4()), dict(status="done", summary="Checked research", questions=[],
                                           commands_run=[], artifacts=[], notes=""))
        raise SystemExit(0)
    if raw.startswith("You are an independent code reviewer."):
        target = json.loads(Path("manifest.json").read_text())
        assert Path("source/direct.txt").read_text() == "x" * 4150 + "\n"
        report = dict(status="needs_input", summary="Need plots", questions=["Show generated plots"],
                      verdict="incomplete", findings=[], target_id=target["target_id"], checked_paths=["direct.txt"])
        if "review_batch" in target:
            batch = target["review_batch"]
            assert batch["total"] == 2 and batch["index"] in (1, 2)
            images = range(8) if batch["index"] == 1 else (8,)
            expected = {"plots/records_long.csv", *(f"plots/fig_task_{i}.png" for i in images)}
            assert set(batch["paths"]) == expected
            assert Path("source/plots/records_long.csv").read_text() == "model,score\nexample,1.0\n"
            assert all(Path(f"source/plots/fig_task_{i}.png").read_bytes().startswith(b"\x89PNG") for i in images)
            report.update(status="done", verdict="approve", questions=[], summary="Checked direct edits and plots")
            report["checked_paths"].extend(sorted(expected))
        checked = set(report["checked_paths"])
        assert set(target["before"]["uncaptured"]) == checked == set(target["after"]["hashes"])
        assert {p.relative_to("source").as_posix() for p in Path("source").rglob("*") if p.is_file()} == checked
        emit_result(str(uuid.uuid4()), report)
        raise SystemExit(0)
    if raw.startswith("Propose scoped text edits."):
        assert "parent_runs" in raw and os.environ.get("CUDA_VISIBLE_DEVICES") == ""
        files = json.loads(Path("manifest.json").read_text())["hashes"]
        name, = files
        assert name in ("one.txt", "two.txt")
        assert Path("source", name).read_text() == "draft\n"
        assert not Path("source/code.py").exists()
        assert Path("reference/code.py").read_text() == "value = 1\n"
        jobs = [dict(command="printf checked", resources="CPU", reason="Review run",
                     expected_outputs=["checked"])] if name == "one.txt" else []
        emit_result(str(uuid.uuid4()), dict(status="done", summary="updated", questions=[], parent_runs=jobs,
                                           edits=[dict(path=name, old="draft", new="完成")]))
        raise SystemExit(0)
    if raw.startswith("Read-only investigation."):
        if AGENT == "codex":
            assert 'approval_policy="never"' in ARGS
            assert "features.shell_tool=false" in ARGS and "mcp_servers.capsule-input.required=true" in ARGS
            assert "Shell unavailable" in raw
        assert Path("source/code.py").read_text() == "value = 1\n"
        assert not Path("source/workspace-write.txt").exists()
        if "parent-overlap" in raw:
            assert Path("source/docs/plan/chapter.tex").read_text() == "chapter\n"
            assert not Path("source/docs/plan/.env").exists()
            # Synchronize with the test driver via this mock CLI's own runtime,
            # never the live worktree. Do not rely on a particular job speed.
            runtime = Path(os.environ["AGENTRUN_DIR"])
            (runtime / "fixture-ready").touch()
            deadline = time.monotonic() + 40
            while not (runtime / "fixture-release").exists():
                assert time.monotonic() < deadline, "Parent did not finish its work during investigation"
                time.sleep(.05)
        ident = str(uuid.uuid4())
        result = dict(status="done", summary=PROVIDER + " read code.py", questions=[],
                      commands_run=[], artifacts=[], notes="")
        emit_result(ident, result)
        raise SystemExit(0)
    context = json.loads(raw.split("\n", 1)[1])
    mode = next(p.read_text().strip() for p in Path("brief").rglob("*") if p.is_file())
    ident = (
        ARGS[ARGS.index("resume") + 1]
        if "resume" in ARGS
        else option("--resume", "--conversation") or str(uuid.uuid4())
    )
    result = {
        "kind": "review_result",
        "target_id": context["target_id"],
        "summary": "offline reviewed",
        "verdict": "approve",
        "coverage": "complete",
        "limitations": [],
        "questions": [],
        "findings": [],
        "prior_dispositions": [],
        "praise": [],
        "checked_scope": ["source/code.py"],
    }
    if mode == "timeout":
        while True:
            time.sleep(1)
    if context["round"] == 1 and context["message"] is None and context["dialogue"]:
        result.update(
            kind="question",
            verdict="none",
            questions=[
                {
                    "question_id": "q1",
                    "text": "Why this value?",
                    "evidence": ["source/code.py"],
                }
            ],
        )
    elif context["round"] == 1 and mode == "question-finding":
        result.update(
            verdict="request_changes",
            findings=[
                {
                    "finding_id": "f1",
                    "severity": "major",
                    "confidence": "high",
                    "basis": "observed",
                    "evidence_method": "static_source",
                    "file": "source/code.py",
                    "line": 1,
                    "message": "A fixture defect",
                    "suggestion": "Change value to 2",
                    "evidence": ["source/code.py"],
                }
            ],
        )
    if context["round"] == 2:
        prior = json.loads(Path("prior/review.json").read_text())
        assert prior["response"]["responses"][0]["action"] == "fixed"
        assert Path("source/code.py").read_text() == "value = 2\n"
        result["prior_dispositions"] = [
            {
                "finding_id": "f1",
                "status": "resolved",
                "reason": "Checked changed source",
                "evidence": ["source/code.py"],
            }
        ]
    if context["round"] >= 3:
        prior = json.loads(Path("prior/review.json").read_text())
        assert prior["response"]["responses"] == []
        assert Path("source/code.py").read_text() == f"value = {context['round']}\n"
    transcript(ident, "offline reviewer turn", json.dumps(result))
    persisted = NATIVE.resolve().parents[2 if AGENT == "agy" else 1]
    with (persisted / "fixture-calls.jsonl").open("a") as stream:
        stream.write(
            json.dumps({"session": ident, "args": ARGS, "round": context["round"]})
            + "\n"
        )
    emit_result(ident, result)
    raise SystemExit(0)

assert Path("/workspace").is_dir() and os.getuid() == 1000
assert os.environ.get("AGENTRUN_ROLE") in ("worker", "orchestrator")
assert os.environ["SLURMD_NODENAME"] == "compute"
# Runs ask for 1 CPU; a session in a hold job shares the whole node (the scenario says how many).
# The node's 4 CPUs are Slurm's view; the machine running the test may have fewer to bind.
_scenario = Path("/workspace/.capsule-test.json")
_cpus = json.loads(_scenario.read_text()).get("cpus", 1) if _scenario.exists() else 1
assert int(os.environ["SLURM_CPUS_PER_TASK"]) == _cpus
assert 1 <= len(os.sched_getaffinity(0)) <= _cpus
assert not any(key in os.environ for key in ("GH_TOKEN", "GITHUB_TOKEN"))
assert CREDENTIAL.is_file(), CREDENTIAL
assert "nameserver" in Path("/etc/resolv.conf").read_text()
socket.getaddrinfo("controller", 6817)
if AGENT == "codex":
    config_path = HOME / ".codex/config.toml"
    config_text = config_path.read_text()
    config = tomllib.loads(config_text)
    assert "cross-review" in config["mcp_servers"]
    tomllib.loads(Path("/etc/codex/requirements.toml").read_text())
    effort = "low" if config.get("model_reasoning_effort") != "low" else "high"
    setting = f'model_reasoning_effort = "{effort}"'
    if "model_reasoning_effort" in config:
        config_text = re.sub(
            r"(?m)^model_reasoning_effort\s*=.*$", setting, config_text, count=1
        )
    else:
        config_text = setting + "\n" + config_text
    temporary = config_path.with_name("config.toml.tmp.capsule-test")
    temporary.write_text(config_text)
    temporary.replace(config_path)
elif AGENT == "agy":
    settings_path = AGY / "settings.json"
    settings = json.loads(settings_path.read_text())
    original = json.loads(Path("/runs/container_config/settings.json").read_text())
    assert settings == original
    assert settings["toolPermission"] == "always-proceed"
    assert "--dangerously-skip-permissions" in ARGS
    hooks = json.loads((HOME / ".gemini/config/hooks.json").read_text())
    assert "worker_hook.py --antigravity PreToolUse" in json.dumps(hooks)
    assert (HOME / ".gemini/GEMINI.md").read_text().strip(), "the shared rules reach agy"
    assert (HOME / ".gemini/config/skills/cross-review/SKILL.md").is_file()
    assert json.loads((AGY / "cache/onboarding.json").read_text())["onboardingComplete"]
    mcp = json.loads((HOME / ".gemini/config/mcp_config.json").read_text())
    assert mcp["mcpServers"]["cross-review"]["env"]["AGENT_REVIEW_SOCKET"], mcp
    # Exercise the atomic rewrite agy uses when /model saves the choice.
    settings["model"] = "Fixture B" if settings.get("model") == "Fixture A" else "Fixture A"
    temporary = settings_path.with_name("settings.json.tmp.capsule-test")
    temporary.write_text(json.dumps(settings) + "\n")
    temporary.replace(settings_path)
    assert json.loads(Path("/runs/container_config/settings.json").read_text()) == original
    print("ANTIGRAVITY_SETTINGS_ATOMIC_SAVE_OK", flush=True)
else:
    settings_path = HOME / ".claude/settings.json"
    settings = json.loads(settings_path.read_text())
    original = json.loads(Path("/runs/container_config/settings.json").read_text())
    expected = copy.deepcopy(original)
    if os.environ.get("PROCWATCH_DIR"):
        tool = "/opt/agentrun-extensions/agent-procwatch/bin/procwatch hook "
        expected["hooks"]["PreToolUse"].append({
            "matcher": "Bash|run_command", "hooks": [{"type": "command", "command": tool + "pretool"}],
        })
        expected["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": tool + "stop"}]})
    assert settings == expected
    # Exercise the real atomic rename used by Claude's /effort settings save.
    settings["effortLevel"] = (
        "medium" if settings.get("effortLevel") != "medium" else "high"
    )
    temporary = settings_path.with_name("settings.json.tmp.capsule-test")
    temporary.write_text(json.dumps(settings) + "\n")
    temporary.replace(settings_path)
    assert json.loads(settings_path.read_text()) == settings
    assert (
        json.loads(Path("/runs/container_config/settings.json").read_text()) == original
    )
    print("CLAUDE_SETTINGS_ATOMIC_SAVE_OK", flush=True)
    mcp = json.loads(Path("/runs/container_config/review-mcp.json").read_text())
    assert "cross-review" in mcp["mcpServers"]
print("CONFIG_AND_DNS_OK", flush=True)
scenario = Path("/workspace/.capsule-test.json")
options = json.loads(scenario.read_text()) if scenario.exists() else {}
if "claude_trust" in options:
    assert AGENT == "claude"
    config = HOME / ".claude.json"
    prefs = json.loads(config.read_text())
    project = prefs.setdefault("projects", {}).setdefault("/workspace", {})
    trusted = project.get("hasTrustDialogAccepted") is True
    assert trusted == options["claude_trust"], "Wrong trust decision for the fixture checkout"
    if not trusted:
        project["hasTrustDialogAccepted"] = True  # simulate the user accepting the CLI's first prompt
        project["private"] = "must not be copied to the next run"
        temp = config.with_suffix(".tmp")
        temp.write_text(json.dumps(prefs))
        temp.replace(config)
    else:
        assert "private" not in project
    print("CLAUDE_TRUST_RESTORED" if trusted else "CLAUDE_TRUST_PROMPT", flush=True)
sys.path.insert(0, "/opt/capsule-test")
from features import check_features

check_features(PROVIDER, options)

ident = (
    ARGS[ARGS.index("resume") + 1]
    if "resume" in ARGS
    else option("--resume", "--conversation") or str(uuid.uuid4())
)
resumed = "resume" in ARGS or "--resume" in ARGS or "--conversation" in ARGS
if resumed:
    assert any(
        ident in str(p) and "capsule persisted conversation" in p.read_text()
        for p in NATIVE.rglob("*.jsonl")
    ), "resume lost native history"
transcript(ident, "offline fixture user", "capsule persisted conversation")
Path("/runs/artifacts/report.md").write_text(
    "# Offline fixture report\n\nCompleted fixture work.\n"
)
Path("/runs/artifacts/run_title.txt").write_text(
    "completed isolated cluster fixture work\n"
)
print(("RESUME_OK:" if resumed else "AGENT_READY:") + PROVIDER + ":" + ident, flush=True)
if options.get("message"):
    # A message sent with `agentrun send` from the login node reaches this session's inbox; the Stop
    # hook hands it over the way it does for a real agent.
    inbox = Path("/runs/live/inbox")
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline and not list(inbox.glob("*.json")):
        time.sleep(0.5)
    hook = subprocess.run(["python3", "/home/sandbox/ai-agent-config/common/hooks/session_log.py"],
                          input=json.dumps({"hook_event_name": "Stop", "stop_hook_active": True}),
                          capture_output=True, text=True, timeout=30)
    Path("/runs/artifacts/message.txt").write_text(hook.stdout + hook.stderr)
if options.get("group"):
    # A member of a group chat (agent-groupchat): an idle TUI with an input box that the terminal
    # relay pastes each turn into; the reply goes to the native transcript, and the Stop hook marks
    # the end of the turn, as with a real CLI.
    from datetime import datetime, timezone

    def stop_hook():
        subprocess.run(["python3", "/home/sandbox/ai-agent-config/common/hooks/session_log.py"],
                       input=json.dumps({"hook_event_name": "Stop", "stop_hook_active": True}),
                       capture_output=True, text=True, timeout=30)

    def input_box():
        rule = "─" * 40
        box = f"\r\n› \r\n" if AGENT == "codex" else f"\r\n{rule}\r\n{'❯' if AGENT == 'claude' else '>'} \r\n{rule}"
        os.write(1, ("\x1b[2J\x1b[H" + box).encode())

    def record(prompt, answer):
        stamp = datetime.now(timezone.utc).isoformat()
        if AGENT == "codex":
            path = next(NATIVE.rglob(f"rollout-{ident}.jsonl"))
            lines = [{"type": "response_item", "timestamp": stamp, "payload": {
                "type": "message", "role": role, "content": [{"type": kind, "text": text}]}}
                for role, kind, text in (("user", "input_text", prompt), ("assistant", "output_text", answer))]
        elif AGENT == "agy":
            path = AGY / "brain" / ident / ".system_generated/logs/transcript.jsonl"
            start = len(path.read_text().splitlines())
            lines = [{"step_index": start, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
                      "created_at": stamp, "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>"},
                     {"step_index": start + 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                      "created_at": stamp, "content": answer}]
        else:
            path = HOME / f".claude/projects/-workspace/{ident}.jsonl"
            lines = [{"sessionId": ident, "type": role, "uuid": str(uuid.uuid4()), "timestamp": stamp,
                      "message": {"role": role, "content": [{"type": "text", "text": text}]}}
                     for role, text in (("user", prompt), ("assistant", answer))]
        with path.open("a") as stream:
            stream.writelines(json.dumps(line, ensure_ascii=False) + "\n" for line in lines)

    if os.isatty(0):
        tty.setraw(0)
    stop_hook()
    input_box()
    pending = b""
    while True:
        data = os.read(0, 65536)
        if not data:
            break
        pending += data
        start, end = pending.find(b"\x1b[200~"), pending.find(b"\x1b[201~")
        if start < 0 or end < 0 or b"\r" not in pending[end:]:
            continue
        prompt = pending[start + 6:end].decode().replace("\r", "\n")
        pending = b""
        if "あなたは代表です" in prompt:
            answer = f"FIXTURE OPENING BY {PROVIDER}"
        elif "代表のあなたの番です" in prompt or "話し合いをここで締めます" in prompt:
            answer = f"【結論】 FIXTURE CONCLUSION BY {PROVIDER} AFTER " + ",".join(
                name for name in ("claude", "codex", "antigravity") if f"FIXTURE VIEW FROM {name}" in prompt)
        else:
            answer = f"FIXTURE VIEW FROM {PROVIDER}"
        record(prompt, answer)
        os.write(1, f"\r\n{answer}\r\n".encode())
        time.sleep(0.2)
        stop_hook()
        input_box()
    raise SystemExit(0)
if options.get("hold"):
    if os.isatty(0):
        tty.setraw(0)
        os.write(1, b"\x1b[?1003h\x1b[?1006h\x1b[?2004h\x1b[>17u")
    if not options.get("ends_on_term"):  # with it, scancel ends the session at once (no KillWait)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while True:
        time.sleep(1)
raise SystemExit(options.get("exit_code", 0))
