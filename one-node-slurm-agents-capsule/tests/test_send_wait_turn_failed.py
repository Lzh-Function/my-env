"""agentrun send --wait when the session's turn ends on an error (Claude's StopFailure: overseer.TurnFailed)."""

import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime/agentrun"))

import inbox  # noqa: E402
import sessions  # noqa: E402


class SendWaitTurnFailedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = dict(os.environ, HOME=str(self.root / "home"), AGENTRUN_TIMEZONE="Asia/Tokyo")
        registry = self.root / "home/.agentrun/active-runs"
        registry.mkdir(parents=True)
        self.run = self.root / "alpha/.agent-runs/r1"
        self.run.mkdir(parents=True)
        sessions.init(self.run, "claude", str(self.root / "alpha"), "assist")
        (self.run / "home").mkdir(exist_ok=True)
        (self.run / "live").mkdir(exist_ok=True)
        (registry / "alpha-r1").symlink_to(self.run)

    def send(self, *args):
        return subprocess.run([str(ROOT / "runtime/agentrun/agentrun"), "send", *args], env=self.env,
                              capture_output=True, text=True, timeout=60)

    def test_a_turn_that_failed_is_reported_and_counted_as_a_failure(self):
        live = self.run / "live"

        def agent():
            # The relay delivers the message, then the turn ends on a usage limit: the StopFailure
            # hook marks the failure before the stop.
            for _ in range(400):
                if inbox.take(live, "terminal"):
                    break
                threading.Event().wait(0.05)
            threading.Event().wait(0.05)
            inbox.mark_failed(live, "rate_limit")
            inbox.mark_stopped(live)

        worker = threading.Thread(target=agent)
        worker.start()
        result = self.send("alpha/r1", "--wait", "30", "テストの結果は？")
        worker.join()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("送りました: alpha/r1", result.stdout)
        self.assertIn("== alpha/r1 ==\n（エラーで終わったので、返答はありません: rate_limit）", result.stdout)


class WaitRepliesTests(unittest.TestCase):
    def test_each_end_state_is_printed_and_failures_are_counted(self):
        import contextlib
        import io
        from unittest import mock

        import overseer

        outcomes = {"a": "返答です", "b": overseer.TurnFailed("authentication_failed"), "c": TimeoutError("c"),
                    "d": ValueError("message d is gone")}

        def wait_reply(run, ident, timeout):
            outcome = outcomes[ident]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        output = io.StringIO()
        with mock.patch.object(overseer, "wait_reply", wait_reply), contextlib.redirect_stdout(output):
            failed = inbox.wait_replies([(name, Path(name), name) for name in "abcd"], 5)
        self.assertEqual(failed, 3)
        text = output.getvalue()
        self.assertIn("== a ==\n返答です", text)
        self.assertIn("== b ==\n（エラーで終わったので、返答はありません: authentication_failed）", text)
        self.assertIn("== c ==\n（時間内に返答がありませんでした", text)
        self.assertIn("== d ==\n（返答を読めません: message d is gone）", text)


if __name__ == "__main__":
    unittest.main()
