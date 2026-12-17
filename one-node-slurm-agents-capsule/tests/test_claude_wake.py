"""The interactive parent's Claude Code hook and the inbox stay independent of the PTY."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime/agentrun"
HOOKS = ROOT / "common/hooks"
sys.path.insert(0, str(RUNTIME))

import inbox


class ClaudeWakeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.run_dir = Path(temporary.name)
        self.live = self.run_dir / "live"
        self.live.mkdir()
        self.version = self.run_dir / "artifacts/agent-cli.json"
        self.version.parent.mkdir()
        self.version.write_text('{"agent":"claude","version":"2.1.346 (Claude Code)"}')
        self.prompt = self.run_dir / "prompt.txt"
        self.prompt.write_text(inbox.INTERACTIVE_PROMPT)
        self.env = dict(os.environ, AGENTRUN_DIR=str(self.run_dir), PYTHONPATH=str(RUNTIME),
                        AGENTRUN_TERMINAL_RELAY="1", AGENTRUN_ROLE="orchestrator",
                        CLAUDE_PROJECT_DIR="/workspace", PYTHONDONTWRITEBYTECODE="1")

    def hook(self, event, script="session_log.py", **payload):
        answer = subprocess.run([sys.executable, str(HOOKS / script)], env=self.env, text=True,
                                input=json.dumps(dict(payload, hook_event_name=event)), capture_output=True,
                                timeout=10, check=True)
        return json.loads(answer.stdout) if answer.stdout else {}

    def listener(self, event="SessionStart"):
        watcher = subprocess.Popen([sys.executable, str(HOOKS / "claude_wake.py")], env=self.env, text=True,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def stop():
            if watcher.poll() is None:
                watcher.kill()
            watcher.wait(timeout=5)
            for stream in (watcher.stdin, watcher.stdout, watcher.stderr):
                stream.close()
        self.addCleanup(stop)
        watcher.stdin.write(json.dumps({"hook_event_name": event}))
        watcher.stdin.close()
        deadline = time.monotonic() + 5
        while not inbox.wake_armed(self.live):
            self.assertIsNone(watcher.poll())
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.025)
        return watcher

    def test_armed_once_wakes_without_claiming_and_reports_a_burst_publicly(self):
        watcher = self.listener()
        self.assertFalse(self.hook("Stop", "claude_wake.py"))  # no second waiter
        inbox.put(self.live, "user", "unrelated user text")
        ident = "t-" + "a" * 20
        inbox.put(self.live, "delegate", "private completion", delegation=ident, phase="review", outcome="verified")
        inbox.put(self.live, "process", "private log", process="cell64", exit_code=1)
        self.assertEqual(watcher.wait(timeout=10), 2)
        self.assertEqual(watcher.stdout.read(), "")
        notice = watcher.stderr.read()
        self.assertIn("agentrun", notice)
        self.assertNotIn("private", notice)
        self.assertNotIn("user text", notice)
        self.assertFalse(inbox.wake_armed(self.live))
        self.assertEqual(len(inbox.pending(self.live)), 3)
        self.assertFalse(inbox.delivered(self.live))
        first = self.hook("UserPromptSubmit")
        self.assertIn("private completion", first["hookSpecificOutput"]["additionalContext"])
        visible = first["systemMessage"]
        self.assertIn("委任監査通知", visible)
        self.assertIn(ident + " verified", visible)
        self.assertIn("cell64 exit 1", visible)
        self.assertNotIn("private", visible)
        self.assertNotIn("user text", str(first))
        self.assertEqual(len(inbox.pending(self.live)), 1)
        for message in inbox.delivered(self.live):
            self.assertEqual(message["via"], "hook-prompt")
            self.assertLessEqual(message["wake_requested_at"], message["delivered_at"])
            self.assertIn("自動復帰要求", inbox.describe(message))
        self.assertFalse(self.hook("UserPromptSubmit"))
        stop = self.hook("Stop", stop_hook_active=True, last_assistant_message=visible)
        self.assertIn("unrelated user text", stop["reason"])
        self.assertNotIn(ident, stop["reason"])
        confirmed = inbox.receipt_ids(self.live)["seen"]
        self.assertEqual(len(confirmed), 2)
        self.assertIn("親の返答に通知行あり", inbox.describe(inbox.state(self.live, confirmed[0]), confirmed))
        self.assertNotIn("cell64", (self.live / inbox.RECEIPTS).read_text())
        self.assertFalse(self.hook("Stop", stop_hook_active=True))
        again = self.listener("Stop")
        inbox.put(self.live, "process", "next", process="second", signal=15)
        self.assertEqual(again.wait(timeout=10), 2)
        self.assertIn("second signal 15", self.hook("UserPromptSubmit")["systemMessage"])

    def test_a_missed_wake_does_not_swallow_the_next_job(self):
        first = self.listener()
        old = inbox.put(self.live, "process", "first", process="old", exit_code=0)
        self.assertEqual(first.wait(timeout=10), 2)
        second = self.listener("Stop")  # last wake never reached the parent
        time.sleep(.5)
        self.assertIsNone(second.poll())
        new = inbox.put(self.live, "process", "other", process="cell64", exit_code=1)
        self.assertEqual(second.wait(timeout=10), 2)
        mark = inbox.read_mark(self.live, inbox.WAKE_REQUEST)
        self.assertCountEqual(mark["ids"], [old["id"], new["id"]])
        result = self.hook("UserPromptSubmit")["systemMessage"]
        self.assertIn("old exit 0", result)
        self.assertIn("cell64 exit 1", result)
        self.assertFalse(inbox.pending(self.live))

    def test_one_native_retry_for_an_unclaimed_wake_without_a_terminal(self):
        item = inbox.put(self.live, "process", "never submitted", process="old", exit_code=0)
        mark = {"at": time.time() - 35, "ids": [item["id"]]}
        inbox.write_json(self.live / inbox.WAKE_REQUEST, mark)
        second = self.listener("Stop")
        self.assertEqual(second.wait(timeout=10), 2)
        retry = inbox.read_mark(self.live, inbox.WAKE_REQUEST)
        self.assertTrue(retry["retry"])
        inbox.write_json(self.live / inbox.WAKE_REQUEST, dict(retry, at=time.time() - 35))
        third = self.listener("Stop")
        time.sleep(.6)
        self.assertIsNone(third.poll())
        fresh = inbox.put(self.live, "process", "new", process="other", exit_code=8)
        self.assertEqual(third.wait(timeout=10), 2)
        self.assertIn(fresh["id"], inbox.read_mark(self.live, inbox.WAKE_REQUEST)["ids"])
        self.assertFalse(inbox.delivered(self.live))

    def test_relay_takes_priority_over_native_retry_and_old_work_cannot_be_hidden(self):
        item = inbox.put(self.live, "process", "never submitted", process="old", exit_code=0)
        mark = {"at": time.time() - 35, "ids": [item["id"]]}
        inbox.write_json(self.live / inbox.WAKE_REQUEST, mark)
        inbox.write_json(self.live / inbox.RELAY_STATUS, {"at": time.time(), "reason": "ready"})
        with inbox.listener(self.live, inbox.RELAY_LOCK):
            listener = self.listener("Stop")
            time.sleep(.6)
            self.assertIsNone(listener.poll())
            self.assertFalse(inbox.waking(self.live, inbox.pending(self.live)))
            self.assertEqual(len(inbox.take(self.live, "terminal")), 1)
            fresh = inbox.put(self.live, "process", "new", process="other", signal=7)
            self.assertEqual(listener.wait(timeout=10), 2)
            self.assertEqual(inbox.read_mark(self.live, inbox.WAKE_REQUEST)["ids"], [fresh["id"]])

    def test_ordinary_prompt_and_post_tool_can_deliver_before_idle(self):
        for event, script, via in (("UserPromptSubmit", "session_log.py", "hook-prompt"),
                                   ("PostToolUse", "update_run_status.py", "hook-midturn"),
                                   ("PostToolUse", "session_log.py", "hook-midturn")):
            with self.subTest(event=event, script=script):
                message = inbox.put(self.live, "process", "sensitive", process="train", exit_code=3)
                self.assertFalse(self.hook(event, script, agent_id="child"))
                result = self.hook(event, script, prompt="まだ？")
                self.assertIn("train exit 3", result["systemMessage"])
                self.assertNotIn("sensitive", result["systemMessage"])
                self.assertIn("user-visible", result["hookSpecificOutput"]["additionalContext"])
                self.assertEqual(inbox.state(self.live, message["id"])["via"], via)
                held = self.hook("Stop", stop_hook_active=True, last_assistant_message=".")
                self.assertIn("train exit 3", held["reason"])
                self.assertFalse(self.hook("Stop", stop_hook_active=True, last_assistant_message="."))

    def test_delivered_updates_and_user_only_messages_do_not_wake_the_model(self):
        watcher = self.listener()
        inbox.put(self.live, "user", "user note")
        inbox.put(self.live, "process", "fast")
        self.assertEqual(len(inbox.take(self.live, "hook-midturn", background_only=True)), 1)
        time.sleep(.6)
        self.assertIsNone(watcher.poll())
        self.assertIsNone(inbox.read_mark(self.live, inbox.WAKE_REQUEST))
        self.assertEqual(len(inbox.pending(self.live)), 1)

    def test_acknowledge_only_matching_replies_including_after_a_reminder(self):
        published = inbox.put(self.live, "process", "private", process="ready", exit_code=0)
        missed = inbox.put(self.live, "process", "private", process="delayed", exit_code=1)
        self.hook("UserPromptSubmit")
        first = self.hook("Stop", stop_hook_active=True, last_assistant_message=inbox.receipt(published))
        self.assertNotIn("ready exit 0", first["reason"])
        self.assertIn("delayed exit 1", first["reason"])
        confirmed = inbox.receipt_ids(self.live)["seen"]
        self.assertEqual(confirmed, [published["id"]])
        self.assertNotIn("返答に通知行", inbox.describe(inbox.state(self.live, missed["id"]), confirmed))
        reply = "sensitive " + inbox.receipt(missed)
        self.assertFalse(self.hook("Stop", stop_hook_active=True, last_assistant_message=reply))
        self.assertEqual(inbox.receipt_ids(self.live)["seen"], [published["id"], missed["id"]])
        self.assertNotIn("sensitive", (self.live / inbox.RECEIPTS).read_text())

    def test_stop_delivery_does_not_request_a_period_instead_of_the_receipt(self):
        ident = "review-" + "b" * 32
        inbox.put(self.live, "review", "private", review_id=ident, outcome="waiting_reply")
        self.assertFalse(self.hook("Stop", agent_id="another-agent"))
        held = self.hook("Stop")
        self.assertIn(ident + " waiting_reply", held["systemMessage"])
        self.assertIn("agent-delegate session-log", held["reason"])
        self.assertNotIn("one period", held["reason"])
        self.assertFalse(self.hook("Stop", stop_hook_active=True, last_assistant_message=held["systemMessage"]))

    def test_public_line_does_not_echo_untrusted_fields(self):
        inbox.put(self.live, "process", "secret", process="fake\ninjected", exit_code="injected")
        inbox.put(self.live, "delegate", "secret", delegation=["injected"], outcome="injected", phase="injected")
        inbox.put(self.live, "review", "secret", review_id="injected", outcome={"injected": True})
        message = self.hook("UserPromptSubmit")["systemMessage"]
        self.assertNotIn("injected", message)
        self.assertNotIn("secret", message)
        self.assertEqual(len(message.splitlines()), 3)

    def test_only_supported_interactive_parents_listen(self):
        for role in ("delegate", "reviewer", ""):
            self.env["AGENTRUN_ROLE"] = role
            self.assertFalse(self.hook("Stop", "claude_wake.py"))
        self.env["AGENTRUN_ROLE"] = "worker"
        self.assertFalse(self.hook("Stop", "claude_wake.py", agent_id="sub"))
        self.assertFalse(self.hook("StopFailure", "claude_wake.py"))
        self.env["AGENTRUN_TERMINAL_RELAY"] = "0"
        self.assertFalse(self.hook("Stop", "claude_wake.py"))
        self.env["AGENTRUN_TERMINAL_RELAY"] = "1"
        (self.run_dir / "overseer.json").touch()
        self.assertFalse(self.hook("Stop", "claude_wake.py"))
        (self.run_dir / "overseer.json").unlink()
        self.prompt.unlink()
        self.assertFalse(self.hook("Stop", "claude_wake.py"))
        (self.run_dir / "session.json").write_text('{"run_id":"run_resume-test"}')
        watcher = self.listener()
        watcher.kill()
        watcher.wait(timeout=10)
        self.assertFalse(inbox.wake_armed(self.live))
        self.version.write_text('{"agent":"claude","version":"2.1.1"}')
        self.assertFalse(self.hook("SessionStart", "claude_wake.py"))
        self.version.unlink()
        self.assertFalse(self.hook("Stop", "claude_wake.py"))

    def test_unsafe_lock_does_not_affect_fallback(self):
        (self.live / inbox.WAKE_LOCK).symlink_to(self.prompt)
        self.assertFalse(self.hook("Stop", "claude_wake.py"))
        self.assertFalse(inbox.wake_armed(self.live))
        self.assertEqual(self.prompt.read_text(), inbox.INTERACTIVE_PROMPT)
        inbox.put(self.live, "process", "done")
        self.assertIn("done", self.hook("Stop", stop_hook_active=True)["reason"])

    def test_real_settings_enable_idle_hooks_only_as_async_rewake(self):
        hooks = json.loads((ROOT / "agents/claude/settings.json").read_text())["hooks"]
        wake = [(event, cmd) for event, groups in hooks.items() for group in groups
                for cmd in group["hooks"] if cmd["command"].endswith("/claude_wake.py")]
        self.assertEqual({e for e, _ in wake}, {"SessionStart", "UserPromptSubmit", "Stop"})
        self.assertTrue(all(cmd.get("asyncRewake") and cmd["timeout"] == 604800 for _, cmd in wake))
