"""Helpers kept in one place: chat's file writers and group folders, launch's reading of a run's Slurm
ids, and chat's copy of agentrun's printable/invisible (a copy on purpose: chat.py is standard library
only and runs where agentrun is not on sys.path, so this test keeps the two the same)."""

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AGENTRUN = ROOT.parent / "one-node-slurm-agents-capsule"
sys.path.insert(0, str(ROOT))
os.environ.setdefault("AGENTRUN_ROOT", str(AGENTRUN))

from agent_groupchat import chat, launch  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.dir = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()


class WriterTests(Base):
    def test_create_new_replaces_a_link_without_following_it(self):
        target = self.dir / "target"
        target.write_text("kept")
        link = self.dir / "file"
        link.symlink_to(target)
        chat.create_new(link, "new", 0o600)
        self.assertFalse(link.is_symlink())
        self.assertEqual(link.read_text(), "new")
        self.assertEqual(target.read_text(), "kept")
        self.assertEqual(stat.S_IMODE(link.stat().st_mode), 0o600)
        self.assertIs(launch.create_new, chat.create_new)

    def test_write_text_moves_a_new_file_over_and_leaves_no_temporary(self):
        target = self.dir / "target"
        target.write_text("kept")
        path = self.dir / "file"
        path.symlink_to(target)
        (self.dir / f".tmp-{os.getpid()}-file").symlink_to(target)  # a link left at the temporary name
        chat.write_text(path, "new")
        self.assertFalse(path.is_symlink())
        self.assertEqual(path.read_text(), "new")
        self.assertEqual(target.read_text(), "kept")
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["file", "target"])
        chat.write_text(path, "script", 0o700)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)


class FolderTests(Base):
    def test_a_taken_name_gets_a_number(self):
        parent = self.dir / "a/groups"
        first = chat.new_group_folder(parent, "name")
        second = chat.new_group_folder(parent, "name")
        third = chat.new_group_folder(parent, "name")
        self.assertEqual([first.name, second.name, third.name], ["name", "name-2", "name-3"])
        for folder in (parent, first, first / "said", first / "members", first / "windows"):
            self.assertTrue(folder.is_dir())
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode) & 0o077, 0, folder)
        self.assertEqual(sorted(p.name for p in first.iterdir()), ["members", "said", "windows"])

    def test_a_group_is_created_in_a_new_folder(self):
        group = chat.Group.create(self.dir, ["claude", "codex"], "codex", 3)
        again = chat.Group.create(self.dir, ["claude", "codex"], "codex", 3)
        self.assertEqual(again.name, group.name + "-2")
        self.assertEqual(sorted(p.name for p in group.folder.iterdir()),
                         ["chat.jsonl", "group.json", "members", "said", "state.json", "windows"])


class SlurmIdTests(Base):
    def run_dir(self, job=None, step=None):
        run = self.dir / "run"
        (run / "live").mkdir(parents=True, exist_ok=True)
        for name, value in (("job", job), ("step", step)):
            if value is not None:
                (run / f"live/slurm_{name}_id.txt").write_text(value)
        return run

    def test_a_step_needs_both_files(self):
        self.assertEqual(launch.step_of(self.run_dir(job="55\n")), "")
        self.assertFalse(launch.step_gone(self.run_dir(job="55\n")))
        self.assertEqual(launch.step_of(self.run_dir(step="1\n")), "55.1")

    def test_a_step_needs_numbers(self):
        self.assertEqual(launch.step_of(self.run_dir(job="55", step="x")), "")
        self.assertEqual(launch.step_of(self.run_dir(job="55", step="1"), "56"), "")
        self.assertEqual(launch.step_of(self.run_dir(job="55", step="1"), "55"), "55.1")

    def test_the_job_alone_tells_another_job(self):
        run = self.run_dir()
        self.assertFalse(launch.other_job(run, "55"))
        self.run_dir(job=" \n")
        self.assertFalse(launch.other_job(run, "55"))
        self.run_dir(job="56\n")
        self.assertTrue(launch.other_job(run, "55"))
        self.assertFalse(launch.other_job(run, "56"))


class PrintableParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = str(AGENTRUN / "runtime/agentrun")
        if path not in sys.path:
            sys.path.insert(0, path)
        import inbox

        cls.inbox = inbox

    def test_the_same_characters_are_invisible(self):
        different = [code for code in range(0x110000) if not 0xD800 <= code <= 0xDFFF
                     and chat.invisible(chr(code)) != self.inbox.invisible(chr(code))]
        self.assertEqual(different, [])

    def test_the_same_text_is_printable(self):
        samples = ["a\r\nb\rc\td", "\x1b[2Jesc", "del\x7f", "c1\x85\x9b", "bidi‮⁦‏",
                   "join⁠﻿", "tag\U000e0041\U000e007f", "emoji 👨‍💻 zws​", "日本語\n",
                   "".join(chr(code) for code in range(0x100))]
        for text in samples:
            self.assertEqual(chat.printable(text), self.inbox.printable(text), repr(text))


if __name__ == "__main__":
    unittest.main()
