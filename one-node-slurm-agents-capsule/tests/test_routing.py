import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime/agentrun"))
from routing import Policy, HOST_FILE
import run_settings


class Routing(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "routing.json"
        self.data = json.loads(HOST_FILE.read_text())
        for profile in self.data["profiles"].values():
            profile["model"] = "fake-model"
        self.data["enabled"] = True

    def read(self):
        self.path.write_text(json.dumps(self.data))
        return Policy(self.path)

    def test_hot_reload(self):
        p = self.read()
        self.assertEqual(p.resolve("implementation", "small")["executor"], "parent")
        self.assertEqual(p.resolve("documentation", language="ja")["agent"], "antigravity")
        self.assertEqual(p.resolve("implementation", "standard")["agent"], "codex")
        self.data["profiles"]["primary"]["agent"] = "claude"
        new = self.read()
        self.assertNotEqual(new.digest, p.digest)
        self.assertEqual(new.resolve("code_review")["agent"], "claude")
        self.assertEqual(p.resolve("code_review")["agent"], "codex")
        with self.assertRaisesRegex(ValueError, "size"):
            new.resolve("implementation")

    def test_closed(self):
        self.data["profiles"]["primary"]["model"] = None
        with self.assertRaisesRegex(ValueError, "model"):
            self.read()
        self.data["enabled"] = False
        self.assertFalse(self.read().enabled)
        self.data["rules"][2]["review_capability"] = "implementation"
        with self.assertRaises(ValueError):
            self.read()
        self.path.write_text('{"version":1,"version":1}')
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            Policy(self.path)

    def test_role_replay(self):
        for role in ("worker", "orchestrator"):
            subprocess.run([sys.executable, run_settings.__file__, "save", str(self.root), "--role", role],
                           check=True)
            self.assertEqual("--role" in run_settings.args(self.root), role == "orchestrator")

    def test_cli(self):
        cli = ROOT / "runtime/agentrun/agentrun"
        self.read()
        p = subprocess.run([cli, "routing", "explain", "--file", self.path, "--capability", "code_review"],
                           capture_output=True, check=True)
        self.assertEqual(json.loads(p.stdout)["access"], "read")
        p = subprocess.run([cli, "dry-run", "assist", "--role", "orchestrator", "--submit", "go"],
                           capture_output=True)
        self.assertEqual(p.returncode, 2)
        self.assertIn(b"orchestrator", p.stderr)
