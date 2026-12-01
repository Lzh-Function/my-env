#!/usr/bin/env python3
"""The local backend end to end: real Apptainer, the offline fake CLIs of the Docker cluster test.

Needs apptainer on PATH and an image with the fake CLIs (the agent-root stage of
tests/slurm/docker/Dockerfile built as a SIF), given as AGENTRUN_LOCAL_E2E_IMAGE. Skipped otherwise.
The checkout is copied to a temporary folder so the image can be placed where agentrun looks for it.
Every Slurm command on PATH is a tripwire: the local backend must never call one.

  docker build --target agent-root -t agentrun-local-test -f tests/slurm/docker/Dockerfile \\
      --build-context groupchat=../agent-groupchat .
  apptainer build test-system.sif docker-daemon://agentrun-local-test:latest
  AGENTRUN_LOCAL_E2E_IMAGE=$PWD/test-system.sif python3 tests/local/test_local_e2e.py
"""

import json
import os
import pty
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2]
GROUPCHAT = SOURCE.parent / "agent-groupchat"
IMAGE = os.environ.get("AGENTRUN_LOCAL_E2E_IMAGE", "")
SLURM_COMMANDS = ("srun", "sbatch", "squeue", "scontrol", "sinfo", "scancel", "sacct", "salloc")
TRIPWIRE = '#!/bin/sh\nprintf "%s\\n" "$(basename "$0") $*" >> "$TRIPWIRE_LOG"\nexit 99\n'
AGENTS = ("claude", "codex", "antigravity")


@unittest.skipUnless(IMAGE and Path(IMAGE).is_file() and shutil.which("apptainer"),
                     "set AGENTRUN_LOCAL_E2E_IMAGE to the fake-CLI image and put apptainer on PATH")
class LocalEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="local e2e ")
        cls.root = Path(cls.temp.name)
        cls.checkout = cls.root / "agent sandbox"
        shutil.copytree(SOURCE, cls.checkout, symlinks=True,
                        ignore=shutil.ignore_patterns(".agent-runs", "__pycache__", "*.sif", "tests"))
        os.link(IMAGE, cls.checkout / "runtime/apptainer/base-system.sif") if os.stat(IMAGE).st_dev == \
            os.stat(cls.checkout).st_dev else shutil.copy(IMAGE, cls.checkout / "runtime/apptainer/base-system.sif")
        cls.launcher = cls.checkout / "runtime/agentrun/agentrun"
        cls.home = cls.root / "home"
        for agent, relative in (("codex", ".codex/auth.json"), ("claude", ".claude/.credentials.json"),
                                ("claude", ".claude.json"),
                                ("antigravity", ".gemini/antigravity-cli/antigravity-oauth-token"),
                                ("antigravity", ".gemini/antigravity-cli/installation_id")):
            path = cls.home / ".agentrun/auth" / agent / relative
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.write_text('{"synthetic":"offline-seed"}')
            path.chmod(0o600)
        cls.bin = cls.root / "bin"
        cls.bin.mkdir()
        for name in SLURM_COMMANDS:
            (cls.bin / name).write_text(TRIPWIRE)
            (cls.bin / name).chmod(0o755)
        cls.trip = cls.root / "tripwire.log"
        cls.env = {key: value for key, value in os.environ.items()
                   if not key.startswith(("AGENTRUN_", "SLURM_", "AGENT_REVIEW_", "TMUX"))}
        cls.env.update(HOME=str(cls.home), PATH=f"{cls.bin}:{os.environ['PATH']}", AGENTRUN_BACKEND="local",
                       AGENTRUN_HISTORY_DIR=str(cls.root / "history"), TRIPWIRE_LOG=str(cls.trip),
                       TERM="xterm-256color", WIZARD_UI="plain")

    @classmethod
    def tearDownClass(cls):
        # The group chat's tmux server lives under this test's own TMUX_TMPDIR, never the user's.
        subprocess.run(["tmux", "kill-server"], capture_output=True, env=dict(os.environ, TMUX_TMPDIR=str(cls.root / "tmux")))
        for record in cls.root.rglob("live/local_job.json"):
            try:
                os.kill(json.loads(record.read_text())["pid"], signal.SIGKILL)
            except (OSError, ValueError, KeyError):
                pass
        cls.temp.cleanup()

    def tearDown(self):
        self.assertFalse(self.trip.exists(), self.trip.read_text() if self.trip.exists() else "")

    # -- helpers ----------------------------------------------------------------------

    def repo(self, name, **options):
        path = Path(tempfile.mkdtemp(prefix=name + " ", dir=self.root))
        subprocess.run(["git", "init", "-q", "-b", "work", str(path)], check=True)
        (path / "code.py").write_text("value = 1\n")
        # This machine has no node-local SSD (/scratch/USER) like the cluster's compute node.
        (path / ".capsule-test.json").write_text(json.dumps({"ssd": False, **options}))
        return path

    def cli(self, cwd, *args, expected=0, env=None, timeout=120):
        result = subprocess.run([str(self.launcher), *map(str, args)], cwd=cwd, env=env or self.env,
                                capture_output=True, text=True, timeout=timeout)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def wait(self, predicate, seconds=180):
        deadline = time.monotonic() + seconds
        while True:
            value = predicate()
            if value:
                return value
            self.assertLess(time.monotonic(), deadline, "timed out waiting")
            time.sleep(0.5)

    def drive(self, cwd, args, until, env=None, seconds=240):
        """Run an interactive launch on a terminal of its own until it exits; returns (code, output)."""
        pid, master = pty.fork()
        if pid == 0:
            os.chdir(cwd)
            os.execve(str(self.launcher), [str(self.launcher), *args], env or self.env)
        output = bytearray()
        deadline = time.monotonic() + seconds
        while True:
            if time.monotonic() > deadline:
                os.kill(pid, signal.SIGTERM)
                self.fail("interactive launch did not finish: " + output.decode(errors="replace")[-3000:])
            ready, _, _ = select.select([master], [], [], 0.2)
            if ready:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    data = b""
                if not data:
                    break
                output.extend(data)
        _, status = os.waitpid(pid, 0)
        os.close(master)
        text = output.decode(errors="replace")
        self.assertIn(until, text)
        return os.waitstatus_to_exitcode(status), text

    def batch(self, repo, agent, mode="experiment", expected=0, env=None):
        started = self.cli(repo, mode, "--agent", agent, "--no-gh-broker", "--submit", "offline fixture", env=env)
        self.assertIn("このマシンでバッチ実行を始めました", started.stdout)
        planned = (repo / ".agent-runs/latest").resolve()

        def finished():
            for candidate in [planned, *planned.parent.glob(planned.name + "_*")]:
                if (candidate / "live/session_finished.txt").is_file():
                    return candidate
            return None

        run = self.wait(finished)
        diagnostic = (run / "live/slurm.err").read_text() + (run / "live/stderr.log").read_text()
        self.assertEqual(int((run / "live/exit_code.txt").read_text()), expected, diagnostic)
        return run

    # -- tests --------------------------------------------------------------------------

    def test_batch_runs_every_agent_and_archives_its_conversation(self):
        for agent in AGENTS:
            with self.subTest(agent=agent):
                repo = self.repo(f"batch-{agent}")
                run = self.batch(repo, agent)
                self.assertIn("Completed fixture work", (run / "artifacts/report.md").read_text())
                self.assertIn("backend: local", (run / "capsule.yaml").read_text())
                self.wait(lambda: (run / "live/history_export.json").is_file())
                export = json.loads((run / "live/history_export.json").read_text())
                self.assertNotEqual(export.get("status"), "failed", export)
                self.assertFalse((run / "home").exists())
                if shutil.which("jq"):  # verify-run reads the JSON files with jq
                    verify = self.cli(repo, "verify-run", run, expected=0)
                    self.assertIn("[OK] final_status:success", verify.stdout)

    def test_interactive_sessions_and_resume_for_every_agent(self):
        for agent in AGENTS:
            with self.subTest(agent=agent):
                repo = self.repo(f"interactive-{agent}")
                code, output = self.drive(repo, ["assist", "--agent", agent, "--no-gh-broker"], "AGENT_READY:" + agent)
                self.assertEqual(code, 0, output[-3000:])
                self.assertIn("対話セッションを起動します: このマシン（ローカル版）", output)
                first = (repo / ".agent-runs/latest").resolve()
                self.assertFalse((first / "home").exists())
                env = dict(self.env, _AGENTRUN_RESUME_CONFIRMED="1")
                code, output = self.drive(repo, ["resume", first.name], "RESUME_OK:" + agent, env=env)
                self.assertEqual(code, 0, output[-3000:])
                self.assertNotEqual((repo / ".agent-runs/latest").resolve(), first)

    def test_a_stuck_batch_run_is_stopped_with_its_whole_session(self):
        repo = self.repo("stop", hold=True)  # the fake CLI then ignores SIGTERM and waits forever
        self.cli(repo, "assist", "--agent", "codex", "--no-gh-broker", "--submit", "wait forever")
        run = (repo / ".agent-runs/latest").resolve()
        self.wait(lambda: "AGENT_READY" in (run / "live/stdout.log").read_text()
                  + (run / "live/slurm.out").read_text())
        self.assertIn(run.name, self.cli(repo, "ps").stdout)
        began = time.monotonic()
        self.cli(repo, "stop", run.name, timeout=200)

        def finished():  # a batch run is renamed after its title when it ends
            for candidate in [run, *run.parent.glob(run.name + "_*")]:
                if (candidate / "live/session_finished.txt").is_file():
                    return candidate
            return None

        ended = self.wait(finished, 120)
        # The CLI ignores SIGTERM, but the container ends with its init; nothing waits for SIGKILL.
        self.assertLess(time.monotonic() - began, 60)
        self.assertFalse((ended / "home").exists())
        self.assertNotEqual(json.loads((ended / "live/status.json").read_text())["status"], "success")
        # The runner saves the conversation after the session; then it records its exit and leaves too.
        self.wait(lambda: "exit_code" in json.loads((ended / "live/local_job.json").read_text()), 120)
        time.sleep(1)
        leftover = subprocess.run(["pgrep", "-af", run.name], capture_output=True, text=True)
        self.assertEqual(leftover.stdout.strip(), "", "processes of the stopped run are still alive")

    def test_the_overseer_reads_local_projects_without_setup(self):
        watched = self.repo("watched")
        run = self.batch(watched, "codex")
        workspace = self.home / ".agentrun/shared/overseer"
        self.assertTrue((self.home / ".agentrun/shared/projects").is_dir())
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / ".capsule-test.json").write_text(json.dumps(
            {"ssd": False, "overseer": run.name, "shared": str(self.home / ".agentrun/shared"),
             "watched_repo": str(watched)}))
        code, output = self.drive(workspace, ["overseer", "--agent", "claude", "--no-gh-broker"], "AGENT_READY:claude")
        self.assertEqual(code, 0, output[-3000:])
        overseer = (workspace / ".agent-runs/latest").resolve()
        text = (overseer / "artifacts/overseer.txt").read_text()
        for expected in ("watched", "capsule persisted conversation", "report: yes"):
            self.assertIn(expected, text)

    @unittest.skipUnless(shutil.which("tmux") and GROUPCHAT.is_dir(), "needs tmux and agent-groupchat")
    def test_a_group_chat_talks_to_its_end_on_this_machine(self):
        extension = self.root / "agent-groupchat"
        if not extension.exists():
            shutil.copytree(GROUPCHAT, extension, ignore=shutil.ignore_patterns("__pycache__", "tests"))
        registry = self.root / "extensions.json"
        registry.write_text(json.dumps({"extensions": [str(extension)]}))
        workspace = self.home / ".agentrun/shared/overseer"
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / ".capsule-test.json").write_text(json.dumps({"ssd": False, "group": True}))
        env = dict(self.env, AGENTRUN_EXTENSIONS_FILE=str(registry), TMUX_TMPDIR=str(self.root / "tmux"))
        (self.root / "tmux").mkdir(exist_ok=True)
        tmux = ["tmux"]
        started = self.cli(self.root, "group", "start", "--no-attach", env=env)
        self.assertIn("tmux attach -t agentrun-group", started.stdout)
        group = next((self.home / ".agentrun/shared/overseer/groups").iterdir())

        def ready():
            runs = [group / "members" / f"{agent}.run" for agent in AGENTS]
            return all(path.exists() and (Path(path.read_text().strip()) / "live/.agent_stopped_at").exists()
                       for path in runs)

        self.wait(ready, 300)
        tmux_env = dict(env)
        subprocess.run(tmux + ["send-keys", "-t", "agentrun-group:chat", "-l", "LOCAL GROUP QUESTION"], env=tmux_env)
        subprocess.run(tmux + ["send-keys", "-t", "agentrun-group:chat", "Enter"], env=tmux_env)

        def concluded():
            lines = [json.loads(line) for line in (group / "chat.jsonl").read_text().splitlines() if line.strip()]
            return lines if any(line["kind"] == "conclusion" for line in lines) else None

        lines = self.wait(concluded, 300)
        said = [(line["who"], line["kind"], line["text"]) for line in lines if line["kind"] != "note"]
        self.assertEqual(said[0], ("user", "say", "LOCAL GROUP QUESTION"))
        self.assertEqual(said[-1], ("claude", "conclusion", "FIXTURE CONCLUSION BY claude AFTER codex,antigravity"))
        stopped = subprocess.run([str(self.launcher), "group", "stop", "--yes"], cwd=self.root, env=env,
                                 capture_output=True, text=True, timeout=200)
        self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        for agent in AGENTS:
            run = Path((group / "members" / f"{agent}.run").read_text().strip())
            self.assertFalse((run / "home").exists(), run)
            self.assertIn("backend: local", (run / "capsule.yaml").read_text())


if __name__ == "__main__":
    unittest.main()
