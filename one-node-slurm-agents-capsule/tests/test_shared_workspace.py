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
