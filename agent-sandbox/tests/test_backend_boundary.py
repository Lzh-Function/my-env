"""The core (runtime/agentrun) knows no Slurm commands; each backend provides the same interface."""

import ast
import os
import re
import subprocess
import unittest
from pathlib import Path

os.environ.setdefault("AGENTRUN_BACKEND", "slurm")

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "runtime/agentrun"
BACKENDS = ROOT / "runtime/backends"
SLURM = {"srun", "sbatch", "squeue", "scontrol", "sinfo", "scancel", "sacct", "salloc"}
# Entries kept at their old paths for files written before the split (hold jobs, crontab, extensions).
SHIMS = {"hold.py", "overlap.py", "interactive-runner.py"}
# Choosing the backend looks for sbatch on PATH.
ALLOWED = {"backend.py"}
INVOKE = re.compile(r"(?:^|[;&|(]|\$\(|\bexec|\bthen|\bdo|\belse)\s*(" + "|".join(sorted(SLURM)) + r")\b")


class BoundaryTests(unittest.TestCase):
    def test_core_python_never_names_a_slurm_command(self):
        found = []
        for path in sorted(CORE.glob("*.py")):
            if path.name in SHIMS | ALLOWED:
                continue
            for node in ast.walk(ast.parse(path.read_text(), str(path))):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in SLURM:
                    found.append(f"{path.name}:{node.lineno}: {node.value!r}")
        self.assertEqual(found, [], "Slurm commands belong to runtime/backends/slurm")

    def test_core_shell_never_runs_a_slurm_command(self):
        found = []
        for path in [CORE / "agentrun", *sorted(CORE.glob("*.sh")), *sorted(CORE.glob("lib/*.sh"))]:
            heredoc = None
            for number, line in enumerate(path.read_text().splitlines(), 1):
                if heredoc:  # text for people (usage), not commands
                    heredoc = None if line.strip() == heredoc else heredoc
                    continue
                started = re.search(r"<<-?\s*'?([A-Z]+)'?", line)
                if started:
                    heredoc = started.group(1)
                code = line.split("#", 1)[0] if not line.lstrip().startswith("#") else ""
                if INVOKE.search(code):
                    found.append(f"{path.name}:{number}: {line.strip()}")
        self.assertEqual(found, [], "Slurm commands belong to runtime/backends/slurm")

    def test_every_backend_defines_the_same_interface(self):
        definitions = {}
        for backend in ("slurm", "local"):
            script = (f'ROOT_DIR={ROOT}; source "$ROOT_DIR/runtime/backends/{backend}/backend.sh"; '
                      "declare -F | awk '{print $3}'")
            names = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True).stdout.split()
            definitions[backend] = {name for name in names if name.startswith(("backend_", "wizard_"))}
        self.assertEqual(definitions["slurm"] - {"wizard_new_hold", "wizard_valid_hold_time", "wizard_overlap"},
                         definitions["local"])
        self.assertTrue({"backend_run_interactive", "backend_submit", "backend_stop", "backend_hold"} <= definitions["local"])

    def test_the_old_paths_still_work(self):
        for name in SHIMS:
            self.assertTrue((CORE / name).is_file(), name)
        result = subprocess.run(["python3", str(CORE / "hold.py"), "--help"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("dispatch", result.stdout)
        script = (f"import sys; sys.path.insert(0, {str(CORE)!r}); import hold, overlap, common_util;"
                  "print(hold.__file__, overlap.__file__, callable(common_util.squeue_running))")
        result = subprocess.run(["python3", "-c", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("backends/slurm/hold.py", result.stdout)
        self.assertIn("backends/slurm/overlap.py", result.stdout)

    def test_every_file_the_launcher_sources_is_in_git(self):
        inside = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True)
        if inside.returncode:
            self.skipTest("not a git checkout (the Docker cluster copies files without .git)")
        sources = [CORE / "agentrun", *sorted(BACKENDS.glob("*/backend.sh"))]
        wanted = set()
        for path in sources:
            for match in re.finditer(r'source "\$ROOT_DIR/([^"$]+)"', path.read_text()):
                wanted.add(match.group(1))
        for backend in ("slurm", "local"):
            wanted.add(f"runtime/backends/{backend}/backend.sh")
        self.assertTrue(any(name.startswith("runtime/agentrun/lib/") for name in wanted), wanted)
        for name in sorted(wanted):
            tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--error-unmatch", name], capture_output=True)
            self.assertEqual(tracked.returncode, 0, f"{name} is not tracked by git (an ignore rule?)")


if __name__ == "__main__":
    unittest.main()
