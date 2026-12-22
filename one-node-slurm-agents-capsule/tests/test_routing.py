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

    def test_shipped_policy_tunes_effort_without_changing_the_parent(self):
        policy = Policy(HOST_FILE)
        self.assertTrue(policy.enabled)
        for size, effort in (("small", "low"), ("standard", "medium"), ("large", "high")):
            self.assertEqual(policy.resolve("investigation", size)["effort"], effort)
            doc = policy.resolve("documentation", size, "ja")
            self.assertEqual(doc["model"], "gemini-4-neon-" + effort)
            self.assertNotIn("effort", doc)
        self.assertEqual(policy.resolve("implementation", "small")["executor"], "parent")
        self.assertEqual(policy.resolve("implementation", "large")["effort"], "high")
        self.assertEqual(policy.resolve("implementation", "large", effort="low")["effort"], "low")
        self.assertEqual(policy.resolve("code_review")["effort"], "high")
        with self.assertRaises(ValueError):
            policy.resolve("documentation", "large", "ja", effort="low")

    def test_review_rounds_default_and_range(self):
        key = "max_review_rounds"
        self.assertEqual(Policy(HOST_FILE).limits[key], 5)
        del self.data["execution"][key]
        self.assertEqual(self.read().limits[key], 5)
        for value in (1, 2, 6, 20):
            with self.subTest(value=value):
                self.data["execution"][key] = value
                self.assertEqual(self.read().limits[key], value)
        for value in (0, 21, True, 5.0, "5", None):
            with self.subTest(value=value):
                self.data["execution"][key] = value
                with self.assertRaisesRegex(ValueError, key):
                    self.read()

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

    def test_parent_runs_and_execution_limits(self):
        policy = self.read()
        self.assertEqual(policy.resolve("long_running")["executor"], "parent")
        self.assertEqual(policy.limits["timeout_seconds"], 21600)
        bounds = {"timeout_seconds": (0, 86400), "idle_notice_seconds": (1, 86400),
                  "lease_timeout_seconds": (1, 1800)}
        execution = self.data["execution"]
        execution.pop("timeout_seconds")
        self.assertEqual(self.read().limits, policy.limits)
        for key, (low, high) in bounds.items():
            for value in (low, high):
                execution[key] = value
                self.assertEqual(self.read().limits[key], value)
            for bad in (low - 1, high + 1, True, "0", None):
                execution[key] = bad
                with self.assertRaisesRegex(ValueError, key):
                    self.read()
            del execution[key]
        self.assertIs(self.read().limits["gpu"], True)
        execution["gpu"] = False
        self.assertIs(self.read().limits["gpu"], False)
        execution["gpu"] = 1
        with self.assertRaisesRegex(ValueError, "gpu"):
            self.read()
        del execution["gpu"]
        rule = next(r for r in self.data["rules"] if r["id"] == "parent-run")
        del rule["executor"]
        rule["profile"] = "primary"
        with self.assertRaisesRegex(ValueError, "parent"):
            self.read()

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

    def test_all_parent_launch_plans(self):
        import os
        launcher = ROOT / "runtime/agentrun/agentrun"
        for agent in ("claude", "codex", "antigravity"):
            run = self.root / agent
            script = ('source "$1"; parse_run_args --agent "$2" --role orchestrator --no-secrets; '
                      'write_plan assist "$2" "$PWD" "" 0 00:10:00 task "$3" "" interactive')
            subprocess.run(["bash", "-c", script, "bash", launcher, agent, run], cwd=self.root, check=True,
                           env=dict(os.environ, HOME=str(self.root), AGENTRUN_TMUX="off"))
            self.assertEqual(json.loads((run / "launch.json").read_text())["role"], "orchestrator")
            self.assertIn("delegate_policy", (run / "container_config/rules.md").read_text())
            self.assertIn("parent_runs", (run / "container_config/rules.md").read_text())
            self.assertIn("container_config/rules.md", (run / "apptainer_exec.sh").read_text())

    def test_slurm_gpu_mask_is_forwarded_from_the_compute_step_not_the_submission_host(self):
        import os
        launcher = ROOT / "runtime/agentrun/agentrun"
        run = self.root / "allocated"
        script = ('source "$1"; parse_run_args --agent claude --role orchestrator --no-secrets; '
                  'write_plan assist claude "$PWD" "" 2 00:10:00 task "$2" "" interactive')
        subprocess.run(["bash", "-c", script, "bash", launcher, run], cwd=self.root, check=True,
                       env=dict(os.environ, HOME=str(self.root), AGENTRUN_TMUX="off", CUDA_VISIBLE_DEVICES="9"))
        lines = (run / "apptainer_exec.sh").read_text().splitlines()
        exports = "\n".join(line for line in lines if "APPTAINERENV_" in line and "VISIBLE" in line)
        self.assertIn("export APPTAINERENV_AGENTRUN_GPU_COUNT=2", lines)
        for mask in ("3,1", ""):
            result = subprocess.run(["bash", "-eu", "-c", exports + '\necho "$APPTAINERENV_CUDA_VISIBLE_DEVICES"'],
                                    capture_output=True, check=True, text=True, env={"CUDA_VISIBLE_DEVICES": mask})
            self.assertEqual(result.stdout, mask + "\n")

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
