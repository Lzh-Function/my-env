import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime/agentrun"))
from shared_workspace import MAX_BYTES, evidence


class Evidence(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name)
        subprocess.run(["git", "init", "-q", folder.name], check=True)
        (self.repo / "unrelated").write_text("keep")
        (self.repo / "target").write_text("original")

    def test_targeted(self):
        paths = ["target", "missing", "a/b"]
        before, data = evidence(self.repo, paths)
        self.assertEqual(data, {"target": b"original"})
        self.assertEqual(before["status"], "?? target\0")
        (self.repo / "missing").write_text("new")
        self.assertNotEqual(before, evidence(self.repo, paths)[0])
        self.assertEqual(evidence(self.repo, [])[0]["hashes"], {})

    def test_refuse(self):
        (self.repo / "link").symlink_to(self.repo)
        (self.repo / ".gitignore").write_text("ignored\n")
        (self.repo / "big").write_bytes(b"x" * MAX_BYTES)
        for paths in [["link/target"], ["/etc/hosts"], ["../other"], [".env"], [".venv/py"],
                      ["ignored"], ["target", "big"], [".git"], ["."], ["target", "target"]]:
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                evidence(self.repo, paths)

    def test_scoped_publication_preserves_permissions_and_rejects_stale_or_ambiguous_edits(self):
        import threading
        import scoped_edits
        from agent_cli import ProviderError
        target = self.repo / "target"
        target.chmod(0o751)
        paths = ["target", "next"]
        before, files = evidence(self.repo, paths)
        modes = scoped_edits.file_modes(self.repo, paths)
        for old in ("missing", "", "i"):
            with self.assertRaises(ValueError):
                scoped_edits.prepare(paths, files, [dict(path="target", old=old, new="after")])
        changes = scoped_edits.prepare(paths, files, [dict(path="target", old="original", new="after"),
                                                      dict(path="next", old="", new="another")])
        stop = threading.Event()
        args = (self.repo, before, modes, changes, stop, lambda **kw: None)
        target.write_text("external")
        with self.assertRaises(ProviderError):
            scoped_edits.publish(*args)
        self.assertFalse((self.repo / "next").exists())
        self.assertEqual(target.read_text(), "external")
        target.write_text("original")
        stop.set()
        with self.assertRaises(InterruptedError):
            scoped_edits.publish(*args)
        stop.clear()
        scoped_edits.publish(*args)
        self.assertEqual(target.stat().st_mode & 0o777, 0o751)
        self.assertEqual(target.read_text(), "after")
        self.assertEqual((self.repo / "next").read_text(), "another")
        (self.repo / "link").hardlink_to(target)
        with self.assertRaises(ValueError):
            scoped_edits.file_modes(self.repo, ["link"])


class Lease(unittest.TestCase):
    def test_first_matching_foreground_shell_pair_arms_the_parent(self):
        from shared_lease import PROBE, hooks_ready, parent_hook
        for command in ("pwd", "agent-delegate policy", PROBE + "; agent-delegate policy", PROBE + " && pwd"):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as folder:
                run = Path(folder)
                payload = dict(tool_name="Bash", tool_input={"command": command}, tool_use_id="1")
                parent_hook(payload, True, run)
                self.assertFalse(hooks_ready(run))
                parent_hook(dict(payload, tool_use_id="2"), False, run)
                self.assertFalse(hooks_ready(run))
                notice = parent_hook(payload, False, run)
                self.assertIn("hooks_ready=true", notice)
                self.assertTrue(hooks_ready(run))

    def test_hooks_exclude_children_and_keep_control_available(self):
        import threading
        from shared_lease import PROBE, child_lease, parent_hook
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        run = Path(folder.name)
        probe = dict(tool_name="Bash", tool_input={"command": PROBE})
        edit = dict(tool_name="Edit", tool_input={"file_path": "a"})
        stop = threading.Event()
        with self.assertRaises(ValueError), child_lease(run, True, stop):
            self.fail()
        parent_hook(probe, True, run)
        parent_hook(probe, False, run)
        with child_lease(run, False, stop), child_lease(run, False, stop):
            read = dict(tool_name="Read", tool_input={"file_path": "a"})
            parent_hook(read, True, run)
            parent_hook(dict(tool_name="Bash", tool_input={"command": "agent-delegate read a"}), True, run)
            # A scoped writer shares locks with other scoped writers. It still excludes the parent.
            marker = run / "orchestration/owner-d-writer"
            marker.touch()
            with self.assertRaises(ValueError):
                parent_hook(read, True, run)
            marker.unlink()
            with self.assertRaises(ValueError):
                parent_hook(edit, True, run)
            parent_hook(dict(tool_name="Bash", tool_input={"command": "agent-delegate task-status"}), True, run)
            confirm = 'agent-delegate task-control t-1 confirm --message "テスト 3 件成功"'
            parent_hook(dict(tool_name="Bash", tool_input={"command": confirm}), True, run)
            for command in ("agent-delegate policy; touch a", "agent-delegate read a > b", "cat a",
                            confirm + " > a", confirm + ' "$(touch a)"',
                            confirm + ' "`touch a`"'):
                with self.assertRaises(ValueError):
                    parent_hook(dict(tool_name="Bash", tool_input={"command": command}), True, run)
        parent_hook(edit, True, run)
        parent_hook(probe, False, run)
        with self.assertRaises(ValueError):
            parent_hook(probe, True, run)
        parent_hook(edit, False, run)
        with child_lease(run, True, stop):
            with self.assertRaises(ValueError):
                parent_hook(read, True, run)
            with self.assertRaises(ValueError), child_lease(run, False, stop):
                self.fail()
