"""The local backend: sessions start on this machine with apptainer, and Slurm is never called.

A fake apptainer stands in for the container; every Slurm command on PATH is a tripwire that
records its name and fails, and each test checks that none was called.
"""

import json
import os
import pty
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "runtime/agentrun/agentrun"
LOCAL_SESSION = ROOT / "runtime/backends/local/local_session.py"
SLURM_COMMANDS = ("srun", "sbatch", "squeue", "scontrol", "sinfo", "scancel", "sacct", "salloc")

FAKE_APPTAINER = r'''#!/usr/bin/env python3
import json, os, signal, sys, time
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("fake apptainer 1.5.3")
    sys.exit(0)
args = sys.argv[1:]
assert args[0] == "exec", args
run = Path(next(a.split(":/runs:rw")[0] for a in args if a.endswith(":/runs:rw")))
seen = {"args": args, "env": {k: v for k, v in os.environ.items()
                              if k.startswith(("SLURM_", "APPTAINERENV_")) or k == "AGENTRUN_BACKEND"},
        "tty": os.isatty(0), "pid": os.getpid(), "sid": os.getsid(0)}
(run / "fake-apptainer.json").write_text(json.dumps(seen))
mode = os.environ.get("FAKE_MODE", "ok")
# A native conversation, as Claude Code keeps it, so the session can be resumed.
projects = next((a.split(":/home/sandbox/.claude/projects:rw")[0] for a in args
                 if a.endswith(":/home/sandbox/.claude/projects:rw")), None)
if projects:
    ident = "11111111-2222-3333-4444-555555555555"
    folder = Path(projects) / "-workspace"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / (ident + ".jsonl")).open("a") as stream:
        for role, text in (("user", "hello"), ("assistant", "hi")):
            stream.write(json.dumps({"sessionId": ident, "cwd": "/workspace", "type": role,
                                     "message": {"role": role, "content": text}}) + "\n")
if mode == "interactive":
    signal.signal(signal.SIGINT, lambda *_: print("GOT_SIGINT", flush=True))
    print("FAKE_READY", flush=True)
    line = sys.stdin.readline()
    print("GOT:" + line.strip(), flush=True)
    sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
if mode == "sleep":
    (run / "fake-started").write_text(str(os.getpid()))
    signal.signal(signal.SIGTERM, lambda *_: ((run / "fake-terminated").write_text("TERM"), sys.exit(143)))
    while True:
        time.sleep(0.2)
(run / "artifacts/report.md").write_text("# Report\n\nDone locally.\n")
(run / "artifacts/run_title.txt").write_text("finished local batch\n")
print("FAKE_BATCH_DONE")
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
'''

TRIPWIRE = '''#!/bin/sh
printf '%s\\n' "$(basename "$0") $*" >> "$TRIPWIRE_LOG"
exit 99
'''


class LocalBackendTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="local backend ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.repo = self.root / "repo with space"
        self.repo.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.bin / "apptainer").write_text(FAKE_APPTAINER)
        (self.bin / "apptainer").chmod(0o755)
        for name in SLURM_COMMANDS:
            (self.bin / name).write_text(TRIPWIRE)
            (self.bin / name).chmod(0o755)
        self.trip = self.root / "tripwire.log"
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("AGENTRUN_", "SLURM_", "AGENT_REVIEW_"))}
        self.env.update(HOME=str(self.home), PATH=f"{self.bin}:{os.environ['PATH']}", AGENTRUN_BACKEND="local",
                        AGENTRUN_HISTORY_DIR=str(self.root / "history"), TRIPWIRE_LOG=str(self.trip),
                        AGENTRUN_TIMEZONE="Asia/Tokyo", WIZARD_UI="plain", TERM="dumb")

    def tearDown(self):
        # A detached batch run must not outlive its test.
        for record in self.repo.glob(".agent-runs/*/live/local_job.json"):
            try:
                pid = json.loads(record.read_text())["pid"]
                os.kill(pid, signal.SIGKILL)
            except (OSError, ValueError, KeyError):
                pass

    def assert_no_slurm(self):
        self.assertFalse(self.trip.exists(), self.trip.read_text() if self.trip.exists() else "")

    def cli(self, *args, expected=0, env=None, cwd=None):
        result = subprocess.run([str(LAUNCHER), *map(str, args)], cwd=cwd or self.repo, env=env or self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def latest(self):
        return (self.repo / ".agent-runs/latest").resolve()

    def wait(self, predicate, seconds=30):
        deadline = time.monotonic() + seconds
        while not predicate():
            self.assertLess(time.monotonic(), deadline, "timed out")
            time.sleep(0.1)

    # -- choosing the backend --------------------------------------------------

    def test_the_backend_is_chosen_by_env_then_machine_setting_then_sbatch(self):
        env = dict(self.env)
        del env["AGENTRUN_BACKEND"]
        # A PATH without sbatch (the Docker cluster has a real one in /usr/bin): only python3.
        (self.root / "nobin").mkdir()
        (self.root / "nobin/python3").symlink_to(sys.executable)
        plain_path = str(self.root / "nobin")
        run = lambda *a, **kw: subprocess.run([sys.executable, str(ROOT / "runtime/agentrun/backend.py"), *a],
                                              env=kw.get("env", env), capture_output=True, text=True)
        self.assertTrue(run("resolve").stdout.startswith("slurm\t"))  # sbatch (a tripwire here) is on PATH
        self.assertTrue(run("resolve", env=dict(env, PATH=plain_path)).stdout.startswith("local\t"))
        self.assertEqual(run("local").returncode, 0)
        stored = json.loads((self.home / ".agentrun/backend.json").read_text())
        self.assertEqual(stored, {"hosts": {socket.gethostname(): "local"}})
        self.assertTrue(run("resolve").stdout.startswith("local\t"))
        self.assertTrue(run("resolve", env=dict(env, AGENTRUN_BACKEND="slurm")).stdout.startswith("slurm\t"))
        self.assertEqual(run("auto").returncode, 0)
        self.assertTrue(run("resolve").stdout.startswith("slurm\t"))
        self.assertEqual(run("bogus").returncode, 2)
        shown = subprocess.run([str(LAUNCHER), "backend"], env=dict(env, AGENTRUN_BACKEND="local"),
                               capture_output=True, text=True)
        self.assertIn("ローカル（このマシンで直接起動）", shown.stdout)
        self.assertIn("環境変数 AGENTRUN_BACKEND", shown.stdout)
        self.assert_no_slurm()

    # -- preparing --------------------------------------------------------------

    def test_a_local_plan_has_no_slurm_in_it(self):
        dry = self.cli("dry-run", "assist", "--agent", "codex", "--no-secrets", "--no-gh-broker", "--gpus", "1")
        self.assertIn("launch_method: local (interactive, on this machine)", dry.stdout)
        self.assertIn("this machine (local backend, no Slurm)", dry.stdout)
        self.assertNotIn("srun", dry.stdout)
        self.assertIn(" --nv", dry.stdout)
        self.cli("experiment", "--agent", "claude", "--no-secrets", "--no-gh-broker", "train it")
        run = self.latest()
        script = (run / "apptainer_exec.sh").read_text()
        self.assertIn("export APPTAINERENV_AGENTRUN_BACKEND=local", script)
        self.assertNotIn("SLURM", script)
        submit = (run / "submit.sbatch").read_text()
        self.assertNotIn("#SBATCH", submit)
        self.assertIn("backend: local", (run / "capsule.yaml").read_text())
        prompt = (run / "prompt.txt").read_text()
        self.assertTrue(prompt.startswith("/goal You are running inside an HPC agent capsule."))
        self.assertIn("are requested but not enforced", prompt)
        prepared = self.cli("experiment", "--agent", "claude", "--no-secrets", "--no-gh-broker", "x").stdout
        self.assertIn("起動の前に配置します", prepared)
        self.assert_no_slurm()

    def test_slurm_only_features_are_refused_clearly(self):
        result = self.cli("assist", "--overlap", "123", "--no-secrets", expected=2)
        self.assertIn("ローカル版", result.stderr)
        result = self.cli("hold", "start", expected=2)
        self.assertIn("ローカル版", result.stderr)
        self.assertFalse((self.repo / ".agent-runs").exists() and any((self.repo / ".agent-runs").iterdir()))
        self.assert_no_slurm()

    # -- batch --------------------------------------------------------------------

    def test_a_batch_run_starts_detached_and_is_archived_when_it_ends(self):
        env = dict(self.env, SLURM_JOB_ID="4242", SLURM_STEP_ID="7")  # as if run inside a Slurm shell
        started = self.cli("assist", "--submit", "--agent", "codex", "--no-secrets", "--no-gh-broker", "do it", env=env)
        self.assertIn("このマシンでバッチ実行を始めました", started.stdout)
        planned = self.latest()
        renamed = planned.with_name(planned.name + "_finished-local-batch")
        self.wait(lambda: (renamed / "live/session_finished.txt").exists(), 60)
        status = json.loads((renamed / "live/status.json").read_text())
        self.assertEqual(status["status"], "success")
        self.assertFalse((renamed / "home").exists())
        seen = json.loads((renamed / "fake-apptainer.json").read_text())
        self.assertNotIn("SLURM_JOB_ID", seen["env"])  # the host's Slurm variables stay out
        self.assertEqual(seen["env"]["APPTAINERENV_AGENTRUN_BACKEND"], "local")
        self.assertIn("FAKE_BATCH_DONE", (renamed / "live/slurm.out").read_text())
        self.assertEqual((renamed / "live/slurm_job_id.txt").read_text().strip(), "")
        self.wait(lambda: "exit_code" in json.loads((renamed / "live/local_job.json").read_text()), 30)
        job = json.loads((renamed / "live/local_job.json").read_text())
        self.assertEqual((job["kind"], job["exit_code"]), ("batch", 0))
        self.wait(lambda: (renamed / "live/history_export.json").exists(), 60)
        self.assertNotEqual(json.loads((renamed / "live/history_export.json").read_text())["status"], "failed")
        records = list((self.root / "history/jobs").glob("*.json"))
        self.assertEqual(len(records), 1)
        self.wait(lambda: json.loads(records[0].read_text()).get("status") == "archived", 30)
        self.assertEqual(json.loads(records[0].read_text())["backend"], "local")
        self.assert_no_slurm()

    def test_a_running_batch_shows_in_ps_and_stops_cleanly(self):
        env = dict(self.env, FAKE_MODE="sleep")
        self.cli("assist", "--submit", "--agent", "claude", "--no-secrets", "--no-gh-broker", "wait", env=env)
        run = self.latest()
        self.wait(lambda: (run / "fake-started").exists(), 30)
        listing = self.cli("ps")
        self.assertIn("ローカル版", listing.stdout)
        self.assertIn(run.name, listing.stdout)
        self.assertIn("バッチ", listing.stdout)
        menu = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import run_menu;"
                               "print(run_menu.state(__import__('pathlib').Path(sys.argv[2]), run_menu.running_jobs()))",
                               str(ROOT / "runtime/agentrun"), str(run)], env=self.env, capture_output=True, text=True)
        self.assertEqual(menu.stdout.strip(), "実行中（このマシン）", menu.stderr)
        stopped = self.cli("stop", run.name)
        self.assertIn("止めました", stopped.stdout)
        self.assertTrue((run / "fake-terminated").exists())
        self.wait(lambda: (run / "live/session_finished.txt").exists(), 30)
        self.assertEqual(json.loads((run / "live/status.json").read_text())["status"], "failed")
        self.assertFalse((run / "home").exists())
        self.assertIn("このマシンで実行中の agentrun はありません", self.cli("ps").stdout)
        self.assertIn("動いていません", self.cli("stop", run.name).stdout)
        self.assert_no_slurm()

    # -- interactive ------------------------------------------------------------

    def drive(self, args, replies, env):
        """Run the launcher on a terminal of its own; replies are (marker, bytes) pairs."""
        pid, master = pty.fork()
        if pid == 0:
            os.chdir(self.repo)
            os.execve(str(LAUNCHER), [str(LAUNCHER), *args], env)
        output = bytearray()
        pending = list(replies)
        deadline = time.monotonic() + 60
        while True:
            self.assertLess(time.monotonic(), deadline, output.decode(errors="replace"))
            ready, _, _ = select.select([master], [], [], 0.1)
            if ready:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    data = b""
                if not data:
                    break
                output.extend(data)
            while pending and pending[0][0].encode() in output:
                time.sleep(0.2)
                os.write(master, pending.pop(0)[1])
        _, status = os.waitpid(pid, 0)
        os.close(master)
        return os.waitstatus_to_exitcode(status), output.decode(errors="replace")

    def test_an_interactive_session_gets_a_terminal_of_its_own(self):
        env = dict(self.env, FAKE_MODE="interactive", SLURM_JOB_ID="4242")
        code, output = self.drive(["assist", "--agent", "codex", "--no-secrets", "--no-gh-broker"],
                                  [("FAKE_READY", b"\x03"), ("GOT_SIGINT", b"hello\r")], env)
        self.assertEqual(code, 0, output)
        self.assertIn("対話セッションを起動します: このマシン（ローカル版）", output)
        self.assertIn("GOT_SIGINT", output)  # Ctrl+C reached the CLI; the launcher kept going
        self.assertIn("GOT:hello", output)
        run = self.latest()
        seen = json.loads((run / "fake-apptainer.json").read_text())
        self.assertTrue(seen["tty"])
        self.assertNotIn("SLURM_JOB_ID", seen["env"])
        job = json.loads((run / "live/local_job.json").read_text())
        self.assertEqual((job["kind"], job["exit_code"]), ("interactive", 0))
        self.assertNotEqual(seen["sid"], os.getsid(0))  # the container leads a session of its own
        self.assertFalse((run / "home").exists())
        self.assertIn("後片付けが終わりました", output)
        self.assert_no_slurm()

    def test_a_resumed_session_continues_on_this_machine(self):
        env = dict(self.env, FAKE_MODE="interactive")
        code, output = self.drive(["assist", "--agent", "claude", "--no-secrets", "--no-gh-broker"],
                                  [("FAKE_READY", b"first\r")], env)
        self.assertEqual(code, 0, output)
        first = self.latest()
        sessions = subprocess.run([sys.executable, str(ROOT / "runtime/agentrun/sessions.py"), "list",
                                   str(self.repo / ".agent-runs")], env=env, capture_output=True, text=True)
        self.assertIn(first.name, sessions.stdout + sessions.stderr)
        env = dict(env, _AGENTRUN_RESUME_CONFIRMED="1")
        code, output = self.drive(["resume", first.name], [("FAKE_READY", b"again\r")], env)
        self.assertEqual(code, 0, output)
        self.assertIn("このマシン（ローカル版）で対話再開します", output)
        resumed = self.latest()
        self.assertNotEqual(resumed, first)
        self.assertTrue((resumed / "live/.agent_stopped_at").exists())
        self.assertIn("GOT:again", output)
        self.assert_no_slurm()

    # -- the rest of the machine ------------------------------------------------

    def test_smoke_test_doctor_and_build_run_here(self):
        smoke = self.cli("smoke-test", "--agent", "codex", "--submit")
        self.assertIn("このマシンで実行しました", smoke.stdout)
        run = sorted((self.repo / ".agent-runs").glob("*_smoke-test_codex*"))[-1]
        self.assertEqual(json.loads((run / "live/status.json").read_text())["status"], "success")
        doctor = self.cli("doctor", "--agent", "codex", expected=1)  # no image, no auth here
        self.assertIn("[OK] backend:local", doctor.stdout)
        self.assertIn("[OK] command:apptainer", doctor.stdout)
        self.assertNotIn("sinfo", doctor.stdout)
        build = subprocess.run(["bash", str(ROOT / "runtime/apptainer/build-images.sh")], env=self.env,
                               capture_output=True, text=True)
        self.assertEqual(build.returncode, 0, build.stderr)
        self.assert_no_slurm()

    def test_the_overseer_needs_no_setup_and_hooks_allow_work(self):
        shown = self.cli("shared")
        self.assertIn(str(self.home / ".agentrun/shared"), shown.stdout)
        self.assertIn("ローカル版の既定", shown.stdout)
        hook = ROOT / "common/hooks/check_login_node.py"
        payload = json.dumps({"tool_input": {"command": "python train.py"}})
        blocked = subprocess.run([sys.executable, str(hook)], input=payload, capture_output=True, text=True,
                                 env={"PATH": os.environ["PATH"]})
        self.assertEqual(blocked.returncode, 2)
        allowed = subprocess.run([sys.executable, str(hook)], input=payload, capture_output=True, text=True,
                                 env={"PATH": os.environ["PATH"], "AGENTRUN_BACKEND": "local"})
        self.assertEqual(allowed.returncode, 0, allowed.stdout)
        self.assert_no_slurm()

    def test_the_local_runner_tells_running_from_ended_runs(self):
        run = self.root / "run"
        (run / "live").mkdir(parents=True)
        state = lambda: subprocess.run([sys.executable, str(LOCAL_SESSION), "state", str(run)],
                                       capture_output=True, text=True).stdout.strip()
        self.assertEqual(state(), "none")
        sleeper = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait()))
        sys.path.insert(0, str(LOCAL_SESSION.parent))
        import local_session
        local_session.write_job(run, sleeper.pid, "batch")
        self.assertEqual(state(), "running")
        record = json.loads((run / "live/local_job.json").read_text())
        record["start"] = "1"  # the same pid reused by another process
        (run / "live/local_job.json").write_text(json.dumps(record))
        self.assertEqual(state(), "ended")
        record.update(start=local_session.start_ticks(sleeper.pid), host="another-machine")
        (run / "live/local_job.json").write_text(json.dumps(record))
        self.assertEqual(state(), "unknown")


if __name__ == "__main__":
    unittest.main()
