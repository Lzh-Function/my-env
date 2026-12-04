"""v1.0.6: the chat window linked into agentrun's tmux session (`--link`, agentrun quick-start).

tmux kill-session leaves a window that is linked into another session running there, so stopping
a group (by hand, stop-all's lifecycle stop, or after its own session was closed) must close the
linked chat window too. Runs a private tmux server (TMUX_TMPDIR) with the group's real windows."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
AGENTRUN = ROOT.parent / "one-node-slurm-agents-capsule"
sys.path.insert(0, str(ROOT))
os.environ.setdefault("AGENTRUN_ROOT", str(AGENTRUN))

from agent_groupchat import chat, cli, launch  # noqa: E402
from agent_groupchat.chat import Group  # noqa: E402


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class LinkTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.shared = self.root / "shared"
        self.shared.mkdir()
        (self.root / "home").mkdir()
        (self.root / "home/.hushlogin").touch()
        (self.root / "tmux").mkdir()
        fake = self.root / "bin"
        fake.mkdir()
        for tool in ("srun", "squeue", "scancel"):  # no Slurm: the moderator's window just ends
            (fake / tool).write_text("#!/bin/sh\nexit 1\n")
            (fake / tool).chmod(0o755)
        environment = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE", "AGENTRUN_TMUX")}
        environment.update({
            "AGENTRUN_SHARED_DIR": str(self.shared), "AGENTRUN_LAUNCHER": "/bin/true",
            "AGENTRUN_ROOT": str(AGENTRUN), "HOME": str(self.root / "home"), "SHELL": "/bin/sh",
            "TMUX_TMPDIR": str(self.root / "tmux"), "PATH": f"{fake}:{os.environ['PATH']}"})
        patcher = mock.patch.dict(os.environ, environment, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(subprocess.run, ["tmux", "kill-server"], capture_output=True)
        self.group = Group(chat.new_group_folder(launch.groups_parent(), "20261204-000001"))
        chat.write_json(self.group.folder / "group.json", {"version": 1, "members": ["claude", "codex"],
                                                           "created_at": 1764800000.0})
        self.group.save_state({"lead": "claude", "rounds": 5, "seen": {}, "absent": [], "active": False})
        self.group.record.touch()
        with contextlib.redirect_stdout(io.StringIO()):
            self.name = launch.open_windows(self.group, "55", resume=False)

    def windows(self, session):
        result = subprocess.run(["tmux", "list-windows", "-t", f"={session}", "-F",
                                 "#{window_id}\t#{window_name}\t#{@agentrun_kind}"], capture_output=True, text=True)
        return [tuple(line.split("\t")) for line in result.stdout.splitlines()]

    def test_the_chat_window_is_linked_once_and_shows_as_group_chat(self):
        window = launch.link_chat(self.group)
        again = launch.link_chat(self.group)
        self.assertEqual(again, window)
        linked = self.windows("agentrun")
        self.assertEqual([(name, kind) for _, name, kind in linked], [("shell", ""), ("group·chat", "group")])
        self.assertEqual(linked[1][0], window)
        # The same window (not a copy) in the group's own session, first as before.
        self.assertEqual(self.windows(self.name)[0], (window, "group·chat", "group"))
        self.assertEqual([name for _, name, _ in self.windows(self.name)], ["group·chat", "claude", "codex"])
        self.assertTrue(self.group.settings()["link"])
        self.assertEqual(launch.chat_windows(self.group), [window])

    def test_stop_closes_the_linked_window_too(self):
        launch.link_chat(self.group)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(launch.stop(self.group, yes=True, wait=0), 0)
        self.assertIn(f"tmux のセッション {self.name} を閉じました", out.getvalue())
        self.assertEqual([name for _, name, _ in self.windows("agentrun")], ["shell"])
        self.assertEqual(self.windows(self.name), [])
        self.assertEqual(self.group.settings()["tmux"], "")

    def test_stop_after_the_groups_own_session_was_closed_by_hand_still_closes_the_linked_window(self):
        launch.link_chat(self.group)
        subprocess.run(["tmux", "kill-session", "-t", f"={self.name}"], check=True)
        self.assertEqual([name for _, name, _ in self.windows("agentrun")], ["shell", "group·chat"])  # it survives
        # As agentrun stop-all asks it (lifecycle stop), which goes through the same stop.
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["agentgroup", "lifecycle", "stop", str(self.group.folder)]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ended:
            cli.entry()
        self.assertEqual(ended.exception.code, 0, out.getvalue() + err.getvalue())
        self.assertIn("チャットの窓（tmux のセッション agentrun につないだもの）を閉じました", out.getvalue())
        self.assertEqual([name for _, name, _ in self.windows("agentrun")], ["shell"])

    def test_a_running_group_is_only_linked_on_resume_and_a_linked_group_links_again(self):
        self.group.beat()  # its moderator runs
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(launch.resume(self.group, "55", "", True, False), 1)  # as before without --link
            self.assertEqual(launch.resume(self.group, "55", "", True, False, link=True), 0)
        self.assertIn("このグループはまだ動いています", out.getvalue())
        self.assertEqual([name for _, name, _ in self.windows("agentrun")], ["shell", "group·chat"])
        # Linked once (group.json "link"), a plain resume of the running group still answers as
        # before (exit 1) and links nothing.
        [window] = launch.chat_windows(self.group)
        subprocess.run(["tmux", "unlink-window", "-t", f"=agentrun:{window}"], check=True)
        self.assertTrue(self.group.settings()["link"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(launch.resume(self.group, "55", "", True, False), 1)
        self.assertEqual([name for _, name, _ in self.windows("agentrun")], ["shell"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(launch.resume(self.group, "55", "", True, False, link=True), 0)
        self.assertEqual([name for _, name, _ in self.windows("agentrun")], ["shell", "group·chat"])
        # Stopped, then resumed (as resume-all does, without --link): the new chat window is linked
        # again, and the old one is not left behind.
        (self.group.folder / chat.HEARTBEAT).unlink()
        with contextlib.redirect_stdout(io.StringIO()):
            launch.stop(self.group, yes=True, wait=0)
            self.assertEqual(launch.resume(self.group, "55", "", True, False), 0)
        names = [name for _, name, _ in self.windows("agentrun")]
        self.assertEqual(names, ["shell", "group·chat"])
        self.assertEqual(len(launch.chat_windows(self.group)), 1)

    def test_resume_or_start_starts_a_group_when_there_is_none(self):
        shutil.rmtree(launch.groups_parent())
        subprocess.run(["tmux", "kill-server"], capture_output=True)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["resume", "--or-start", "--overlap", "55", "--yes", "--no-attach", "--link"]), 0)
        self.assertIn("グループチャットはまだないので、新しく始めます", out.getvalue())
        groups = chat.groups_in(launch.groups_parent())
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].members, ["claude", "codex", "antigravity"])
        self.assertEqual([name for _, name, _ in self.windows("agentrun")], ["shell", "group·chat"])
        with self.assertRaisesRegex(ValueError, "まだありません"):
            shutil.rmtree(launch.groups_parent())
            cli.main(["resume", "--overlap", "55", "--yes", "--no-attach"])  # without --or-start, as before


if __name__ == "__main__":
    unittest.main()
