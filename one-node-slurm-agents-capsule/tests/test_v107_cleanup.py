"""v1.0.7: a large home no longer holds up the end of a session (or agentrun stop-all).

On the host the interactive launcher renames the home out of the way and deletes it in an rm of its
own session, which goes on in the background after a short wait; a home it could not remove is
marked (live/home_cleanup_failed.txt) so that stop-all and group stop stop waiting for it.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "runtime/agentrun/process-cleanup.sh"
sys.path.insert(0, str(ROOT / "runtime/agentrun"))

import common_util  # noqa: E402


class DetachedHomeCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="v107 cleanup ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run = self.root / "run"
        (self.run / "home/.claude").mkdir(parents=True)
        (self.run / "live").mkdir()
        (self.run / "home/.claude/.credentials.json").write_text("synthetic private auth")
        self.saved = self.root / "saved"
        self.saved.mkdir()
        (self.saved / "conversation.jsonl").write_text("saved conversation")
        (self.run / "home/sessions").symlink_to(self.saved, target_is_directory=True)

    def cleanup(self, env=None, timeout=20):
        env = dict(env or os.environ, AGENTRUN_HOME_CLEANUP_DETACH="1")
        return subprocess.run(["bash", "-c", 'source "$1"; _agentrun_cleanup_home "$2"', "bash", str(HELPER),
                               str(self.run)], env=env, text=True, capture_output=True, timeout=timeout)

    def fake_rm(self, body):
        binary = self.root / "bin"
        binary.mkdir(exist_ok=True)
        mock = binary / "rm"
        mock.write_text(f"#!/bin/bash\n{body}\n")
        mock.chmod(0o755)
        return dict(os.environ, PATH=f"{binary}:{os.environ['PATH']}")

    def test_small_home_is_removed_at_once_without_following_links(self):
        result = self.cleanup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.run / "home").exists())
        self.assertFalse(list(self.run.glob(".home-removing*")))
        self.assertEqual((self.saved / "conversation.jsonl").read_text(), "saved conversation")
        self.assertEqual(self.cleanup().returncode, 0)  # nothing left to do

    def test_slow_rm_goes_on_in_the_background_and_the_run_is_no_longer_live(self):
        real_rm = shutil.which("rm")
        env = self.fake_rm(f'sleep 12; exec {real_rm} "$@"')
        start = time.monotonic()
        result = self.cleanup(env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(time.monotonic() - start, 11)  # inside the launcher's 15-second timeout
        self.assertFalse((self.run / "home").exists())
        self.assertFalse(common_util.live(self.run))
        self.assertIn("goes on in the background", (self.run / "live/home_cleanup.log").read_text())
        deadline = time.monotonic() + 20
        while list(self.run.glob(".home-removing*")) and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertFalse(list(self.run.glob(".home-removing*")))
        self.assertEqual((self.saved / "conversation.jsonl").read_text(), "saved conversation")

    def test_background_rm_survives_the_launchers_timeout(self):
        real_rm = shutil.which("rm")
        env = dict(self.fake_rm(f'sleep 4; exec {real_rm} "$@"'), AGENTRUN_HOME_CLEANUP_DETACH="1")
        result = subprocess.run(["timeout", "--kill-after=1s", "2s", "bash", "-c",
                                 'source "$1"; _agentrun_cleanup_home "$2"', "bash", str(HELPER), str(self.run)],
                                env=env, text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 124)  # the wait was cut short, the rm was not
        self.assertFalse((self.run / "home").exists())
        deadline = time.monotonic() + 20
        while list(self.run.glob(".home-removing*")) and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertFalse(list(self.run.glob(".home-removing*")))

    def test_a_home_that_cannot_be_removed_is_put_back_and_reported(self):
        env = self.fake_rm("echo 'Device or resource busy' >&2; exit 1")
        result = self.cleanup(env)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue((self.run / "home/.claude/.credentials.json").exists())
        self.assertFalse(list(self.run.glob(".home-removing*")))
        log = (self.run / "live/home_cleanup.log").read_text()
        self.assertIn("attempt 5 failed", log)
        self.assertNotIn("synthetic private auth", log)

    def test_what_an_earlier_background_rm_left_is_removed_too(self):
        (self.run / ".home-removing/.cache").mkdir(parents=True)
        result = self.cleanup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.run / "home").exists())
        self.assertFalse(list(self.run.glob(".home-removing*")))


class FailedHomeMarkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="v107 mark ")
        self.addCleanup(self.temp.cleanup)
        self.run = Path(self.temp.name) / "run"
        (self.run / "home").mkdir(parents=True)
        (self.run / "live").mkdir()

    def test_a_marked_home_no_longer_counts_as_live_but_is_reported(self):
        self.assertTrue(common_util.live(self.run))
        self.assertFalse(common_util.home_left(self.run))
        (self.run / "live/home_cleanup_failed.txt").write_text("exit=1\n")
        self.assertFalse(common_util.live(self.run))
        self.assertTrue(common_util.home_left(self.run))

    def test_the_launcher_writes_the_mark_only_through_safe_files(self):
        script = (ROOT / "runtime/agentrun/agentrun").read_text()
        self.assertIn("AGENTRUN_HOME_CLEANUP_DETACH=1 timeout", script)
        self.assertIn("safe_files.py\" write \"$run_dir\" live/home_cleanup_failed.txt", script)
        import safe_files
        self.assertIn("live/home_cleanup_failed.txt", safe_files.CLEANUP_FILES)


if __name__ == "__main__":
    unittest.main()
