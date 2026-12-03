"""The launcher helpers shared by several commands (auth files, the submit.sbatch header, the
capsule.yaml lines, the container config and the saved goal copy)."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "runtime/agentrun/agentrun"
HELPERS = ROOT / "runtime/agentrun"


class LauncherHelperTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="launcher helpers ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = dict(os.environ, HOME=str(self.root / "home"), AGENTRUN_TMUX="off", GH_ENV_FILE="")

    def bash(self, script, *args):
        return subprocess.run(["bash", "-c", 'source "$1"; shift; ' + script, "bash", str(LAUNCHER), *map(str, args)],
                              cwd=self.root, env=self.env, capture_output=True, text=True, timeout=60)

    def test_auth_files_lists_each_agents_credentials(self):
        expected = {
            "claude": [".claude/.credentials.json", ".claude.json"],
            "codex": [".codex/auth.json"],
            "antigravity": [".gemini/antigravity-cli/antigravity-oauth-token",
                            ".gemini/antigravity-cli/installation_id"],
        }
        for agent, files in expected.items():
            with self.subTest(agent=agent):
                result = self.bash('auth_files "$1"', agent)
                self.assertEqual((result.returncode, result.stdout.splitlines()), (0, files))
                required = self.bash('auth_files "$1" required', agent)
                self.assertEqual(required.stdout.splitlines(),
                                 [name for name in files if not name.endswith("installation_id")])
        self.assertEqual(self.bash("auth_files nobody").returncode, 1)

    def test_sbatch_header_has_a_gres_line_only_when_gpus_are_given(self):
        run = self.root / "run"
        result = self.bash('sbatch_header "$1" job-x part 01:00:00 8G 2 3', run)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            "#!/usr/bin/env bash", "#SBATCH --job-name=job-x", "#SBATCH --partition=part",
            "#SBATCH --time=01:00:00", "#SBATCH --mem=8G", "#SBATCH --cpus-per-task=2",
            "#SBATCH --nodes=1", "#SBATCH --ntasks=1", "#SBATCH --gres=gpu:3",
            f'#SBATCH --output="{run}/live/slurm.out"', f'#SBATCH --error="{run}/live/slurm.err"',
        ])
        result = self.bash('sbatch_header "$1" job-x "" 01:00:00 8G 1', run)
        self.assertNotIn("--gres", result.stdout)
        self.assertNotIn("--partition", result.stdout)

    def test_capsule_yaml_lines_end_with_the_overlap_job(self):
        result = self.bash('OVERLAP_JOB=12; capsule_yaml_lines id1 assist codex /repo ""')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            "run_id: id1", "mode: assist", "agent: codex", "repo: /repo", "goal: ", "allow_fuse: false",
            "secret_keys: ", "gh_broker: false", "overlap_job: 12",
        ])

    def test_lock_busy_only_while_another_process_holds_the_lock(self):
        lock = self.root / "lock"
        self.assertEqual(self.bash('lock_busy "$1"', lock).returncode, 1)
        lock.touch()
        self.assertEqual(self.bash('lock_busy "$1"', lock).returncode, 1)
        held = self.bash('exec 9>>"$1"; flock 9; bash -c \'source "$1"; lock_busy "$2"\' bash "$2" "$1" 9>&-',
                         lock, LAUNCHER)
        self.assertEqual(held.returncode, 0, held.stderr)

    def test_container_config_adds_the_review_server_and_an_overseers_guards(self):
        directory = self.root / "config"
        directory.mkdir()
        (directory / "settings.json").write_text(json.dumps({"permissions": {"deny": ["SendMessage"]}}))
        subprocess.run(["python3", str(HELPERS / "run_settings.py"), "container-config", str(directory), "claude", "1"],
                       check=True, timeout=30)
        settings = json.loads((directory / "settings.json").read_text())
        self.assertEqual(settings["permissions"]["deny"], ["SendMessage", "ListAgents"])
        self.assertIs(settings["isolatePeerMachines"], True)
        self.assertIn("cross-review", json.loads((directory / "review-mcp.json").read_text())["mcpServers"])
        (directory / "config.toml").write_text("model = 'x'\n")
        subprocess.run(["python3", str(HELPERS / "run_settings.py"), "container-config", str(directory), "codex", "0"],
                       check=True, timeout=30)
        self.assertIn("[mcp_servers.cross-review]", (directory / "config.toml").read_text())

    def test_copy_goal_copies_only_a_regular_file_up_to_one_mebibyte(self):
        source = self.root / "source"
        source.mkdir()
        dest = self.root / "goal.yaml"

        def copy():
            return subprocess.run(["python3", str(HELPERS / "safe_files.py"), "copy-goal", str(source), str(dest)],
                                  capture_output=True, text=True, timeout=30)

        (source / "goal.yaml").write_text("goal: x\n")
        self.assertEqual(copy().returncode, 0)
        self.assertEqual(dest.read_text(), "goal: x\n")
        (source / "goal.yaml").write_bytes(b"x" * ((1 << 20) + 1))
        result = copy()
        self.assertEqual(result.returncode, 1)
        self.assertIn("目標ファイルが大きすぎます（1 MiB まで）", result.stderr)
        (source / "goal.yaml").unlink()
        (source / "goal.yaml").symlink_to(dest)
        result = copy()
        self.assertEqual(result.returncode, 1)
        self.assertIn("safe_files: ", result.stderr)


if __name__ == "__main__":
    unittest.main()
