"""Cross-CLI Stop, lease, wait and notification recovery with no model or terminal required."""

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

import background_watch
import inbox
import parent_process
import parent_wait
import shared_lease

TASK = "t-" + "1" * 20
DELEGATE = "d-20261217-123456-abcdef"
REVIEW = "review-" + "a" * 32


class Parent(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.live = self.root / "live"
        self.pc = self.live / "processes"
        self.pc.mkdir(parents=True)
        (self.root / "prompt.txt").write_text(inbox.INTERACTIVE_PROMPT)
        paths = self.root / "paths.json"
        paths.write_text(json.dumps({"runs": str(self.root)}))
        self.env = dict(os.environ, AGENTRUN_ROLE="orchestrator", AGENTRUN_DIR=str(self.root),
                        PYTHONPATH=str(RUNTIME), AGENTRUN_DELEGATE_PATHS=str(paths), SLURM_JOB_ID="1",
                        AGENTRUN_DELEGATE_RUNTIME=str(self.root / "no-service"), AGENTRUN_TERMINAL_RELAY="0")
        self.env.pop("CLAUDE_PROJECT_DIR", None)
        self.watch = background_watch.Watch(self.live)

    def process(self, name="sweep-ref6", **fields):
        record = {"name": name, "started_epoch": 1000, "pid": os.getpid(), "seen": False,
                      "log": "/runs/live/processes/" + name + ".log", "command": ["secret-command"]}
        record.update(fields)
        path = self.pc / (name + ".json")
        inbox.write_json(path, record)
        return path

    def hook(self, agent, event="Stop", script="session_log", **kw):
        cmd = [sys.executable]
        env = self.env.copy()
        if agent == "claude":
            env["CLAUDE_PROJECT_DIR"] = "/workspace"
        else:
            cmd.append(str(HOOKS / "worker_hook.py"))
        if agent == "antigravity":
            cmd.extend(["--antigravity", event])
            body = {"conversationId": "one", "hookEventName": event, "continuationActive": True,
                        "terminationReason": "NO_TOOL_CALL"}
        else:
            body = {"session_id": "one", "hook_event_name": event, "stop_hook_active": True}
        result = subprocess.run(cmd + [str(HOOKS / (script + ".py"))], input=json.dumps(body | kw),
                                env=env, text=True, capture_output=True, timeout=10, check=False)
        self.assertIn(result.returncode, [0, 2], result.stderr)
        return json.loads(result.stdout or "{}")

    def test_all_parents_get_one_finite_wait_then_see_the_unannounced_result(self):
        for n, agent in enumerate(("codex", "antigravity", "claude")):
            with self.subTest(agent=agent):
                self.process(started_epoch=1000 + n)
                answer = self.hook(agent)
                self.assertEqual(answer["decision"], "continue" if agent == "antigravity" else "block")
                self.assertIn("agent-delegate wait-any --timeout 300", answer["reason"])
                self.assertNotIn("secret-command", answer["reason"])
                self.assertFalse(self.hook(agent))
                self.process(started_epoch=1000 + n, ended_epoch=1100 + n, exit_code=5)
                self.assertIn("sweep-ref6 (exited)", self.hook(agent)["reason"])
                self.assertFalse(self.hook(agent))
                parent_process.process(self.root, "sweep-ref6", tail=0)
                self.assertFalse(self.hook(agent))
        self.assertFalse(inbox.delivered(self.live))
        self.assertFalse(inbox.pending(self.live))

    def test_cli_wait_does_not_start_or_depend_on_the_service_or_workspace(self):
        self.process()
        command = "agent-delegate wait-any --timeout 15"
        with shared_lease.gate(self.root, True):
            for before in (True, False):
                shared_lease.parent_hook({"tool_name": "Bash", "tool_input": {"command": command}}, before, self.root)
            with self.assertRaises(ValueError):
                shared_lease.parent_hook({"tool_name": "Bash", "tool_input": {"command": command+"; touch file"}},
                                         True, self.root)
            proc = subprocess.Popen([str(RUNTIME / "agent-delegate"), "wait-any", "--timeout", "15"],
                                    env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                time.sleep(.25)
                self.assertIsNone(proc.poll())
                self.process(ended_epoch=1200, exit_code=9)
                output, errors = proc.communicate(timeout=8)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
            self.assertEqual(proc.returncode, 0, errors)
            self.assertEqual(json.loads(output)["attention"], [
                {"kind": "process", "id": "sweep-ref6", "status": "exited", "exit_code": 9}])
            self.assertNotIn("secret", output)
            self.assertFalse((self.root / "no-service").exists())
        self.assertFalse(shared_lease.parent_state(self.root))

    def test_suspended_service_starter_cannot_block_wait_or_hold_another_caller_forever(self):
        runtime = Path(self.env["AGENTRUN_DELEGATE_RUNTIME"])
        runtime.mkdir()
        with (runtime / "start.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            # Shorten only the startup deadline. A regression to blocking flock fails at the
            # subprocess timeout without hanging the suite.
            test = """import runpy, sys
client = runpy.run_path(sys.argv[1])
client['ensure_service'].__globals__['START_SECONDS'] = .05
try:
    client['ensure_service']()
except client['Unavailable'] as e:
    print(str(e))
print(client['call']('wait_any', {})['next_action'])
"""
            result = subprocess.run([sys.executable, "-c", test, str(RUNTIME / "agent-delegate")],
                                    env=self.env, text=True, capture_output=True, timeout=8, check=True)
            self.assertIn("時間切れ", result.stdout)
            self.assertIn("idle", result.stdout)
            self.assertEqual(os.listdir(runtime), ["start.lock"])

    def test_background_tools_and_auto_denial_never_orphan_a_lease(self):
        monitor = self.hook("claude", "PreToolUse", "block_dangerous_command", tool_name="Monitor",
                            tool_input={"command": "while true; do echo alive; sleep 300; done"})
        self.assertEqual(monitor["decision"], "block")
        self.assertIn("wait-any", monitor["reason"])
        for args in ({"ws": "wss://example.invalid"}, {"command": "agent-delegate wait-any --timeout 60"}):
            self.assertFalse(self.hook("claude", "PreToolUse", "block_dangerous_command",
                                       tool_name="Monitor", tool_input=args))
        daemon = {"name": "run_command", "args": {"IsDaemon": True, "CommandLine": "sleep 60"}}
        self.assertEqual(self.hook("antigravity", "PreToolUse", "block_dangerous_command",
                                   toolCall=daemon)["decision"], "deny")
        self.assertFalse(shared_lease.parent_state(self.root))
        bash = {"tool_name": "Bash", "tool_input": {"command": "true"}, "tool_use_id": "a"}
        self.assertFalse(self.hook("claude", "PreToolUse", "block_dangerous_command", **bash))
        self.assertIn("active", shared_lease.parent_state(self.root))
        self.hook("claude", "PermissionDenied", "record_file_changes", **bash)
        self.assertFalse(shared_lease.parent_state(self.root))

    def test_foreground_heartbeat_is_caught_across_shell_adapters(self):
        loop = "while true; do procwatch list; sleep 300; done"
        for agent in ("claude", "codex", "antigravity"):
            args = {"tool_name": "Bash", "tool_input": {"command": loop}}
            if agent == "antigravity":
                args = {"toolCall": {"name": "run_command", "args": {"CommandLine": loop}}}
            answer = self.hook(agent, "PreToolUse", "block_dangerous_command", **args)
            self.assertIn("wait-any", answer["reason"])
            self.assertFalse(shared_lease.parent_state(self.root))
        for command in ("timeout 5 bash -c '" + loop + "'", "while :; do test -f ready && break; sleep 1; done",
                        "printf '%s' '" + loop + "'", "procwatch start demo -- bash -c '" + loop + "'"):
            call = {"tool_name": "Bash", "tool_input": {"command": command}}
            self.assertFalse(self.hook("claude", "PreToolUse", "block_dangerous_command", **call))
            self.hook("claude", "PostToolUse", "record_file_changes", **call)
            self.assertNotIn("active", shared_lease.parent_state(self.root))

    def test_interrupt_retires_only_its_own_turn_and_does_not_take_inbox(self):
        inbox.put(self.live, "process", "private result", process="sweep-ref6", signal=9)
        self.hook("codex", "PreToolUse", "block_dangerous_command", turn_id="new",
                  tool_name="Bash", tool_input={"command": "sleep 120"})
        for fields in ({"turn_id": "old"}, {"turn_id": "new", "session_id": "other"}, {},
                       {"turn_id": "new", "agent_id": "sub"}):
            self.assertFalse(self.hook("codex", "Interrupt", **fields))
            self.assertIn("active", shared_lease.parent_state(self.root))
        self.hook("codex", "PostToolUse", "record_file_changes", turn_id="old",
                  tool_name="Bash", tool_input={"command": "sleep 120"})
        self.assertIn("active", shared_lease.parent_state(self.root))
        self.assertFalse(shared_lease.hooks_ready(self.root))
        self.assertFalse(self.hook("codex", "Interrupt", turn_id="new"))
        self.assertFalse(shared_lease.parent_state(self.root))
        self.assertFalse(self.hook("antigravity", terminationReason="ERROR"))
        self.assertEqual(len(inbox.pending(self.live)), 1)
        answer = self.hook("codex", "UserPromptSubmit")
        self.assertIn("sweep-ref6 signal 9", str(answer))
        self.assertIn("sweep-ref6 signal 9", self.hook("codex")["reason"])
        self.assertFalse(self.hook("codex"))

    def test_receipt_tracking_on_antigravity(self):
        item = inbox.put(self.live, "review", "private answer", review_id=REVIEW, outcome="waiting_reply")
        answer = self.hook("antigravity", "PreInvocation")
        self.assertIn(inbox.receipt(item), answer["injectSteps"][0]["systemMessage"]["systemMessage"])
        transcript = self.root / "log"
        transcript.write_text(json.dumps({"type": "PLANNER_RESPONSE", "content": inbox.receipt(item)}))
        self.assertFalse(self.hook("antigravity", transcriptPath=str(transcript)))
        self.assertEqual(inbox.receipt_ids(self.live)["seen"], [item["id"]])

    def test_no_interactive_wait_for_batch_overseer_delegate_or_failed_turn(self):
        self.process()
        self.assertFalse(self.hook("claude", agent_id="sub"))
        self.assertFalse(self.hook("claude", "StopFailure", error_type="authentication_failed"))
        self.assertFalse(self.hook("antigravity", terminationReason="CANCELLED"))
        with patch.dict(self.env, AGENTRUN_ROLE="delegate"):
            self.assertFalse(self.hook("codex"))
            cp = subprocess.run([str(RUNTIME / "agent-delegate"), "wait-any", "--timeout", "1"],
                                env=self.env, capture_output=True, timeout=5, check=False)
            self.assertEqual(cp.returncode, 3)
        (self.root / "overseer.json").write_text("{}")
        self.assertFalse(self.hook("codex"))
        self.assertIsNone(background_watch.start(self.root))
        (self.root / "overseer.json").unlink()
        (self.root / "prompt.txt").write_text("batch")
        self.assertFalse(self.hook("codex"))
        self.assertIsNone(background_watch.start(self.root))

    def test_timeout_changes_and_an_incoming_message_without_claiming_it(self):
        for invalid in (None, 0, True, 1.0, 541):
            with self.assertRaises(ValueError):
                parent_wait.wait(self.live, invalid)
        self.assertEqual(parent_wait.wait(self.live)["next_action"], "idle")
        self.process()
        self.assertTrue(parent_wait.wait(self.live, 1)["timed_out"])
        parent_wait.publish(self.live, TASK, "running")
        parent_wait.publish(self.live, DELEGATE, "installing")
        parent_wait.publish(self.live, REVIEW, "prepared")
        thread = threading.Timer(.1, lambda: inbox.put(self.live, "user", "do not quote in results"))
        thread.start()
        with patch.object(parent_wait, "CHECK_SECONDS", .02):
            state = parent_wait.wait(self.live, 3)
        thread.join()
        self.assertTrue(state["inbox_pending"])
        self.assertFalse(state["timed_out"])
        self.assertNotIn("do not quote", str(state))
        self.assertEqual({i["kind"] for i in state["active"]}, {"process", "review", "delegate", "task"})
        self.assertEqual(len(inbox.take(self.live, "hook-stop")), 1)
        parent_wait.publish(self.live, TASK, "waiting")
        self.assertEqual(parent_wait.wait(self.live)["attention"][0]["status"], "waiting")

    def test_wait_for_prerequisite_is_independent_of_other_work(self):
        prerequisite, dependent, nested = ("t-" + char * 20 for char in "abc")
        parent_wait.publish(self.live, TASK, "running")
        parent_wait.publish(self.live, prerequisite, "reviewing")
        parent_wait.publish(self.live, dependent, "waiting", depends_on=[prerequisite])
        parent_wait.publish(self.live, nested, "waiting", depends_on=[dependent])
        self.assertFalse(parent_wait.snapshot(self.live)[1])
        parent_wait.publish(self.live, prerequisite, "verified")
        self.assertEqual([i["id"] for i in parent_wait.wait(self.live)["attention"]], [prerequisite])
        parent_wait.publish(self.live, prerequisite, None)  # result read, not yet confirmed
        state = parent_wait.wait(self.live, 1)
        self.assertEqual(state["attention"], [{"kind": "task", "id": dependent, "status": "waiting"}])
        self.assertEqual(state["active"], [{"kind": "task", "id": TASK, "status": "running"}])

    def test_autonomous_recovery_of_an_exit_without_a_supervisor_notice(self):
        with patch.object(background_watch, "INTERVAL", .05):
            running = background_watch.start(self.root)
            self.addCleanup(running.stopping.set)
            self.process(ended_epoch=1100, exit_code=17)
            deadline = time.monotonic() + 5
            while not inbox.pending(self.live) and time.monotonic() < deadline:
                time.sleep(.05)
            item, = inbox.take(self.live, "hook-prompt")
            self.assertIn("sweep-ref6 exit 17", inbox.receipt(item))
            self.assertNotIn("secret-command", str(item))
            running.stopping.set()

    def test_full_queue_loss_claim_without_read_and_reused_name(self):
        path = self.process(ended_epoch=1100, exit_code=4)
        for _ in range(inbox.PENDING_LIMIT):
            inbox.put(self.live, "user", "full")
        self.watch.check()
        self.assertEqual(inbox.watch_status(self.live)["status"], "retrying")
        self.assertEqual(len(inbox.take(self.live, "hook-stop")), inbox.PENDING_LIMIT)
        self.watch.check()
        self.assertEqual(inbox.watch_status(self.live)["status"], "ok")
        self.assertEqual(inbox.watch_status(self.live)["recovered"], 1)
        self.watch.check()
        item, = inbox.take(self.live, "terminal")
        self.assertEqual(item["exit_code"], 4)
        self.watch.check()
        self.assertFalse(inbox.pending(self.live))
        with patch("task_notice.RESULT_GRACE", 0):
            self.watch.check()
            self.assertTrue(inbox.take(self.live, "hook-stop")[0]["result_reminder"])
            self.assertEqual(inbox.watch_status(self.live)["reminders"], 1)
            self.watch.check()
            self.assertFalse(inbox.pending(self.live))
            parent_process.process(self.root, "sweep-ref6", tail=0)
            self.assertFalse(json.loads(path.read_text())["seen"])
            self.assertEqual(parent_wait.snapshot(self.live), ([], []))
            self.process(started_epoch=1200, ended_epoch=1250, signal=15)
            self.watch.check()
            notice, = inbox.pending(self.live)
            self.assertIn("signal 15", inbox.receipt(inbox.read(notice)))
            notice.unlink()
            self.watch.check()
            self.assertTrue(inbox.take(self.live, "hook-stop")[0]["result_reminder"])

    def test_primary_notice_and_foreground_or_checked_job_do_not_get_reposted(self):
        self.process(ended_epoch=1100, exit_code=4)
        inbox.put(self.live, "process", "normal", process="sweep-ref6", ended_epoch=1100, exit_code=4)
        self.process("seen", seen=True, ended_epoch=1100, signal=9)
        self.watch.check()
        self.assertEqual(len(inbox.take(self.live, "hook-stop")), 1)
        parent_process.process(self.root, "sweep-ref6", tail=0)
        with patch("task_notice.RESULT_GRACE", 0):
            self.watch.check()
        self.assertFalse(inbox.pending(self.live))

    def test_a_burst_larger_than_the_inbox_retries_only_the_overflow(self):
        names = {f"job{i:02}" for i in range(inbox.PENDING_LIMIT + 5)}
        for name in names:
            self.process(name, exit_code=0, ended_epoch=1100, notification_id=None)
        self.watch.check()
        self.assertEqual(inbox.watch_status(self.live)["status"], "retrying")
        first = inbox.take(self.live, "hook-midturn")
        self.assertEqual(len(first), inbox.PENDING_LIMIT)
        self.watch.check()
        second = inbox.take(self.live, "terminal")
        self.assertEqual(len(second), 5)
        self.assertCountEqual([m["process"] for m in first + second], names)
        self.watch.check()
        self.assertFalse(inbox.pending(self.live))
        self.assertEqual(inbox.watch_status(self.live)["status"], "ok")

    def test_current_procwatch_matches_the_exit_without_rescanning_all_messages(self):
        first = inbox.put(self.live, "process", "normal", process="train", started_epoch=1000,
                          ended_epoch=1100, exit_code=7)
        self.process("train", ended_epoch=1100, exit_code=7, notification_id=first["id"])
        inbox.take(self.live, "terminal")
        with patch.object(inbox, "delivered", side_effect=AssertionError("no history scan")):
            self.watch.check()
            self.assertFalse(inbox.pending(self.live))
            parent_process.process(self.root, "train", tail=0)
            self.watch.check()
            with patch.object(parent_process, "_record", side_effect=AssertionError("no reread")):
                self.watch.check()
            # The old ID cannot mask a different generation or a different process.
            self.process("train", started_epoch=1100, ended_epoch=1210, signal=9, notification_id=first["id"])
            self.process("train2", ended_epoch=1100, exit_code=7, notification_id=first["id"])
            self.watch.check()
            self.assertEqual({m["process"] for m in inbox.take(self.live, "hook-stop")}, {"train", "train2"})

    def test_claim_during_a_message_lookup_does_not_trigger_a_duplicate(self):
        msg = inbox.put(self.live, "process", "normal", process="train", started_epoch=1000, ended_epoch=1110)
        read = inbox.read

        def claim(path):
            if path.parent == inbox.folder(self.live):
                with patch.object(inbox, "read", read):
                    inbox.take(self.live, "hook-midturn")
            return read(path)

        with patch.object(inbox, "read", claim):
            self.assertFalse(inbox.follow_up_due(self.live, msg["id"], 0, 60))

    def test_active_review_service_owns_first_delivery_then_watcher_follows_up(self):
        parent_wait.publish(self.live, REVIEW, "waiting_reply")
        with patch.object(background_watch, "GRACE", 0), patch("task_notice.RESULT_GRACE", 0):
            self.watch.check()
            self.assertFalse(inbox.pending(self.live))
            first = inbox.put(self.live, "review", "question", review_id=REVIEW, outcome="waiting_reply")
            parent_wait.publish(self.live, REVIEW, "waiting_reply", first["id"])
            self.watch.check()
            self.assertEqual(len(inbox.take(self.live, "terminal")), 1)
            self.watch.check()
            self.assertTrue(inbox.take(self.live, "hook-stop")[0]["result_reminder"])
            parent_wait.publish(self.live, REVIEW, None)
            self.watch.check()
            self.assertFalse(self.watch.posted)

    def test_stale_monitor_or_unconfirmed_terminal_disables_yield_advice(self):
        with patch.dict(os.environ, AGENTRUN_TERMINAL_RELAY="1"), \
                inbox.listener(self.live, inbox.WATCH_LOCK), inbox.listener(self.live, inbox.RELAY_LOCK):
            self.watch.check()
            inbox.write_json(self.live / inbox.RELAY_STATUS, {"at": time.time(), "reason": "ready"})
            self.assertEqual(inbox.idle_delivery(self.live, "codex"), "terminal")
            inbox.mark_unconfirmed(self.live, ["id"])
            self.assertIsNone(inbox.idle_delivery(self.live, "codex"))
            inbox.mark_stopped(self.live)
            self.assertEqual(inbox.idle_delivery(self.live, "antigravity"), "terminal")
            state = inbox.watch_status(self.live)
            inbox.write_json(self.live / inbox.WATCH_STATUS, dict(state, at=time.time()-100, private="secret"))
            self.assertEqual(inbox.watch_status(self.live)["status"], "stale")
            self.assertNotIn("secret", str(inbox.watch_status(self.live)))
            self.assertIsNone(inbox.idle_delivery(self.live, "antigravity"))

    def test_concurrent_receipt_handovers_merge_and_keep_only_ids(self):
        for i in range(10):
            inbox.put(self.live, "process", "private", process=f"job{i}", exit_code=i)
        items = inbox.take(self.live, "terminal")
        self.assertIn(inbox.receipt(items[0]), inbox.render(items))
        with ThreadPoolExecutor(5) as pool:
            list(pool.map(lambda item: inbox.track_receipts(self.live, [item]), items))
        self.assertCountEqual(inbox.receipt_ids(self.live)["pending"], [item["id"] for item in items])
        self.assertNotIn("private", (self.live / inbox.RECEIPTS).read_text())
        self.assertFalse(inbox.check_receipts(self.live, "\n".join(map(inbox.receipt, items))))
        self.assertCountEqual(inbox.receipt_ids(self.live)["seen"], [item["id"] for item in items])

    def test_busy_hook_saves_concurrent_handoffs_until_stop_without_bodies_or_duplicate_reminders(self):
        items = []
        for i, via in enumerate(("terminal", "hook-prompt", "hook-midturn")):
            inbox.put(self.live, "process", "private", process=f"job{i}", exit_code=i)
            items.extend(inbox.take(self.live, via))
        ids = [item["id"] for item in items]
        with inbox.receipt_lock(self.live) as held, ThreadPoolExecutor(3) as pool:
            self.assertTrue(held)
            list(pool.map(lambda item: inbox.track_receipts(self.live, [item]), items))
            self.assertCountEqual(inbox.receipt_ids(self.live)["pending"], ids)
            self.assertEqual(set(inbox.notification_progress(self.live)), set(ids))
            self.assertFalse((self.live / inbox.RECEIPTS).exists())
            for path in (self.live / inbox.DEFERRED).iterdir():
                self.assertNotIn("private", path.read_text())
                self.assertNotIn("job", path.read_text())
        self.assertCountEqual(inbox.check_receipts(self.live, ""), list(map(inbox.receipt, items)))
        self.assertFalse(list((self.live / inbox.DEFERRED).iterdir()))
        self.assertFalse(inbox.check_receipts(self.live, "\n".join(map(inbox.receipt, items))))
        self.assertCountEqual(inbox.receipt_ids(self.live)["seen"], ids)
        self.assertFalse(inbox.check_receipts(self.live, ""))
        self.assertFalse(inbox.pending(self.live))

    def test_busy_receipt_queue_does_not_follow_links(self):
        outside = self.root / "other"
        outside.mkdir()
        (self.live / inbox.DEFERRED).symlink_to(outside, target_is_directory=True)
        item = inbox.put(self.live, "process", "private")
        with inbox.receipt_lock(self.live):
            inbox.result_read(self.live, item["id"])
        self.assertFalse(list(outside.iterdir()))
        self.assertFalse(inbox.notification_progress(self.live))
        self.assertEqual(inbox.take(self.live, "hook-stop")[0]["id"], item["id"])

    def test_busy_stop_remembers_only_the_lines_already_shown(self):
        shown = inbox.put(self.live, "process", "private", process="first", exit_code=0)
        missing = inbox.put(self.live, "process", "private", process="second", exit_code=1)
        inbox.track_receipts(self.live, inbox.take(self.live, "terminal"))
        with inbox.receipt_lock(self.live):
            self.assertFalse(inbox.check_receipts(self.live, "private reply\n" + inbox.receipt(shown)))
            self.assertEqual(inbox.receipt_ids(self.live)["seen"], [shown["id"]])
            for path in (self.live / inbox.DEFERRED).iterdir():
                self.assertNotIn("private", path.read_text())
        self.assertEqual(inbox.check_receipts(self.live, ""), [inbox.receipt(missing)])
        self.assertFalse(inbox.check_receipts(self.live, ""))
        self.assertNotIn("visible", inbox.notification_progress(self.live)[missing["id"]])
        self.assertNotIn("read", inbox.notification_progress(self.live)[shown["id"]])

    def test_handoff_during_receipt_merge_survives_cleanup(self):
        for name in ("first", "second", "during"):
            inbox.put(self.live, "process", "private", process=name, exit_code=0)
        first, second, during = inbox.take(self.live, "terminal")
        with inbox.receipt_lock(self.live):
            inbox.track_receipts(self.live, [first])
        write = inbox.write_json

        def deliver_mid_write(path, value):
            if path.name == inbox.PROGRESS:
                inbox.track_receipts(self.live, [during])
            write(path, value)

        with patch.object(inbox, "write_json", side_effect=deliver_mid_write):
            inbox.track_receipts(self.live, [second])
        self.assertCountEqual(inbox.check_receipts(self.live, ""), list(map(inbox.receipt, (first, second, during))))
        self.assertFalse(inbox.check_receipts(self.live, ""))
        self.assertFalse(list((self.live / inbox.DEFERRED).iterdir()))

    def test_service_loss_review_and_delegation_failures_wake_the_parent(self):
        for ident, status in ((TASK, "running"), (DELEGATE, "failed"), (REVIEW, "waiting_reply")):
            parent_wait.publish(self.live, ident, status)
        with patch.object(parent_process, "_alive", return_value=False), patch.object(background_watch, "GRACE", 0):
            self.watch.check()
            messages = inbox.take(self.live, "hook-stop")
            self.assertEqual({m["outcome"] for m in messages}, {"service_lost", "waiting_reply", "failed"})
            with patch("task_notice.RESULT_GRACE", 0):
                self.watch.check()
                self.assertEqual(len(inbox.take(self.live, "hook-stop")), 3)
                self.watch.check()
                self.assertFalse(inbox.pending(self.live))
        for ident in (TASK, DELEGATE, REVIEW):
            parent_wait.publish(self.live, ident, None)
        self.assertEqual(parent_wait.wait(self.live)["next_action"], "idle")

    def test_untrusted_files_and_lost_pid(self):
        secret = self.root / "outside"
        secret.write_text(json.dumps({"name": "link", "started_epoch": 1000, "exit_code": 2}))
        (self.pc / "link.json").symlink_to(secret)
        os.mkfifo(self.pc / "fifo.json")
        self.process("invalid", exit_code="not an integer")
        self.process("api-key", exit_code=0)
        self.process("lost", pid_ticks=-1)
        self.watch.check()
        lost, = inbox.take(self.live, "hook-stop")
        self.assertEqual(lost["outcome"], "lost")
        self.assertIn("lost lost", inbox.receipt(lost))
        self.assertNotIn("終了", inbox.receipt(lost))
        self.assertNotIn("secret-command", str(lost))
