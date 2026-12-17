"""Provider-independent live delivery checks without shell commands or model calls."""

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

RUNTIME = Path(__file__).resolve().parents[1] / "runtime/agentrun"
sys.path.insert(0, str(RUNTIME))

import background_watch
import inbox
import parent_process
import parent_wait


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.run_dir = Path(directory.name)
        self.live = self.run_dir / "live"
        self.live.mkdir()
        self.session = self.run_dir / "session.json"
        self.session.write_text('{"agent":"codex"}')
        self.watch = background_watch.Watch(self.live)
        self.environment = patch.dict(os.environ, AGENTRUN_TERMINAL_RELAY="1")
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def relay(self, reason="ready", age=0):
        inbox.write_json(self.live / inbox.RELAY_STATUS, {"reason": reason, "at": time.time() - age})

    def status(self):
        output = io.StringIO()
        runs = [("project/run", self.run_dir)]
        with patch.object(inbox, "running_sessions", return_value=runs), contextlib.redirect_stdout(output):
            self.assertEqual(inbox.send_command(["--status", "run"]), 0)
        return output.getvalue()

    def test_stale_or_dead_listener_prevents_idle_even_with_recent_success(self):
        self.watch.check()
        self.relay()
        unavailable = (None, "watch_missing")
        self.assertEqual(inbox.delivery_health(self.live), unavailable)
        self.assertIsNone(inbox.idle_delivery(self.live, "codex"))
        with inbox.listener(self.live, inbox.WATCH_LOCK):
            self.assertIsNone(inbox.idle_delivery(self.live, "codex"))
            with inbox.listener(self.live, inbox.RELAY_LOCK):
                self.assertEqual(inbox.event_delivery(self.live), "terminal")
                self.assertIn("端末中継", self.status())
                self.relay("input_pending")
                self.assertIsNone(inbox.event_delivery(self.live))
                self.assertIn("入力欄", self.status())
                self.relay("ready", age=120)
                self.assertEqual(inbox.delivery_health(self.live), (None, "relay_stale"))
                for status in ("ready", "output_active", "turn_pending", "keyboard_active"):
                    self.relay(status)
                    self.assertEqual(inbox.event_delivery(self.live), "terminal")
            self.assertEqual(inbox.delivery_health(self.live), (None, "relay_missing"))
            self.assertIn("自動復帰の確認が必要", self.status())
        self.assertEqual(inbox.delivery_health(self.live), unavailable)

    def test_native_starts_during_stop_and_can_fail_over_to_a_guarded_relay(self):
        self.session.write_text('{"agent":"claude"}')
        self.watch.check()
        with inbox.listener(self.live, inbox.WATCH_LOCK), contextlib.ExitStack() as listeners:
            def arm():
                listeners.enter_context(inbox.listener(self.live, inbox.WAKE_LOCK))
                inbox.write_json(self.live / inbox.WAKE_STATUS, time.time())

            starter = threading.Timer(.04, arm)
            starter.start()
            try:
                self.assertEqual(inbox.event_delivery(self.live), "claude_hook")
            finally:
                starter.join()
            inbox.write_json(self.live / inbox.WAKE_STATUS, time.time() - 150)
            self.assertEqual(inbox.delivery_health(self.live), (None, "wake_stale"))
            self.relay()
            with inbox.listener(self.live, inbox.RELAY_LOCK):
                self.assertEqual(inbox.event_delivery(self.live), "terminal")
                with patch.dict(os.environ, AGENTRUN_TERMINAL_RELAY="0"):
                    self.assertIsNone(inbox.event_delivery(self.live))

    def test_ten_hours_without_updates_do_not_request_a_turn_for_any_parent(self):
        start = time.time()
        parent_wait.publish(self.live, "t-" + "1" * 20, "running")
        with inbox.listener(self.live, inbox.WATCH_LOCK), inbox.listener(self.live, inbox.RELAY_LOCK):
            for minute in range(0, 601, 5):
                with patch("time.time", return_value=start + minute * 60):
                    self.relay("turn_pending")
                    self.watch.reported_at = -30
                    self.watch.check()
                    for agent in ("claude", "codex", "antigravity"):
                        with patch.object(inbox, "_agent", return_value=agent):
                            self.assertEqual(parent_wait.stop_action(self.live), (None, 1))
                    self.assertFalse(inbox.pending(self.live))
                    self.assertFalse((self.live / parent_wait.REQUEST).exists())

    def test_handoff_followup_and_result_are_distinct(self):
        self.watch.check()
        with inbox.listener(self.live, inbox.WATCH_LOCK), inbox.listener(self.live, inbox.RELAY_LOCK):
            self.relay()
            item = inbox.put(self.live, "process", "private", process="P", exit_code=23)
            inbox.track_receipts(self.live, inbox.take(self.live, "terminal"))
            self.assertIn("親の応答未確認", self.status())
            self.assertNotIn("結果取得済み", self.status())
            with patch("time.time", return_value=time.time() + 100):
                self.relay()
                self.watch.reported_at = -30
                self.watch.check()
                self.assertEqual(inbox.delivery_health(self.live), (None, "no_activity"))
                inbox.parent_activity(self.live, "StopFailure")
                self.assertIsNone(inbox.event_delivery(self.live))
                inbox.parent_activity(self.live, "PreInvocation")
                self.assertEqual(inbox.event_delivery(self.live), "terminal")
                self.assertIn("親の次のフック", self.status())
                self.assertNotIn("結果取得済み", self.status())
                self.assertFalse(inbox.check_receipts(self.live, inbox.receipt(item)))
                self.assertIn("親の返答に通知行あり", self.status())
                self.assertNotIn("結果取得済み", self.status())
                inbox.result_read(self.live, item["id"])
                self.assertIn("結果取得済み", self.status())
                self.assertNotIn("対応済み", self.status())
                inbox.result_read(self.live, item["id"], resolved=True)
                self.assertIn("対応済み", self.status())
                self.assertNotIn("private", self.status())
                self.assertNotIn("private", (self.live / inbox.PROGRESS).read_text())

    def test_decision_without_report_fetch_never_claims_a_read_or_a_stalled_relay(self):
        item = inbox.put(self.live, "process", "outcome", process="P", exit_code=0)
        inbox.track_receipts(self.live, inbox.take(self.live, "terminal"))
        inbox.result_read(self.live, item["id"], resolved=True)
        self.assertTrue(inbox.acknowledged(self.live, [item["id"]]))
        with patch("time.time", return_value=time.time() + 120), inbox.listener(self.live, inbox.WATCH_LOCK), \
                inbox.listener(self.live, inbox.RELAY_LOCK):
            self.watch.check()
            self.relay()
            self.assertEqual(inbox.delivery_health(self.live), ("terminal", "ready"))
            output = self.status()
            self.assertIn("対応済み", output)
            self.assertNotIn("結果取得済み", output)
            self.assertNotIn("親の応答未確認", output)

    def test_restart_preserves_one_notice_and_one_reminder_per_job_generation(self):
        directory = self.live / "processes"
        directory.mkdir()
        for number in range(2):
            data = {"name": "sweep", "started_epoch": 200 + number, "ended_epoch": 300 + number,
                    "seen": False, "exit_code": 1, "notification_id": None}
            record = directory / "sweep.json"
            inbox.write_json(record, data)
            self.watch.check()
            watch = background_watch.Watch(self.live)
            watch.check()
            primary, = inbox.take(self.live, "hook-stop")
            inbox.track_receipts(self.live, [primary])
            with patch("task_notice.RESULT_GRACE", 0):
                watch.check()
                reminder, = inbox.take(self.live, "terminal")
                self.assertTrue(reminder["result_reminder"])
                inbox.track_receipts(self.live, [reminder])
                restarted = background_watch.Watch(self.live)
                restarted.check()
                self.assertFalse(inbox.pending(self.live))
                self.assertNotIn("read", inbox.notification_progress(self.live)[primary["id"]])
                if number:
                    inbox.write_json(record, dict(data, seen=True))
                else:
                    parent_process.process(self.run_dir, "sweep", tail=0)
                restarted.check()
                self.assertFalse(inbox.pending(self.live))
                for m in (primary, reminder):
                    self.assertIn("read", inbox.notification_progress(self.live)[m["id"]])

    def test_group_read_before_handoff_is_neither_a_turn_ack_nor_repeated_disk_io(self):
        first = inbox.put(self.live, "review", "first")
        inbox.track_receipts(self.live, inbox.take(self.live, "hook-stop"))
        reminder = inbox.put(self.live, "review", "second", result_reminder=True, notice_of=first["id"])
        other = inbox.put(self.live, "process", "unrelated")
        ids = [reminder["id"], other["id"]]
        inbox.result_read(self.live, reminder["id"])
        progress = inbox.notification_progress(self.live)
        self.assertIn("read", progress[first["id"]])
        self.assertNotIn("handoff", progress[reminder["id"]])
        with patch.object(inbox, "write_json", side_effect=AssertionError("duplicate result write")):
            inbox.result_read(self.live, first["id"])
            inbox.result_read(self.live, reminder["id"])
        inbox.track_receipts(self.live, inbox.take(self.live, "terminal"))
        inbox.result_read(self.live, other["id"])
        self.assertFalse(inbox.acknowledged(self.live, ids))
        inbox.parent_activity(self.live, "PostToolUse")
        self.assertTrue(inbox.acknowledged(self.live, ids))
        self.assertNotIn("visible", inbox.notification_progress(self.live)[other["id"]])

    def test_recovered_notice_is_read_even_if_checked_while_monitor_was_off(self):
        folder = self.live / "processes"
        folder.mkdir()
        record = folder / "job.json"
        for worker in (False, True):
            item = {"name": "job", "started_epoch": 200, "ended_epoch": 300, "exit_code": int(worker),
                    "notification_id": None}
            inbox.write_json(record, item)
            background_watch.Watch(self.live).check()
            message, = inbox.take(self.live, "terminal")
            inbox.track_receipts(self.live, [message])
            if worker:
                inbox.write_json(record, dict(item, seen=True))
                self.assertEqual(parent_wait.wait(self.live, 1)["next_action"], "idle")
                self.assertNotIn("read", inbox.notification_progress(self.live)[message["id"]])
                background_watch.Watch(self.live).check()
            else:
                parent_process.process(self.run_dir, "job", tail=0)
            self.assertIn("read", inbox.notification_progress(self.live)[message["id"]])

    def test_native_grace_is_bounded_per_notice_even_during_a_continuous_burst(self):
        old = inbox.put(self.live, "process", "first")
        with patch("time.time", return_value=time.time() + inbox.WAKE_GRACE + 10):
            new = inbox.put(self.live, "process", "next")
            inbox.write_json(self.live / inbox.WAKE_REQUEST, {"at": time.time(), "ids": [new["id"], old["id"]]})
            self.assertFalse(inbox.waking(self.live, inbox.pending(self.live)))

    def test_untrusted_status_is_bounded_and_never_used_for_result_acceptance(self):
        unsafe = self.run_dir / "elsewhere"
        unsafe.write_text("untouched")
        (self.live / inbox.RELAY_LOCK).symlink_to(unsafe)
        with inbox.listener(self.live, inbox.RELAY_LOCK) as held:
            self.assertFalse(held)
        path = self.live / inbox.PROGRESS
        os.mkfifo(path)
        self.assertEqual(inbox.notification_progress(self.live), {})
        path.unlink()
        path.symlink_to(unsafe)
        inbox.result_read(self.live, "../../not/an/id")
        item = inbox.put(self.live, "delegate", "private", notice_of="../../secret")
        inbox.track_receipts(self.live, inbox.take(self.live, "hook-prompt"))
        self.assertEqual(unsafe.read_text(), "untouched")
        self.assertNotIn("secret", path.read_text())
        self.assertIn(item["id"], inbox.notification_progress(self.live))
        path.write_text(json.dumps({item["id"]: {"handoff": "private", "activity": [], "read": -8,
                                                     "visible": False, "notice_of": "../private"}}))
        self.assertEqual(inbox.notification_progress(self.live), {item["id"]: {}})
        self.assertNotIn("private", self.status())
        self.assertNotIn("親の返答に通知行あり", self.status())
        self.assertNotIn("結果取得済み", self.status())
