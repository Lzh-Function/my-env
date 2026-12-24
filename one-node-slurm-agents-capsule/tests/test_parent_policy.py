"""Parent guard checks across the three worker hook formats, with no model or live workspace."""

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime/agentrun"
HOOKS = ROOT / "common/hooks"
sys.path.insert(0, str(RUNTIME))
import parent_policy as parent
import routing
import shared_lease


def edit(name="file.py", content="small"):
    return {"tool_name": "Write", "tool_input": {"file_path": name, "content": content}}


def shell(command):
    return {"tool_name": "Bash", "tool_input": {"command": command}}


def changes(*paths):
    body = "".join("*** Update File: " + p + "\n@@\n-old\n+new\n" for p in paths)
    return {"tool_name": "apply_patch", "tool_input": {"command": "*** Begin Patch\n" + body + "*** End Patch"}}


class ParentPolicy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.run = root / "run"
        (self.run / "live").mkdir(parents=True)
        (self.run / "prompt.txt").write_text("Wait for the user's first instruction.")
        self.store = root / "review"
        self.store.mkdir()
        self.file = root / "skills/delegate/routing.json"
        self.file.parent.mkdir(parents=True)
        self.rules = json.loads(routing.HOST_FILE.read_text())
        self.configure()
        self.enterContext(patch.dict(os.environ, AGENTRUN_DELEGATE_SKILLS_DIR=str(root / "skills"),
                                     AGENTRUN_WORKSPACE="/workspace"))

    def configure(self, **options):
        self.rules.setdefault("orchestration", {}).update(options)
        self.file.write_text(json.dumps(self.rules))
        return routing.Policy(self.file)

    def test_backward_defaults_validation_and_small_edit_selection(self):
        self.assertEqual(self.rules.pop("orchestration"), routing.ORCHESTRATION)
        self.file.write_text(json.dumps(self.rules))
        policy = routing.Policy(self.file)
        self.assertEqual(policy.orchestration, routing.ORCHESTRATION)
        self.assertEqual(policy.resolve("implementation", "small")["executor"], "parent")
        policy = self.configure(allow_parent_small_edits=False)
        self.assertEqual(policy.resolve("implementation", "small")["executor"], "delegate")
        self.assertIn("--reason", parent.before(self.run, edit()))
        self.assertEqual(policy.resolve("implementation", "small")["review_capability"], "code_review")
        for bad in ({"enforcement": "hard"}, {"role_reminder": 1}, {"require_review": "false"},
                    {"allow_parent_small_edits": []}, {"undocumented": True}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "orchestration"):
                self.rules["orchestration"] = bad
                self.configure()

    def test_balanced_escalation_does_not_block_small_corrections_or_control_tools(self):
        large = changes("src/a.py", "src/b.py", "src/c.py")
        self.assertIsNone(parent.before(self.run, large))
        note = parent.after(self.run, large)
        self.assertIn("parent --reason", note)
        self.assertIn("code_review --parent-review", note)
        self.assertNotIn("src/", note)
        self.assertIsNone(parent.guidance(self.run))
        self.assertIn("parent --reason", parent.before(self.run, changes("d.py", "e.py")))
        for action in (edit("README.md", "fix"), edit("/tmp/answer.py", "x"*6000),
                       edit("/runs/live/session_log.md", "y"*6000), shell("pytest -q > run.log"),
                       shell("procwatch start test -- bash -c 'sleep 300'"), shell("git diff HEAD"),
                       shell("agent-delegate wait-any --timeout 300"), shell("agent-delegate session-log OK"),
                       shell("agent-delegate task --capability implementation --task 'work'"),
                       shell("agent-review status review-x"), shell("true"),
                       {"tool_name": "Read", "tool_input": {"file_path": "src/a.py"}}):
            with self.subTest(command=action["tool_name"]):
                self.assertIsNone(parent.before(self.run, action))
                self.assertIsNone(parent.after(self.run, action))
        state = parent.status(self.run)
        self.assertTrue(state["review_due"])
        self.assertEqual(state["edits"], 2)
        self.assertEqual(state["paths"], ["README.md", "src/a.py", "src/b.py", "src/c.py"])
        parent.delegated(self.run, "documentation")
        self.assertEqual(parent.status(self.run)["delegations"], 1)
        self.assertTrue(parent.status(self.run)["review_due"])
        self.assertIsNone(parent.before(self.run, changes("d.py", "e.py")))

    def test_advisory_is_nonblocking_and_require_review_only_affects_parent_work(self):
        policy = self.configure(enforcement="advisory", require_review=False, allow_parent_small_edits=False)
        for _ in range(2):
            self.assertIsNone(parent.before(self.run, edit(content="x"*8000)))
            parent.after(self.run, edit(content="x"*8000))
        self.assertTrue(parent.status(self.run)["substantial"])
        self.assertFalse(parent.status(self.run)["review_due"])
        self.assertEqual(policy.resolve("implementation", "standard")["review_capability"], "code_review")

    def test_repeated_writes_and_shell_edit_targets(self):
        for _ in range(5):
            self.assertIsNone(parent.after(self.run, edit(content="x"*100)))
        self.assertIn("--parent-review", parent.after(self.run, edit(content="x"*100)))
        self.configure(enforcement="strict")
        self.assertIsNone(parent.before(self.run, edit("README.md", "typo")))
        self.assertIn("--reason", parent.before(self.run, edit(content="x"*550)))
        for action in (shell("sed -i -e 's/old/new/' -- one.py"),
                       shell(["bash", "-lc", "sed --in-place 's/old/new/' two.py"]),
                       shell(["python", "-c", "sed -i 's/old/new/' not_a_real_edit.py"])):
            parent.after(self.run, action)
        self.assertEqual(parent.status(self.run)["paths"], ["file.py", "one.py", "two.py"])

    def test_nested_codex_shell_denial_precedes_any_lease(self):
        self.configure(enforcement="strict")
        body = changes("a.py", "b.py")["tool_input"]["command"]
        for prefix in ("", "cd sub&&", "cd './sub' &&\n"):
            for argv in (False, True):
                with self.subTest(prefix=prefix, argv=argv):
                    command = prefix + "apply_patch <<'EOF'\n" + body + "\nEOF"
                    result = self.hook("codex", "PreToolUse", shell(["bash", "-lc", command] if argv else command))
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("--reason", result.stderr)
                    self.assertNotIn("active", shared_lease.parent_state(self.run))

    def test_guard_argv_shapes_preserve_login_node_and_git_rules(self):
        env = os.environ.copy()
        env.pop("SLURM_JOB_ID", None)
        for guard, cmd, expected in (
            ("check_login_node", ["bash", "-lc", "srun python train.py"], 0),
            ("check_login_node", ["/bin/bash", "-c", "python train.py"], 2),
            ("check_login_node", ["python", "train.py"], 2),
            ("git_branch_guard", ["/bin/sh", "-c", "git diff --stat"], 0),
            ("git_branch_guard", ["git", "rebase", "main"], 2),
            ("git_branch_guard", ["bash", "-lc", "git rebase main"], 2),
        ):
            with self.subTest(guard=guard, cmd=cmd):
                result = subprocess.run([sys.executable, str(HOOKS / (guard + ".py"))], env=env, check=False,
                                        input=json.dumps(shell(cmd)), capture_output=True, text=True, timeout=8)
                self.assertEqual(result.returncode, expected, result.stderr)

    def test_strict_exception_is_request_scoped_but_review_is_durable_and_revision_checked(self):
        self.configure(enforcement="strict", role_reminder=False)
        run, store = self.run, self.store
        parent.begin(run, "current user request", store=store)
        large = edit("main.py", "confidential text\n"*30)
        self.assertIsNone(parent.before(run, edit(), store=store))
        self.assertIn("--reason", parent.before(run, large, store=store))
        for invalid in ("", "   ", "\x1b", "too\nmany\nlines", "A"*321, 7):
            with self.assertRaises(ValueError):
                parent.allow(run, invalid, store=store)
        self.assertTrue(parent.allow(run, "Explicit user instruction", store=store)["direct"])
        parent.begin(run, "current user request", store=store)
        self.assertIsNone(parent.before(run, large, store=store))
        reminder = parent.after(run, large, store=store)
        self.assertIn("--parent-review", reminder)
        self.assertNotIn("Explicit user instruction", reminder)
        stale = parent.status(run, store=store)["revision"]
        parent.after(run, edit("extra.py"), store=store)
        self.assertFalse(parent.reviewed(run, stale, store=store))
        saved = (store / parent.STATE).read_text()
        self.assertNotIn("confidential text", saved)
        self.assertNotIn("current user request", saved)
        parent.begin(run, "new request", store=store)
        self.assertFalse(parent.status(run, store=store)["direct"])
        self.assertFalse(parent.status(run, store=store)["substantial"])
        self.assertIn("--reason", parent.before(run, large, store=store))
        parent.allow(run, "One more exception", store=store)
        resumed = run.parent / "resumed"
        resumed.mkdir()
        state = parent.status(resumed, store=store)
        self.assertFalse(state["direct"])
        self.assertTrue(state["review_due"])
        self.assertEqual(state["paths"], ["extra.py", "main.py"])
        self.assertTrue(parent.reviewed(resumed, state["revision"], store=store))
        self.assertFalse(parent.reviewed(resumed, state["revision"], store=store))
        self.assertFalse(parent.status(resumed, store=store)["review_due"])

    def test_hot_reload_suspends_enforcement_without_losing_review(self):
        large = edit(content="x"*4096)
        parent.after(self.run, large)
        previous = parent.status(self.run)
        self.rules["enabled"] = False
        self.configure()
        for invalid in (False, True):
            if invalid:
                self.file.write_text("broken")
            self.assertIsNone(parent.before(self.run, large))
            self.assertIsNone(parent.after(self.run, large))
            state = parent.status(self.run)
            self.assertFalse(state["enabled"])
            self.assertTrue(state["review_due"])
            self.assertEqual(state["revision"], previous["revision"])
        self.rules["enabled"] = True
        self.configure()
        self.assertIn("--reason", parent.before(self.run, large))
        parent.begin(self.run, "fresh")
        self.assertIsNone(parent.before(self.run, large))

    def test_parent_only_routes_and_missing_capabilities_stay_available(self):
        self.rules["rules"] = [
            {"id": "local", "enabled": True, "when": {"capability": "implementation"}, "executor": "parent"},
            {"id": "local-docs", "enabled": True, "when": {"capability": "documentation", "language": "fr"},
             "executor": "parent"},
            self.rules["rules"][4],
        ]
        self.configure(enforcement="strict", allow_parent_small_edits=False)
        for action in (edit(content="x"*4096), edit("README.md", "x"*4096), shell("grep URL file.py")):
            self.assertIsNone(parent.before(self.run, action))
            self.assertIsNone(parent.after(self.run, action))
        self.assertEqual(parent.status(self.run)["edits"], 0)
        self.assertFalse(parent.status(self.run)["review_due"])

    def test_shell_activity_is_scoped_and_private_targets_are_never_published(self):
        for action in (shell("printf '%s' 'not a command'"), shell("cat /workspace/src/foo.py"),
                       shell("cat > /scratch/test.py <<'EOF'\n" + "x"*4096 + "\nEOF"),
                       shell("cd /workspace && pytest -q"), shell("procwatch status run"),
                       edit("/workspace/.env", "sensitive"), edit("file.py") | {"agent_id": "nested"},
                       edit("bad.py") | {"hook_event_name": "PostToolUseFailure"},
                       edit("refused.py") | {"hook_event_name": "PermissionDenied"},
                       edit("cancelled.py") | {"tool_response": {"interrupted": True}}):
            self.assertIsNone(parent.after(self.run, action))
        self.assertEqual(parent.status(self.run)["edits"], 0)
        for action in (shell("sed -i 's/old/new/g' main.py"),
                       shell(["bash", "-lc", "printf 'test' > report.tex"]),
                       changes("/workspace/other.md", "/workspace/.env", "/workspace/.git/sensitive", "/runs/log")):
            parent.after(self.run, action)
        state = parent.status(self.run)
        self.assertEqual(state["paths"], ["main.py", "other.md", "report.tex"])
        self.assertTrue(state["partial"])
        self.assertTrue(state["review_due"])
        self.assertNotIn(".env", (self.run / parent.STATE).read_text())

    def test_read_hints_need_variety_never_block_and_defer_for_agy(self):
        self.configure(enforcement="strict")
        for _ in range(20):
            self.assertIsNone(parent.after(self.run, shell("rg single file")))
        for n in range(10):
            action = shell("rg identifier" + str(n)) | {"agent": "antigravity"}
            self.assertIsNone(parent.before(self.run, action))
            self.assertIsNone(parent.after(self.run, action))
        self.assertIn("independent investigations", parent.guidance(self.run))
        self.assertIsNone(parent.guidance(self.run))
        self.assertFalse(parent.status(self.run)["review_due"])
        self.assertNotIn("identifier", (self.run / parent.STATE).read_text())
        parent.delegated(self.run, "investigation")
        notes = [parent.after(self.run, shell("rg identifier" + str(n))) for n in range(20)]
        self.assertEqual(sum(map(bool, notes)), 1)

    def test_concurrent_reads_merge_and_busy_bookkeeping_lock_does_not_stall(self):
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(lambda _: parent.after(self.run, shell("cat a.py")), range(16)))
        self.assertEqual(parent.status(self.run)["reads"], 16)
        with (self.run / "orchestration/parent-work.lock").open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            start = time.monotonic()
            self.assertIsNone(parent.after(self.run, shell("cat b.py")))
            self.assertLess(time.monotonic() - start, 2)
        parent.after(self.run, shell("cat b.py"))
        self.assertEqual(parent.status(self.run)["reads"], 17)

    def test_slow_first_edit_keeps_simultaneous_reads_and_its_review_obligation(self):
        writing = threading.Event()
        write = parent.safe_files.write

        def slow_first_write(*args, **kwargs):
            if not writing.is_set():
                writing.set()
                time.sleep(.35)
            write(*args, **kwargs)

        with patch.object(parent.safe_files, "write", slow_first_write), ThreadPoolExecutor(6) as pool:
            first = pool.submit(parent.after, self.run, changes("a.py", "b.py", "c.py"))
            self.assertTrue(writing.wait(5))
            list(pool.map(lambda _: parent.after(self.run, shell("cat private-name.txt")), range(16)))
            self.assertIn("parent-review", first.result())
        state = parent.status(self.run)
        self.assertEqual((state["reads"], state["edits"], state["review_due"]), (16, 1, True))
        self.assertNotIn("private-name", (self.run / parent.STATE).read_text())
        self.assertEqual(len((self.run / "orchestration/parent-history.jsonl").read_text().splitlines()), 1)

    def test_other_hook_progress_has_a_deadline_and_stalled_locks_get_no_extra_wait(self):
        parent.after(self.run, shell("cat a.py"))

        def exercise(progress, unlock, expected):
            with patch.object(parent, "time") as clock, (self.run / "orchestration/parent-work.lock").open("rb") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                before = parent.status(self.run)["reads"]
                elapsed, updates = 0, 0

                def advance(delay):
                    nonlocal elapsed, updates
                    elapsed += delay
                    if progress and elapsed >= .15 + .25 * updates:
                        # Simulate another process atomically replacing the record under its lock.
                        state = json.loads((self.run / parent.STATE).read_text())
                        state["reads"] += 1
                        parent.safe_files.write(self.run / parent.STATE, json.dumps(state), self.run)
                        updates += 1
                    if unlock and elapsed >= .35:
                        fcntl.flock(stream, fcntl.LOCK_UN)

                clock.monotonic.side_effect = lambda: elapsed
                clock.sleep.side_effect = advance
                parent.after(self.run, shell("cat b.py"))
                self.assertAlmostEqual(elapsed, expected, delta=.02)
                self.assertEqual(parent.status(self.run)["reads"], before + updates + int(unlock))

        for progress, unlock, expected in ((False, False, .25), (True, True, .35), (True, False, 1)):
            with self.subTest(progress=progress, unlock=unlock):
                exercise(progress, unlock, expected)

    def test_separate_cli_hooks_keep_edits_behind_an_unpublished_read(self):
        commands = [
            ("claude", edit("one.py")),
            ("codex", changes("two.py")),
            ("antigravity", {"name": "write_file", "args": {"Path": "three.py", "Content": "x"}}),
        ]
        with ThreadPoolExecutor(3) as pool:
            with parent._update(self.run, None) as state:
                state["reads"] += 1
                jobs = [pool.submit(self.hook, agent, "PostToolUse", tool) for agent, tool in commands]
                time.sleep(.55)  # no visible record until the first writer releases its lock
            for job in jobs:
                result = job.result()
                self.assertEqual(result.returncode, 0, result.stderr)
        state = parent.status(self.run)
        self.assertEqual((state["reads"], state["edits"], state["review_due"]), (1, 3, True))
        self.assertEqual(state["paths"], ["one.py", "three.py", "two.py"])
        self.assertEqual((self.run / "orchestration/parent-work.writing").read_bytes(), b"")

    def test_work_marker_cannot_extend_scheduler_calls_or_redirect_writes(self):
        with parent._update(self.run, None), patch.object(parent, "time") as clock:
            clock.monotonic.side_effect = [0, .26]
            with self.assertRaisesRegex(ValueError, "record busy"):
                parent.allow(self.run, "one correction")
            clock.sleep.assert_not_called()
        flag = self.run / "orchestration/parent-work.writing"
        outside = self.run.parent / "other"
        outside.write_text("untouched")
        flag.unlink()
        flag.symlink_to(outside)
        parent.after(self.run, edit())
        self.assertEqual(parent.status(self.run)["edits"], 1)
        self.assertTrue(flag.is_symlink())
        self.assertEqual(outside.read_text(), "untouched")

    def test_untrusted_state_and_symlinks_do_not_change_other_files(self):
        parent.begin(self.run, "synthetic")
        metadata = self.run / parent.STATE
        outside = self.run.parent / "untouchable"
        outside.write_text("not part of run")
        metadata.unlink()
        metadata.symlink_to(outside)
        self.assertIsNone(parent.after(self.run, edit()))
        self.assertIsNone(parent.before(self.run, shell("pytest")))
        self.assertIsNone(parent.guidance(self.run))
        self.assertEqual(outside.read_text(), "not part of run")
        self.assertTrue(metadata.is_symlink())

    def hook(self, agent, event, tool):
        script = "block_dangerous_command.py" if event == "PreToolUse" else "record_file_changes.py"
        env = dict(os.environ, PYTHONPATH=str(RUNTIME), AGENTRUN_ROLE="orchestrator",
                   AGENTRUN_DIR=str(self.run), SLURM_JOB_ID="1")
        command = [sys.executable]
        if agent != "claude":
            command.append(str(HOOKS / "worker_hook.py"))
        if agent == "antigravity":
            command.extend(["--antigravity", event])
            payload = {"hookEventName": event, "conversationId": "abc", "cwd": "/workspace", "toolCall": tool}
        else:
            payload = {"hook_event_name": event, "session_id": "abc", "cwd": "/workspace", **tool}
        return subprocess.run([*command, str(HOOKS / script)], env=env, text=True,
                              input=json.dumps(payload), capture_output=True, timeout=8, check=False)

    def test_no_denial_takes_a_lease_on_any_cli_and_ordinary_edits_release_it(self):
        self.configure(enforcement="strict")
        for agent, large, small in (
            ("claude", edit(content="x"*4096), edit()),
            ("codex", changes("one", "two"), changes("one")),
            ("antigravity", {"name": "write_file", "args": {"Path": "main.py", "Content": "x"*4096}},
             {"name": "write_file", "args": {"Path": "main.py", "Content": "x"}}),
        ):
            with self.subTest(agent=agent):
                parent.begin(self.run, agent)
                denial = self.hook(agent, "PreToolUse", large)
                self.assertIn("--reason", denial.stdout + denial.stderr)
                self.assertEqual(denial.returncode, 0 if agent == "antigravity" else 2)
                self.assertNotIn("active", shared_lease.parent_state(self.run))
                for event in ("PreToolUse", "PostToolUse"):
                    result = self.hook(agent, event, small)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertNotIn("deny", result.stdout)
                self.assertNotIn("active", shared_lease.parent_state(self.run))
                self.assertEqual(parent.status(self.run)["edits"], 1)
                self.assertFalse(parent.status(self.run)["review_due"])

    def test_antigravity_guidance_arrives_once_on_following_model_step(self):
        def invoke(n):
            payload = {"hookEventName": "PreInvocation", "initialNumSteps": 1, "invocationNum": n,
                       "lastUserInput": "Work on the feature", "conversationId": "abc"}
            result = subprocess.run([sys.executable, str(HOOKS / "worker_hook.py"), "--antigravity",
                                     "PreInvocation", str(HOOKS / "session_log.py")],
                                    input=json.dumps(payload), check=True, capture_output=True, text=True, timeout=8,
                                    env=dict(os.environ, PYTHONPATH=str(RUNTIME), AGENTRUN_ROLE="orchestrator",
                                             AGENTRUN_DIR=str(self.run)))
            return result.stdout

        self.assertIn("Orchestrator", invoke(1))
        tool = {"name": "multi_replace_file_content", "args": {"TargetFile": "main.py",
                "ReplacementChunks": [{"TargetContent": "x", "ReplacementContent": "y"*4096}]}}
        for event in ("PreToolUse", "PostToolUse"):
            result = self.hook("antigravity", event, tool)
            self.assertEqual(result.returncode, 0)
            self.assertNotIn("deny", result.stdout)
            self.assertNotIn("--parent-review", result.stdout)
        self.assertIn("--parent-review", invoke(2))
        self.assertNotIn("--parent-review", invoke(3))
        self.assertNotIn("active", shared_lease.parent_state(self.run))
        self.assertTrue(parent.status(self.run)["review_due"])
