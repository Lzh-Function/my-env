"""Assertions executed inside real capsules, rather than inferred from plans."""

import asyncio
import base64
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def execute(args, expected=0, **kwargs):
    result = subprocess.run(
        args, check=False, capture_output=True, text=True, timeout=35, **kwargs
    )
    assert result.returncode == expected, (
        args,
        result.returncode,
        result.stdout,
        result.stderr,
    )
    return result


# The reviewer each worker gets when a review names none (agent_cli.DEFAULT_REVIEWER).
PEER = {"codex": "claude", "claude": "codex", "antigravity": "codex"}


def check_orchestrator(agent, hooks):
    rules = {"claude": ".claude/CLAUDE.md", "codex": ".codex/AGENTS.md", "antigravity": ".gemini/GEMINI.md"}
    instructions = (Path.home() / rules[agent]).read_text()
    assert "# Interactive role: orchestrator" in instructions and "parent_runs" in instructions

    def hook_call(event, hook, command, *, denied=False):
        args = [str(hooks / "worker_hook.py")]
        body = dict(tool_name="Bash", tool_input=dict(command=command))
        if agent == "antigravity":
            args.extend(["--antigravity", event])
            body = dict(hookEventName=event, toolCall=dict(name="run_command", args={"CommandLine": command}))
        program = ["procwatch", "hook", "pretool"] if hook == "procwatch" else [*args, str(hooks / hook)]
        result = execute(program, expected=2 if denied and agent != "antigravity" else 0, input=json.dumps(body))
        if agent == "antigravity" and event == "PreToolUse":
            assert json.loads(result.stdout)["decision"] == ("deny" if denied else "allow"), result.stdout

    command = "true agentrun-orchestrator-probe; agent-delegate policy"
    hook_call("PreToolUse", "block_dangerous_command.py", command)
    hook_call("PostToolUse", "record_file_changes.py", command)

    def call(*args):
        return json.loads(execute(["agent-delegate", *args]).stdout)

    policy = call("policy")
    assert policy["hooks_ready"] and policy["enabled"], policy
    assert policy["orchestration"]["enforcement"] == "balanced"
    assert policy["limits"]["max_review_rounds"] == 20
    assert policy["limits"]["timeout_seconds"] == 21600 and policy["limits"]["gpu"]
    assert policy["limits"]["lease_timeout_seconds"] == 120
    assert policy["limits"]["idle_notice_seconds"] == 1800
    assert call("task", "--capability", "long_running", "--task", "Full training")["executor"] == "parent"
    assert call("plan", "matrix", "--goal", "Coordinate three readers", "--next", "Review direct edits")["status"] == "open"
    assert call("plan", "other", "--goal", "Unrelated work")["current"]
    assert call("plan", "matrix", "--focus")["current"]
    assert call("plan", "other")["current_plan_id"] == "matrix"
    assert call("plan", "other", "--abandon", "Superseded")["status"] == "abandoned"
    assert call("policy")["current_plan_id"] == "matrix"
    assert not call("parent")["review_due"]
    # A sibling PreToolUse can deny a command without any Post. Both guards
    # must agree, even when the client starts the hooks concurrently.
    assert os.environ["PROCWATCH_DIR"] == "/runs/live/processes"
    config = {"claude": ".claude/settings.json", "codex": ".codex/hooks.json",
              "antigravity": ".gemini/config/hooks.json"}[agent]
    assert "/agent-procwatch/bin/procwatch hook pretool" in (Path.home() / config).read_text()
    parent_state = Path("/runs/orchestration/parent.json")
    table = "Label & Score " + r"\\"
    command = "cat > /tmp/columns.tex <<'TEX'\n" + table + "\nTEX"
    # A Bash input resembling a patch used to produce an empty preflight
    # command while procwatch still saw and rejected the trailing launch.
    patch_like = "*** Begin Patch\n+example &\n*** End Patch"
    for text, denied in ((command, False), (command + "\nsleep 5 &", True),
                         ("echo \"it's running\"; sleep 5 &", True), (patch_like, True), ("pwd", False)):
        arg = ["/bin/bash", "-lc", text] if agent == "codex" and text != patch_like else text
        with ThreadPoolExecutor(max_workers=2) as pool:
            tests = [pool.submit(hook_call, "PreToolUse", name, arg, denied=denied)
                     for name in ("block_dangerous_command.py", "procwatch")]
            for test in tests:
                test.result()
        if not denied:
            execute(["bash", "-c", text], cwd="/workspace")
            hook_call("PostToolUse", "record_file_changes.py", arg)
        assert "active" not in json.loads(parent_state.read_text())
    assert Path("/tmp/columns.tex").read_text() == table + "\n"
    # A denial must never retire a different, still-running foreground command.
    hook_call("PreToolUse", "block_dangerous_command.py", "pwd")
    active = json.loads(parent_state.read_text())["active"]
    hook_call("PreToolUse", "block_dangerous_command.py", "sleep 5 &", denied=True)
    assert json.loads(parent_state.read_text())["active"] == active
    hook_call("PostToolUse", "record_file_changes.py", "pwd")
    assert "active" not in json.loads(parent_state.read_text())
    assert call("read", "code.py")["content"] == "value = 1\n"
    docs = Path("/workspace/docs/plan")
    docs.mkdir(parents=True)
    (docs / "chapter.tex").write_text("chapter\n")
    (docs / ".env").write_text("excluded\n")
    for peer in PEER:
        overlap = peer == "codex"
        item = call("task", "--capability", "investigation", "--path", "code.py",
                    "--task", "Read code.py parent-overlap" if overlap else "Read code.py",
                    *(["--path", "docs/plan"] if overlap else []),
                    "--override", peer, "--reason", "Offline provider matrix", "--plan-id", "matrix")
        key = item["task_id"]
        if overlap:
            deadline = time.monotonic() + 40
            while not (ready := next(Path("/runs/delegations").glob("d-*/runtime/fixture-ready"), None)):
                assert time.monotonic() < deadline, call("task-result", key)
                time.sleep(.05)
            try:
                extended = call("task-control", key, "extend", "--attempt", "1", "--seconds", "60")
                assert extended["execution"]["timeout_seconds"] == 21660
                command = "ls docs/plan && printf checked > parent-marker.txt"
                hook_call("PreToolUse", "block_dangerous_command.py", command)
                execute(["bash", "-c", command], cwd="/workspace")
                hook_call("PostToolUse", "record_file_changes.py", command)
                assert call("read", "parent-marker.txt")["content"] == "checked"
                assert call("plan", "matrix")["active_tasks"] == 1
                assert [p["path"] for p in call("list", "docs/plan")["entries"]] == ["docs/plan/chapter.tex"]
                assert call("search", "chapter", "docs/plan")["matches"][0]["line"] == 1
                folder = Path("/runs/live/processes")
                folder.mkdir(exist_ok=True)
                log = folder / "cell64.log"
                log.write_text("failed\n")
                log.with_suffix(".json").write_text(json.dumps({"name": "cell64", "exit_code": 1, "log": str(log),
                                                               "started_epoch": time.time() - 60,
                                                               "ended_epoch": time.time() - 30}))
                command = "agent-delegate wait-any --timeout 5"
                hook_call("PreToolUse", "block_dangerous_command.py", command)
                state = call("wait-any", "--timeout", "5")
                assert any(entry["id"] == key for entry in state["active"]), state
                assert any(entry["id"] == "cell64" and entry["exit_code"] == 1 for entry in state["attention"]), state
                assert "active" not in json.loads(Path("/runs/orchestration/parent.json").read_text())
                hook_call("PostToolUse", "record_file_changes.py", command)
                # No primary notice was written. The launcher must recover it without a user turn.
                deadline = time.monotonic() + 15
                while not any(json.loads(f.read_text()).get("process") == "cell64"
                              for f in Path("/runs/live/inbox").glob("[0-9]*.json")):
                    assert time.monotonic() < deadline, "Missed procwatch recovery in the capsule"
                    time.sleep(.1)
                assert call("process", "cell64")["exit_code"] == 1
                assert call("read-artifact", str(log))["content"] == "failed\n"
            finally:
                ready.with_name("fixture-release").touch()
        call("task-wait", key, "--timeout", "20")
        item = call("task-result", key)
        assert item["status"] == "verified", item
        if peer == "codex":
            assert item["input_access"]["shell_sandbox_available"] is False
            assert item["input_access"]["transport"] == "capsule-input MCP"
            assert item["input_count"] == 2 and item["skipped"]["excluded"] == 1
            assert item["input_access"]["shell_enabled"] is False
        assert item["attempts"][0]["report"]["summary"] == peer + " read code.py"
        call("task-control", key, "confirm", "--message", "Checked code.py")
    assert policy["research"]["data_mounts"] == ["/data"]
    assert policy["research"]["literature_available"]
    public = None
    for capability, extra in (("literature", []), ("investigation", ["--reference", "/data/measurements.tsv"])):
        if public:
            extra += ["--depends-on", public]
        item = call("task", "--capability", capability, "--task", "Inspect public evidence" if not extra else
                    "Inspect the format", "--override", agent, "--reason", "Offline grants", "--plan-id", "matrix", *extra)
        key = item["task_id"]
        assert item["workspace_mode"] == ("mounted_data" if extra else "public_research")
        call("task-wait", key, "--timeout", "35")
        result = call("task-result", key)
        assert result["status"] == "verified", result
        assert "/shared/work" not in json.dumps(result.get("references", {}))
        assert "private-test-row" not in json.dumps(result)
        if extra:
            assert result["observations"]["data_files"] == 1
            assert result["depends_on"] == [public]
        else:
            assert result["public_lookups"] == {"searches": 1, "fetches": 0}
            public = key
        call("task-control", key, "confirm", "--message", "Checked evidence")
    assert call("task-status", "--plan-id", "matrix")["completed"]
    # The real capsule's hook and service must share the same durable store.
    command = "cat > /workspace/direct.txt <<'EOF'\n" + "x" * 4150 + "\nEOF"
    hook_call("PreToolUse", "block_dangerous_command.py", command)
    execute(["bash", "-c", command], cwd="/workspace")
    hook_call("PostToolUse", "record_file_changes.py", command)
    state = call("parent")
    assert state["review_due"] and state["paths"] == ["direct.txt"], state
    audit = call("task", "--capability", "code_review", "--parent-review", "--path", "direct.txt",
                 "--task", "Check direct edits", "--plan-id", "matrix", "--override", agent,
                 "--reason", "Independent reviewer in a new session")
    key = audit["task_id"]
    call("task-wait", key, "--timeout", "20")
    result = call("task-result", key)
    assert result["status"] == "needs_input" and call("parent")["review_due"], result
    # The plots did not exist at submission. Identical exports still have distinct paths to check.
    plots = Path("/workspace/plots")
    plots.mkdir()
    (plots / "records_long.csv").write_text("model,score\nexample,1.0\n")
    pixel = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACHRFWHRDYXB0aW9uAI9yJgAAAAAK"
                             "SURBVHicY2AEAAADAAJL9d3qAAAAAElFTkSuQmCC")
    for n in range(9):
        (plots / f"fig_task_{n}.png").write_bytes(pixel)
    call("task-control", key, "reply", "--message", "Check generated plots", "--evidence", "plots/records_long.csv",
         "--evidence", "plots/fig_task_*.png")
    call("task-wait", key, "--timeout", "30")
    result = call("task-result", key)
    assert result["phase"] == "review" and result["status"] == "verified", result
    assert result["paths"] == ["direct.txt"] and result["round"] == 1
    assert result["limits"]["max_review_rounds"] == 20
    assert [a["outcome"] for a in result["attempts"]] == ["needs_input", "batch_approved", "verified"]
    assert len({a["session_id"] for a in result["attempts"]}) == 3
    assert call("parent")["review_due"]
    call("task-control", key, "confirm", "--message", "Read independent audit and checked content")
    assert not call("parent")["review_due"]
    assert call("plan", "matrix", "--close")["status"] == "closed"
    assert call("plan")["current_plan_id"] is None

    keys = []
    for name in ("one.txt", "two.txt"):
        Path("/workspace", name).write_text("draft\n")
        item = call("task", "--capability", "documentation", "--language", "ja", "--task", "Finish draft",
                    "--path", name, "--reference", "code.py", "--parallel", "--plan-id", "edits")
        keys.append(item["task_id"])
    follow = call("task", "--capability", "investigation", "--task", "Read code.py", "--path", "code.py",
                  "--plan-id", "edits", "--depends-on", keys[0])
    changed = call("task-control", follow["task_id"], "replan", "--message", "Wait for both files", "--size", "small",
                   "--depends-on", keys[0], "--depends-on", keys[1])
    assert changed["revision"] == 1 and changed["resolved_profile"]["effort"] == "low"

    def verify(key):
        for _ in range(3):
            result = call("task-status", key, "--wait-seconds", "20")
            if result["status"] == "verified":
                return
        raise AssertionError(result)

    for key in keys:
        verify(key)
    handoff = call("task-result", keys[0])
    assert handoff["parent_runs"] == {"count": 1, "attempt": 1}
    proposal, = handoff["attempts"][0]["report"]["parent_runs"]
    assert proposal["command"] == "printf checked"
    assert not Path("/runs/live/processes/parent-test.json").exists()
    # Only the parent starts the independently checked test command.
    execute(["procwatch", "start", "parent-test", "--", "printf", "checked"])
    execute(["procwatch", "wait", "parent-test", "--timeout", "10"])
    checked = call("process", "parent-test")
    assert checked["exit_code"] == 0 and checked["content"] == "checked", checked
    assert all(Path("/workspace", name).read_text() == "完成\n" for name in ("one.txt", "two.txt"))
    for key in keys:
        call("task-control", key, "confirm", "--message", "Checked")
    verify(follow["task_id"])
    call("task-control", follow["task_id"], "confirm", "--message", "Checked")
    assert call("task-status", "--plan-id", "edits")["completed"]


def check_shared_resources(agent, hooks, peers):
    """Use the actual procwatch extension and the hold job outside this PID namespace."""
    assert os.environ["AGENTRUN_SHARED_JOB"] == "1"
    assert os.environ["AGENTRUN_RESOURCE_HOLD"] == "1"
    step = os.environ["SLURM_STEP_ID"]
    job = os.environ["SLURM_JOB_ID"]
    deadline = time.monotonic() + 30
    while not Path("/runs/live/.agentrun-resources.json").is_file():
        assert time.monotonic() < deadline, "no hold sample"
        time.sleep(.2)

    def status(*args):
        raw = execute(args).stdout
        assert not any(t in raw for t in ("ticket", "GPU-", "/workspace", "other-private", "anon_by_step"))
        data = json.loads(raw)
        assert data["self"] == step and data["job"] == job, data
        assert data["steps"][step]["agent"] == agent, data
        assert data["memory_headroom"] is not None, data
        return data

    view = status("agent-resources", "--json")
    assert len(view["steps"]) >= peers + 1
    assert sum(row["memory_reserved"] > 0 for row in view["steps"].values()) >= peers
    event = "PreInvocation" if agent == "antigravity" else "SessionStart"
    args = [str(hooks / "worker_hook.py")]
    payload = {"hook_event_name": event}
    if agent == "antigravity":
        args.extend(["--antigravity", event])
        payload = {"hookEventName": event, "invocationNum": 1, "initialNumSteps": 1}
    hint = execute([*args, str(hooks / "session_log.py")], input=json.dumps(payload)).stdout
    assert "Shared job snapshot" in hint and "other-private" not in hint, hint
    if peers:
        assert "Other steps" in hint and "procwatch" in hint, hint
    denied = execute(["procwatch", "start", "too-big", "--ram", "1024T", "--", "touch", "do-not-create"],
                     expected=2)
    assert "No command started" in denied.stderr and not Path("do-not-create").exists(), denied
    assert not (Path(os.environ["PROCWATCH_DIR"]) / "too-big.json").exists()
    execute(["procwatch", "run", "--ram-limit", "32M", "--", "true"])
    if peers == 2:
        # Exercise an explicit stop in an isolated group, alongside two other
        # live sessions whose reservations and processes must remain intact.
        execute(["procwatch", "run", "--name", "bounded", "--ram-limit", "16M", "--", "python3", "-c",
                 "import time; owned = bytearray(24*1024*1024); time.sleep(15)"], expected=143)
        outcome = json.loads((Path(os.environ["PROCWATCH_DIR"]) / "bounded.json").read_text())
        assert outcome["ram_limit_exceeded"] and outcome["ram_observed_bytes"] > 16 * 2**20
    execute(["procwatch", "start", "other-private", "--ram", "64M", "--", "python3", "-c",
             "import time; owned = bytearray(16*1024*1024); time.sleep(180)"])
    view = status("agent-delegate", "resources")
    assert view["steps"][step]["memory_reserved"] == 64 * 2**20, view
    assert view["steps"][step]["processes"] >= 1, view
    print("RESERVATION_OK:" + agent, flush=True)
    deadline = time.monotonic() + 140
    while not Path("/workspace/end-sample").exists():
        assert time.monotonic() < deadline, "cluster did not finish resource checks"
        time.sleep(.2)
    execute(["procwatch", "stop", "other-private"])
    view = status("agent-resources", "--json")
    assert view["steps"][step]["memory_reserved"] == 0, view


def check_features(agent, options):
    hooks = Path("/home/sandbox/ai-agent-config/common/hooks")
    if "resource_peers" in options:
        check_shared_resources(agent, hooks, options["resource_peers"])
    skills = Path("/home/sandbox/ai-agent-config/common/skills")
    assert (skills / "cross-review/SKILL.md").is_file()
    assert (skills / "research-latex/SKILL.md").is_file()
    for path in (skills / "cross-review/SKILL.md", hooks / "worker_hook.py"):
        try:
            with path.open("a") as stream:
                stream.write("forbidden")
        except OSError:
            pass
        else:
            raise AssertionError(f"configuration is writable: {path}")
    Path("/workspace/workspace-write.txt").write_text("workspace is writable")
    assert Path("/scratch").samefile("/runs/scratch")
    if options.get("ssd", True):
        assert os.environ["AGENTRUN_NODE_SCRATCH"] == "/node-scratch"
        assert Path("/node-scratch/node-marker.txt").read_text() == "node-local SSD\n"
        Path("/node-scratch/fixture-write.txt").write_text("SSD data")
    else:
        assert os.environ["AGENTRUN_NODE_SCRATCH"] == ""
    for mount in options.get("mounts", []):
        path = Path(mount["path"])
        assert (path / "source.txt").read_text() == "host data"
        try:
            (path / "written.txt").write_text("container data")
        except OSError:
            assert not mount["writable"]
        else:
            assert mount["writable"]
    if options.get("extension"):
        tool = "/opt/agentrun-extensions/fixture-ext/bin/fixture-ext-tool"
        assert shutil.which("fixture-ext-tool") == tool, os.environ.get("PATH")
        assert execute([tool]).stdout == "extension-ok\n"
        assert os.environ["FIXTURE_EXT"] == "on"
        assert os.environ["FIXTURE_EXT_LAUNCH"] == "batch"
        rules = {"claude": ".claude/CLAUDE.md", "codex": ".codex/AGENTS.md", "antigravity": ".gemini/GEMINI.md"}[agent]
        text = (Path.home() / rules).read_text()
        assert "# Shared AI Agent Rules" in text and text.endswith("FIXTURE EXTENSION RULE\n"), text[-200:]
        try:
            Path("/opt/agentrun-extensions/fixture-ext/written.txt").write_text("x")
        except OSError:
            pass
        else:
            raise AssertionError("extension folder is writable")
    if options.get("overseer"):
        # An overseer session reads other projects only through its reader service.
        watched = options["overseer"]
        assert Path("/opt/agentrun-overseer/sessions.sock").is_socket()
        assert shutil.which("agentrun-sessions") == "/usr/local/bin/agentrun-sessions"
        assert not Path(options["shared"], "projects").exists()
        assert not Path(options["watched_repo"]).exists()
        rules = {"claude": ".claude/CLAUDE.md", "codex": ".codex/AGENTS.md", "antigravity": ".gemini/GEMINI.md"}[agent]
        assert "## Overseer session" in (Path.home() / rules).read_text()
        replies = [execute(["agentrun-sessions", *words]).stdout for words in (
            ["list", "--since", "30d"], ["log", "--since", "30d"], ["read", watched], ["report", watched])]
        # Sending needs the user's words from this session's own record ("offline fixture user" is
        # written by agent.py only after this check, so here the record has no request yet).
        refused = execute(["agentrun-sessions", "send", watched, "--text", "x", "--quote", "offline fixture"], expected=1)
        replies.append("SEND: " + refused.stderr)
        replies.append(execute(["agentrun-sessions", "sent"]).stdout)
        Path("/runs/artifacts/overseer.txt").write_text("\n".join(replies))
    if options.get("secrets"):
        assert os.environ["HF_TOKEN"] == "CAPSULE_SYNTHETIC_HF_TOKEN"
    if options.get("review") or options.get("review_negative") or options.get("orchestrator"):
        # Seed the exact production uv command's dependency cache; runtime has
        # no external network and uses the real uv executable and MCP SDK.
        shutil.copytree("/opt/test-uv-cache", "/cache/uv", dirs_exist_ok=True)
        os.environ["UV_OFFLINE"] = "1"
    if options.get("orchestrator"):
        assert os.environ["AGENTRUN_ROLE"] == "orchestrator"
        check_orchestrator(agent, hooks)
    else:
        assert os.environ["AGENTRUN_ROLE"] == options.get("expected_role", "worker")
    if options.get("hooks"):
        for script, command in (
            ("check_pip_forbidden.py", "pip install x"),
            ("check_sbatch_forbidden.py", "sbatch x.sh"),
            ("git_branch_guard.py", "git rebase main"),
            ("block_dangerous_command.py", "cat ~/.ssh/id_rsa"),
        ):
            payload = json.dumps(
                {"tool_name": "Bash", "tool_input": {"command": command}}
            )
            execute(["python3", str(hooks / script)], expected=2, input=payload)
        payload = json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": "git status"}}
        )
        execute(["python3", str(hooks / "block_dangerous_command.py")], input=payload)
        execute(["python3", str(hooks / "update_run_status.py")], input=payload)
        assert "git status" in Path("/runs/live/command_log.jsonl").read_text()
        if agent == "claude":
            execute(["bash", str(Path.home() / ".claude/statusline.sh")], input="{}")
        if agent == "antigravity":
            execute(["bash", str(Path.home() / ".gemini/antigravity-cli/statusline.sh")], input="{}")
            # Run the exact commands agy would run from hooks.json, with agy's payload format.
            groups = json.loads((Path.home() / ".gemini/config/hooks.json").read_text())["agentrun"]
            for command, decision in (("pip install x", "deny"), ("git status", "allow")):
                payload = json.dumps({"hookEventName": "PreToolUse", "conversationId": "fixture",
                                      "toolCall": {"name": "run_command", "args": {"CommandLine": command}}})
                answers = [
                    json.loads(execute(["sh", "-c", hook["command"]], input=payload).stdout)["decision"]
                    for group in groups["PreToolUse"] if "run_command" in group["matcher"].split("|")
                    for hook in group["hooks"]
                ]
                assert (decision in answers) if decision == "deny" else set(answers) == {"allow"}, answers
            # Before each model call agy runs the session log's mid-turn check; a fresh turn only starts its clock.
            for hook in groups["PreInvocation"]:
                answer = json.loads(execute(["sh", "-c", hook["command"]],
                                            input=json.dumps({"hookEventName": "PreInvocation", "invocationNum": 1})).stdout)
                assert answer == {}, answer
            assert Path("/runs/live/.session_log_clock.json").is_file()
    if options.get("gh"):
        assert os.access("/usr/local/bin/git-remote-agentrun", os.X_OK)
        assert Path("/opt/gh-broker/git.sock").is_socket()
        # Fixture repositories have no origin; inspect the generated push/fetch mapping.
        mapping = execute(
            [
                "git",
                "config",
                "--global",
                "--get-all",
                "url.agentrun://github.com/.insteadOf",
            ]
        )
        assert "https://github.com/" in mapping.stdout
        result = execute(
            ["gh", "issue", "view", "1", "--repo", "owner/repo", "--json", "title"]
        )
        assert "GITHUB_BOUNDARY_OK" in result.stdout
        assert "CAPSULE_DOCKER_SYNTHETIC_TOKEN" not in result.stdout + result.stderr
        for args in (
            ["api", "user"],
            ["issue", "view", "1", "--repo", "other/repo", "--json", "title"],
        ):
            rejected = subprocess.run(
                ["gh", *args], check=False, capture_output=True, text=True, timeout=15
            )
            assert rejected.returncode != 0, rejected
    if options.get("review"):
        sys.path.insert(0, "/opt/test-deps/lib/python3.12/site-packages")
        asyncio.run(review_dialogue(options["review"], agent, options.get("reviewer")))
    if options.get("review_negative"):
        brief = Path("/runs/artifacts/negative-brief.md")
        brief.write_text(options["review_negative"])
        state = json.loads(
            execute(
                [
                    "/opt/agentrun/agent-review",
                    "run",
                    "--request-id",
                    "negative",
                    "--one-shot",
                    "--wait",
                    "--brief",
                    str(brief),
                ]
            ).stdout
        )
        if options["review_negative"] == "missing-auth":
            assert state["status"] == "failed" and "authentication" in json.dumps(
                state
            ), state
        else:
            assert state["status"] == "timeout", state
            for process in Path("/proc").iterdir():
                try:
                    args = (process / "cmdline").read_bytes()
                except (FileNotFoundError, PermissionError, NotADirectoryError):
                    continue
                assert b"/cache/review-cli/" not in args, args
        Path("/runs/artifacts/negative-review.json").write_text(json.dumps(state))
    Path("/runs/artifacts/feature-checks.json").write_text(json.dumps(options))
    print("FEATURE_CHECKS_OK", flush=True)


async def review_dialogue(transport, agent, reviewer=None):
    """A full question → finding → fix → approve dialogue; reviewer None means the default peer."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    brief = Path("/runs/artifacts/brief.md")
    brief.write_text("question-finding")
    command = "/opt/agentrun/agent-review"

    def cli(*args):
        return json.loads(execute([command, *args]).stdout)

    async def run(session=None):
        async def action(name, **params):
            value = await session.call_tool(name, params)
            assert not value.isError, value
            return value.structuredContent or json.loads(value.content[0].text)

        if session:
            await session.initialize()
            tools = await session.list_tools()
            assert {t.name for t in tools.tools} == {
                "review_start",
                "review_reply",
                "review_recheck",
                "review_retry",
                "review_models",
                "review_events",
                "review_status",
                "review_cancel",
                "review_extend",
            }
            # The other reviewer CLI lists its models inside the real container.
            peer = reviewer or PEER[agent]
            listing = await action("review_models", reviewers=[peer])
            entry = listing["reviewers"][0]
            assert entry["provider"] == peer and entry["available"], listing
            assert [m["id"] for m in entry["models"]] == ["fixture-review-model"], entry
            chosen = {"reviewers": [reviewer]} if reviewer else {}
            state = await action("review_start", request_id="initial", brief=str(brief), **chosen)
        else:
            state = cli("run", "--request-id", "initial", "--brief", str(brief),
                        *(["--reviewers", reviewer] if reviewer else []))
        ident = state["review_id"]
        for _ in range(50):
            state = cli(
                "events", ident, "--after", str(state["cursor"]), "--wait-seconds", "1"
            )
            if state["status"] == "waiting_reply":
                break
        assert state["status"] == "waiting_reply", state
        answer = {
            "answers": [
                {
                    "question_id": "q1",
                    "answer": "Fixture value",
                    "evidence": ["source/code.py"],
                }
            ],
            "questions": [],
            "include": [],
        }
        reply = Path("/runs/artifacts/answer.json")
        reply.write_text(json.dumps(answer))
        cli(
            "reply",
            ident,
            "--request-id",
            "answer",
            "--reply-to",
            state["question"]["message_id"],
            "--message-file",
            str(reply),
        )
        state = cli("status", ident)
        for _ in range(50):
            state = cli(
                "events", ident, "--after", str(state["cursor"]), "--wait-seconds", "1"
            )
            if state["status"] not in ("prepared", "running"):
                break
        assert state["status"] == "success" and state["verdict"] == "request_changes", (
            state
        )
        Path("/workspace/code.py").write_text("value = 2\n")
        response = {
            "responses": [
                {
                    "finding_id": "f1",
                    "action": "fixed",
                    "reason": "Changed value",
                    "evidence": ["source/code.py"],
                }
            ]
        }
        file = Path("/runs/artifacts/response.json")
        file.write_text(json.dumps(response))
        if session:
            state = await action(
                "review_recheck",
                review_id=ident,
                request_id="recheck",
                response=response,
            )
        else:
            state = cli(
                "recheck", ident, "--request-id", "recheck", "--response", str(file)
            )
        previous = ident
        ident = state["review_id"]
        assert ident != previous and state["round"] == 2, state
        for _ in range(50):
            state = cli(
                "events", ident, "--after", str(state["cursor"]), "--wait-seconds", "1"
            )
            if state["status"] not in ("prepared", "running"):
                break
        assert state["status"] == "success" and state["verdict"] == "approve", state
        if session:
            via_mcp = await action("review_status", review_id=ident)
            assert via_mcp["verdict"] == "approve"
        Path("/workspace/code.py").write_text("value = 3\n")
        if session:
            state = await action("review_recheck", review_id=ident,
                                 request_id="third", response={"responses": []})
        else:
            file.write_text('{"responses":[]}')
            state = cli("recheck", ident, "--request-id", "third", "--response", str(file))
        ident = state["review_id"]
        for _ in range(50):
            state = cli("events", ident, "--after", str(state["cursor"]), "--wait-seconds", "1")
            if state["status"] not in ("prepared", "running"):
                break
        assert state["status"] == "success" and state["verdict"] == "approve", state
        assert state["round"] == 3, state
        assert state["remaining_rounds"] is None and state["remaining_exchanges"] is None
        result = Path("/runs/artifacts/dialogue-check.json")
        result.write_text(json.dumps(state))
        print("CROSS_REVIEW_OK:" + transport, flush=True)

    if transport == "mcp":
        env = dict(os.environ)
        params = StdioServerParameters(command=command, args=["mcp"], env=env)
        async with stdio_client(params) as (reader, writer):  # noqa: SIM117 -- streams initialize ClientSession
            async with ClientSession(reader, writer) as session:
                await run(session)
    else:
        await run()
