"""確保ジョブ（agentrun hold）を mock Slurm で検証する。"""

import contextlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

from test_overlap import JOB, LAUNCHER, OverlapBase
from test_sessions import sessions

sys.path.insert(0, str(LAUNCHER.parent))
import history  # noqa: E402

HOLD = "7001"
HELPER = LAUNCHER.with_name("hold.py")

MOCK_SINFO = r'''#!/usr/bin/env python3
import sys
args = " ".join(sys.argv[1:])
if "--format=%P" in args:
    print("gpu*")
    print("small")
elif "--Node" in args:
    print("node01|64|512000|gpu:a100:4(S:0-1)")
elif "--format=%l" in args:
    print("7-00:00:00")
'''

# Records the submission and makes the new hold job visible to squeue as running.
MOCK_SBATCH = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
Path(os.environ["TEST_SBATCH_LOG"]).write_text(json.dumps(sys.argv[1:]))
path = Path(os.environ["TEST_SLURM_JOBS"])
jobs = json.loads(path.read_text())
folder = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--chdir="))
jobs["7777"] = {"name": "agentrun-hold", "state": "RUNNING", "partition": "gpu", "cpus": 64, "workdir": folder}
path.write_text(json.dumps(jobs))
print("7777")
'''

MOCK_SCANCEL = r'''#!/usr/bin/env python3
import os, sys
with open(os.environ["TEST_SCANCEL_LOG"], "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\n")
'''

# squeue --steps: the steps in TEST_SLURM_STEPS ({"JOB.STEP": "name"}); anything else goes to the job mock.
MOCK_SQUEUE_STEPS = r'''#!/usr/bin/env python3
import json, os, sys
if "--steps" in sys.argv:
    assert "--user" in sys.argv
    job = sys.argv[sys.argv.index("--jobs") + 1]
    steps = json.loads(open(os.environ["TEST_SLURM_STEPS"]).read())
    for ident, name in steps.items():
        if ident.split(".", 1)[0] == job:
            print(f"{ident} {name}")
    sys.exit(0)
os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(sys.argv[0]), "squeue-jobs")] + sys.argv[1:])
'''


class HoldBase(OverlapBase):
    def setUp(self):
        super().setUp()
        for name, text in (("sinfo", MOCK_SINFO), ("sbatch", MOCK_SBATCH), ("scancel", MOCK_SCANCEL)):
            path = self.bin / name
            path.write_text(text)
            path.chmod(0o755)
        self.sbatch_log = self.root / "sbatch.json"
        self.scancel_log = self.root / "scancel.log"
        self.env.update(TEST_SBATCH_LOG=str(self.sbatch_log), TEST_SCANCEL_LOG=str(self.scancel_log))
        self.folder = self.root / "hold folder"
        for sub in ("queue", "started"):
            (self.folder / sub).mkdir(parents=True)

    def set_steps(self, steps):
        """Slurm's steps, for squeue --steps (hold cancel checks the step is the run's)."""
        if not (self.bin / "squeue-jobs").exists():
            (self.bin / "squeue").rename(self.bin / "squeue-jobs")
            (self.bin / "squeue").write_text(MOCK_SQUEUE_STEPS)
            (self.bin / "squeue").chmod(0o755)
        path = self.root / "steps.json"
        path.write_text(json.dumps(steps))
        self.env["TEST_SLURM_STEPS"] = str(path)

    def hold_job(self, state="RUNNING", **extra):
        self.set_jobs({HOLD: {"name": "agentrun-hold", "state": state, "partition": "gpu", "cpus": 8,
                              "workdir": str(self.folder), "tres": "AllocTRES=cpu=8,gres/gpu=2", **extra}})

    def make_run(self, name, agent="codex"):
        run = self.root / ".agent-runs" / name
        sessions.init(run, agent, str(self.second), "assist")
        (run / "live").mkdir(exist_ok=True)
        (run / "home").mkdir(exist_ok=True)
        return run

    def hold(self, *args, expected=0):
        result = subprocess.run(["python3", str(HELPER), *map(str, args)], capture_output=True, text=True,
                                env=self.env, cwd=self.root, timeout=20)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result


class HoldStartTests(HoldBase):
    def test_start_takes_the_whole_node_for_the_partition_limit_or_the_given_time(self):
        output = self.launcher("hold", "start", "--no-wait").stdout
        self.assertIn("確保ジョブを投入しました: job 7777（partition=gpu、CPU 64、メモリ全部、GPU 4、制限時間 7-00:00:00）",
                      output)
        args = json.loads(self.sbatch_log.read_text())
        folder = Path(next(a.split("=", 1)[1] for a in args if a.startswith("--chdir=")))
        self.assertEqual(folder.parent, self.root / ".agent-runs/.hold")
        script = (folder / "hold.sbatch").read_text()
        for line in ("#SBATCH --job-name=agentrun-hold", "#SBATCH --partition=gpu", "#SBATCH --cpus-per-task=64",
                     "#SBATCH --mem=0", "#SBATCH --exclusive", "#SBATCH --gres=gpu:4", "#SBATCH --time=7-00:00:00"):
            self.assertIn(line + "\n", script)
        self.assertIn(f"--output={folder}/hold.out", args)  # paths with spaces stay off #SBATCH lines
        self.assertIn(f"hold.py' dispatch '{folder}'", script)
        self.assertTrue((folder / "queue").is_dir())
        self.assertEqual(json.loads((folder / "hold.json").read_text())["job"], "7777")
        # One hold job per partition; another time limit for another partition.
        self.assertIn("パーティション gpu には確保ジョブがあります",
                      self.launcher("hold", "start", "--no-wait", expected=2).stderr)
        self.launcher("hold", "start", "--partition", "small", "--time", "1-00:00:00", "--no-wait")
        args = json.loads(self.sbatch_log.read_text())
        script = (Path(next(a.split("=", 1)[1] for a in args if a.startswith("--chdir="))) / "hold.sbatch").read_text()
        self.assertIn("#SBATCH --partition=small\n", script)
        self.assertIn("#SBATCH --time=1-00:00:00\n", script)

    def test_start_waits_until_the_job_runs(self):
        output = self.launcher("hold", "start").stdout
        self.assertIn("確保ジョブ 7777 が動き始めました", output)

    def test_status_and_stop_list_the_sessions_in_it(self):
        self.hold_job()
        run = self.make_run("20261126_100000_assist_codex")
        (run / "live/slurm_job_id.txt").write_text(HOLD + "\n")
        (run / "live/slurm_step_id.txt").write_text("3\n")
        output = self.launcher("hold", "status").stdout
        self.assertIn(f"job {HOLD}  partition=gpu  CPU 8 / GPU 2  経過 10:00 / 上限 2:00:00（残り 1:50:00）", output)
        self.assertIn(f"{run.name}  codex assist  対話  step 3", output)
        self.assertIn("--yes を付けてください", self.launcher("hold", "stop", expected=2).stderr)
        self.launcher("hold", "stop", "--yes")
        self.assertEqual(self.scancel_log.read_text(), f"{HOLD}\n")


class HoldLaunchTests(HoldBase):
    def test_interactive_sessions_join_the_hold_job_unless_no_hold(self):
        self.hold_job()
        rc, output = self.execute(["assist", "--repo", self.second, "--no-gh-broker"])
        self.assertEqual(rc, 0, output)
        self.assertIn(f"確保ジョブ {HOLD} に載せます", output)
        run = self.latest()
        self.assertEqual(json.loads((run / "srun-args.json").read_text())[:2], [f"--jobid={HOLD}", "--overlap"])
        self.assertIn("APPTAINERENV_AGENTRUN_SHARED_JOB=1", (run / "apptainer_exec.sh").read_text())
        self.assertIn('"${SLURM_STEP_ID:-}"', (run / "apptainer_exec.sh").read_text())
        output = self.launcher("dry-run", "assist", "--no-hold", "--repo", self.second).stdout
        self.assertIn("launch_method: srun --pty (interactive)", output)

    def test_a_hold_job_still_waiting_stops_an_interactive_launch(self):
        self.hold_job(state="PENDING")
        rc, output = self.execute(["assist", "--repo", self.second])
        self.assertEqual(rc, 2, output)
        self.assertIn("確保ジョブがまだ割り当て待ちです", output)
        self.assertFalse((self.root / ".agent-runs").exists())
        # A batch run may wait for it in its queue.
        output = self.launcher("dry-run", "assist", "--submit", "--repo", self.second, "task").stdout
        self.assertIn(f"launch_method: hold job {HOLD} (queued", output)

    def test_batch_runs_are_queued_in_the_hold_job(self):
        self.hold_job()
        result = self.launcher("assist", "--submit", "--repo", self.second, "--no-gh-broker", "task")
        pid = re.search(r"pid=(\d+)", result.stdout)
        if pid:
            self.addCleanup(lambda: os.kill(int(pid[1]), signal.SIGKILL) if Path(f"/proc/{pid[1]}").exists() else None)
        self.assertIn(f"確保ジョブ {HOLD} に投入しました", result.stdout)
        self.assertFalse(self.sbatch_log.exists())  # no job of its own
        run = self.latest()
        item = json.loads((self.folder / "queue" / f"{run.name}.json").read_text())
        self.assertEqual(item["run"], str(run))
        self.assertEqual((run / "live/hold_job.txt").read_text().strip(), HOLD)
        self.assertIn(f"hold_job: {HOLD}", (run / "capsule.yaml").read_text())
        control = next((self.root / "central-history/jobs").glob("*.json"))
        self.assertEqual((json.loads(control.read_text())["job_ref"], json.loads(control.read_text())["hold"]),
                         (HOLD, True))
        # --overlap with --submit names a hold job explicitly; any other job is refused.
        self.set_jobs({JOB: {}})
        self.assertIn("確保ジョブ（agentrun hold）だけ",
                      self.launcher("assist", "--submit", "--overlap", JOB, "task", expected=2).stderr)

    def test_cancel_takes_a_queued_run_back_or_stops_one_step(self):
        self.hold_job()
        queued = self.make_run("20261126_110000_assist_codex")
        (queued / "live/hold_job.txt").write_text(HOLD + "\n")
        (self.folder / "queue" / f"{queued.name}.json").write_text(json.dumps({"run": str(queued)}))
        self.assertIn("開始前に取り消しました", self.launcher("hold", "cancel", queued.name).stdout)
        self.assertFalse((self.folder / "queue" / f"{queued.name}.json").exists())
        self.assertTrue((queued / "live/session_finished.txt").is_file())
        self.assertEqual(json.loads((queued / "live/status.json").read_text())["status"], "cancelled")
        running = self.make_run("20261126_120000_assist_claude", "claude")
        (running / "live/slurm_job_id.txt").write_text(HOLD + "\n")
        (running / "live/slurm_step_id.txt").write_text("5\n")
        self.set_steps({f"{HOLD}.5": f"agentrun-{running.name}"})  # v1.0.1: the step must be the run's in Slurm
        self.assertIn("確保ジョブとほかのセッションはそのまま", self.launcher("hold", "cancel", str(running)).stdout)
        self.assertEqual(self.scancel_log.read_text(), f"{HOLD}.5\n")


class HoldDispatchTests(HoldBase):
    def test_the_hold_job_starts_each_queued_run_as_a_step(self):
        steps = self.root / "steps.log"
        (self.bin / "srun").write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{steps}'\n")
        updates = self.root / "scontrol.log"
        (self.bin / "scontrol").write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{updates}'\n")
        (self.bin / "scontrol").chmod(0o755)
        run = self.root / "run"
        (run / "live").mkdir(parents=True)
        (run / "submit.sbatch").write_text("#!/bin/sh\n")
        (self.folder / "queue/run.json").write_text(json.dumps({"run": str(run)}))
        env = dict(self.env, SLURM_CPUS_PER_TASK="8", SLURM_JOB_ID=HOLD)
        process = subprocess.Popen(["python3", str(HELPER), "dispatch", str(self.folder)], env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            deadline = time.monotonic() + 15
            while not steps.exists() and time.monotonic() < deadline:
                time.sleep(0.1)
        finally:
            process.send_signal(signal.SIGTERM)
            output = process.communicate(timeout=10)[0]
        self.assertTrue(steps.exists(), output)
        line = steps.read_text().splitlines()[0]
        for part in ("--overlap", "--nodes=1", "--ntasks=1", "--cpus-per-task=8", f"--output={run}/live/slurm.out",
                     f"--error={run}/live/slurm.err", f"bash {run}/submit.sbatch"):
            self.assertIn(part, line)
        self.assertTrue((self.folder / "started/run.json").is_file())
        self.assertIn("開始: run", output)
        # The dispatcher also keeps the hold job's comment listing its sessions.
        self.assertIn(f"JobId={HOLD} Comment=agentrun sessions 0: none", updates.read_text())
        # ... and notes them for `hold resume` after the job ends.
        self.assertEqual(json.loads((self.folder / "sessions.json").read_text())["runs"], [])

    def test_the_comment_names_each_session_in_ascii_and_stays_short(self):
        import hold
        interactive = self.make_run("20261130_100000_assist_codex", agent="codex")
        batch = self.make_run("20261130_100100_experiment_claude", agent="claude")
        (batch / "live/hold_job.txt").write_text(HOLD + "\n")
        repo = Path(sessions.manifest(interactive)["repo"]).name
        text = hold.comment_text([interactive, batch])
        self.assertTrue(text.startswith("agentrun sessions 2: "), text)
        self.assertIn("(codex,interactive)", text)
        self.assertIn("(claude,batch)", text)
        self.assertTrue(text.isascii(), text)
        self.assertNotIn(" ", text.split(": ", 1)[1].split(" ")[0], text)  # names with spaces are one item
        self.assertIn(repo.replace(" ", "_").split("_")[0], text)
        self.assertLessEqual(len(hold.comment_text([interactive] * 40)), hold.COMMENT_LIMIT)

    def test_a_slow_or_missing_scontrol_never_stops_the_dispatcher(self):
        import hold
        self.make_run("20261130_100000_assist_codex", agent="codex")
        for error in (subprocess.TimeoutExpired(["scontrol"], 10), FileNotFoundError("scontrol")):
            with mock.patch.object(hold.subprocess, "run", side_effect=error):
                self.assertEqual(hold.show_sessions(HOLD, "before", self.root / ".agent-runs"), "before")

    def test_history_of_a_run_in_a_hold_job_is_saved_when_its_step_ends(self):
        run = self.make_run("held-run")
        (run / "live/session_finished.txt").write_text("done\n")
        # The hold job keeps running; the run's own end marker is enough.
        with mock.patch.dict(os.environ, AGENTRUN_HISTORY_DIR=self.env["AGENTRUN_HISTORY_DIR"]), \
                mock.patch.object(history, "query_active", return_value=True), \
                mock.patch.object(history, "archive", return_value={"status": "ok"}) as archive:
            control = history.control_path(run.parent, "held-run")
            control.write_text(json.dumps({"run_id": "held-run", "job_ref": HOLD, "hold": True,
                                           "origin_host": history.socket.gethostname(), "status": "watching"}))
            history.watch(run.parent, "held-run", poll_interval=0.01)
        archive.assert_called_once()
        self.assertEqual(json.loads(control.read_text())["status"], "archived")


class HoldResumeTests(HoldBase):
    """After a hold job ended: which sessions it cut off, and their tmux windows."""

    def ended_hold(self):
        folder = self.root / ".agent-runs/.hold/20261130_090000"
        for sub in ("queue", "started", "members"):
            (folder / sub).mkdir(parents=True)
        (folder / "hold.json").write_text(json.dumps({"job": "6001", "partition": "gpu", "time": "1-00:00:00",
                                                       "submitted_at": time.time() - 3600}))
        # v1.0.0 notes every hold folder it makes; v1.0.1 resumes only from folders agentrun noted.
        known = Path(self.env["HOME"]) / ".agentrun/hold-folders.txt"
        known.parent.mkdir(parents=True, exist_ok=True)
        with known.open("a") as stream:
            stream.write(f"{folder.resolve()}\n")
        return folder

    def session(self, folder, name, agent="codex", exit_code="", ended=None, batch=False, repo=None, step="3"):
        run = self.root / ".agent-runs" / name
        sessions.init(run, agent, str(repo or self.second), "assist")
        (run / "live").mkdir(exist_ok=True)
        (run / "live/slurm_step_id.txt").write_text(step + "\n")
        (run / "live/exit_code.txt").write_text(f"{exit_code}\n" if exit_code != "" else "")
        if ended is not None:
            os.utime(run / "live/exit_code.txt", (ended, ended))
        if batch:
            (run / "live/hold_job.txt").write_text("6001\n")
            (folder / "started" / f"{name}.json").write_text(json.dumps({"run": str(run)}))
        else:
            (folder / "members" / name).write_text(str(run) + "\n")
        return run

    def snapshot(self, folder, runs, at):
        (folder / "sessions.json").write_text(json.dumps({"at": at, "runs": [str(r) for r in runs]}))
        os.utime(folder / "sessions.json", (at, at))

    def test_only_the_interactive_sessions_the_job_cut_off_are_resumed(self):
        import hold
        folder = self.ended_hold()
        at = time.time() - 600
        other = self.root / "other repo"
        other.mkdir()
        cut = self.session(folder, "20261130_090100_assist_codex_a", exit_code=143, ended=at + 20)
        late = self.session(folder, "20261130_095500_assist_claude_b", agent="claude", repo=other,
                            exit_code=1, ended=at + 25)  # joined after the last note, ended with the job
        self.session(folder, "20261130_090200_assist_codex_c", exit_code=0, ended=at + 10)  # /exit
        early = self.session(folder, "20261130_090300_assist_codex_d", exit_code=143, ended=at - 900)  # hold cancel
        self.session(folder, "20261130_090350_assist_codex_n", ended=at + 20, step="")  # never started
        again = self.session(folder, "20261130_090400_assist_codex_e", exit_code=143, ended=at + 20)
        newer = self.root / ".agent-runs/20261130_120000_resume-assist_codex_f"
        sessions.init(newer, "codex", str(self.second), "assist")
        data = sessions.manifest(newer)
        data["session_key"] = sessions.manifest(again)["session_key"]  # resumed by hand since
        sessions.save(newer, data)
        batch = self.session(folder, "20261130_090500_experiment_codex_g", exit_code=143, ended=at + 20, batch=True)
        self.snapshot(folder, [cut, again, batch], at)
        (self.root / ".agent-runs/latest").symlink_to(cut.name)  # the link is not a newer run
        interactive, batched = hold.stranded(folder)
        self.assertEqual(sorted(r.name for r in interactive), [cut.name, late.name])
        self.assertEqual([r.name for r in batched], [batch.name])
        self.assertEqual(hold.window_names([cut, late, cut]),
                         ["second repo·codex", "other repo·claude", "second repo·codex-2"])
        # Once resumed by `hold resume`, never again.
        (folder / "resumed.json").write_text(json.dumps({"runs": [str(cut.resolve())]}))
        self.assertEqual([r.name for r in hold.stranded(folder)[0]], [late.name])
        # A hold job from before sessions.json: every session that joined it and did not end with 0.
        (folder / "sessions.json").unlink()
        self.assertIn(early, hold.stranded(folder)[0])

    def test_the_last_ended_hold_job_with_sessions_is_found_from_anywhere(self):
        import hold
        folder = self.ended_hold()
        self.session(folder, "20261130_090100_assist_codex_a", exit_code=143)
        empty = self.root / ".agent-runs/.hold/20261130_100000"  # cancelled while it waited
        empty.mkdir()
        (empty / "hold.json").write_text(json.dumps({"job": "6002", "partition": "gpu", "submitted_at": time.time()}))
        with mock.patch.dict(os.environ, self.env):
            os.chdir(self.root)
            self.addCleanup(os.chdir, Path(__file__).parent)
            self.hold_job()  # 7001 still runs: not a candidate
            self.assertEqual(hold.last_ended()[0], folder.resolve())
            self.assertEqual(hold.last_ended("6001")[0], folder.resolve())
            with self.assertRaises(ValueError):
                hold.last_ended("7001")

    @unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
    def test_a_new_hold_job_like_the_old_one_and_one_tmux_window_per_session(self):
        import hold
        folder = self.ended_hold()
        cut = self.session(folder, "20261130_090100_assist_codex_a", exit_code=143)
        other = self.root / "other repo"
        other.mkdir()
        late = self.session(folder, "20261130_090200_assist_claude_b", agent="claude", repo=other)
        # A stand-in for agentrun that records what each window ran.
        fake = self.root / "fake-root"
        launcher = fake / "runtime/agentrun/agentrun"
        launcher.parent.mkdir(parents=True)
        record = self.root / "windows.log"
        launcher.write_text("#!/bin/bash\nprintf '%s|%s|%s|%s|%s|%s\\n' \"$PWD\" \"$*\" \"${_AGENTRUN_RESUME_CONFIRMED:-}\" "
                            "\"${AGENTRUN_MARK:-}\" \"${SLURM_JOB_ID:-none}\" \"${_AGENTRUN_IN_WINDOW:-}\" >> " + shlex.quote(str(record)) + "\n")
        launcher.chmod(0o755)
        sockets = self.root / "tmux"
        sockets.mkdir()
        # The tmux server starts inside an old allocation; the windows must not keep its job.
        server_env = dict(self.env, TMUX_TMPDIR=str(sockets), SHELL="/bin/sh", SLURM_JOB_ID="1234")
        server_env.pop("TMUX", None)
        # In the test's folder: the session's login shell runs the system profile, which may write files there
        # (Ubuntu's update-motd.sh runs `touch $HOME/...` unquoted; .hushlogin makes it skip).
        (Path(self.env["HOME"]) / ".hushlogin").touch()
        subprocess.run(["tmux", "new-session", "-d", "-s", "mine", "-c", str(self.root)], env=server_env, check=True,
                       cwd=self.root)
        self.addCleanup(subprocess.run, ["tmux", "kill-server"], env=server_env, capture_output=True)
        env = dict(server_env, AGENTRUN_MARK="kept")
        env.pop("SLURM_JOB_ID")
        self.set_jobs({})
        output = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(hold, "ROOT", fake), \
                contextlib.redirect_stdout(output):
            os.chdir(self.root)
            self.addCleanup(os.chdir, Path(__file__).parent)
            self.assertEqual(hold.resume_all(yes=True, attach=False), 0)
            # A second run finds nothing left: both were handed to windows.
            self.assertEqual(hold.resume_all(yes=True, attach=False), 0)
        text = output.getvalue()
        self.assertIn("途中で切れた対話セッション 2 件", text)
        self.assertIn("tmux のセッション agentrun に 2 個の窓を作りました", text)
        self.assertIn("tmux attach -t agentrun", text)
        self.assertIn("再開する対話セッションはありません", text)
        # The new hold job is like the old one, in the same place.
        args = json.loads(self.sbatch_log.read_text())
        new_folder = Path(next(a.split("=", 1)[1] for a in args if a.startswith("--chdir=")))
        self.assertEqual(new_folder.parent, folder.parent)
        self.assertIn("#SBATCH --time=1-00:00:00\n", (new_folder / "hold.sbatch").read_text())
        self.assertIn(str(new_folder.resolve()), (Path(self.env["HOME"]) / ".agentrun/hold-folders.txt").read_text())
        # v1.0.2: in agentrun's tmux session, after its shell window (where commands typed open windows).
        windows = subprocess.run(["tmux", "list-windows", "-t", "=agentrun", "-F", "#{window_name}"],
                                 env=env, capture_output=True, text=True).stdout.splitlines()
        self.assertEqual(windows, ["shell", "second repo·codex", "other repo·claude"])
        deadline = time.time() + 15
        while time.time() < deadline and len(record.read_text().splitlines() if record.exists() else []) < 2:
            time.sleep(0.2)
        lines = sorted(record.read_text().splitlines())
        # Each window resumes in itself (_AGENTRUN_IN_WINDOW), not in yet another window.
        self.assertEqual(lines, sorted([f"{self.root}|resume {cut.name} --overlap 7777|1|kept|none|1",
                                        f"{self.root}|resume {late.name} --overlap 7777|1|kept|none|1"]))
        # When the session ends, the window waits for Enter and closes.
        pane = subprocess.run(["tmux", "capture-pane", "-p", "-t", "=agentrun:second repo·codex"], env=env,
                              capture_output=True, text=True).stdout
        self.assertIn("この窓のセッションは終わりました（exit=0）。Enter で窓を閉じます。", pane)
        subprocess.run(["tmux", "send-keys", "-t", "=agentrun:second repo·codex", "Enter"], env=env, check=True)
        deadline = time.time() + 10
        while time.time() < deadline and "second repo·codex" in subprocess.run(
                ["tmux", "list-windows", "-t", "=agentrun", "-F", "#{window_name}"], env=env, capture_output=True,
                text=True).stdout:
            time.sleep(0.2)
        self.assertNotIn("second repo·codex", subprocess.run(
            ["tmux", "list-windows", "-t", "=agentrun", "-F", "#{window_name}"], env=env, capture_output=True,
            text=True).stdout)


class HoldWizardTests(HoldBase):
    STUB = 'source "$1"; command_prepare() { printf "PREPARE_ARGS=%s\\n" "$*"; }; command_wizard'

    def wizard(self, answers):
        return self.execute([], ["1", *answers], command=["bash", "-c", self.STUB, "bash", str(LAUNCHER)])

    def test_a_hold_job_is_the_default_place(self):
        self.hold_job()
        # mode, agent, interactive, where=Enter (the hold job), repo, binds, fuse, secrets, goal, save, name, launch
        rc, output = self.wizard(["1", "1", "1", "n", "", str(self.second), "n", "n", "n", "", "", "", "y"])
        self.assertEqual(rc, 0, output)
        self.assertIn(f"確保ジョブに載せる: job {HOLD}", output)
        line = next(l for l in output.replace("\r", "").splitlines() if l.startswith("PREPARE_ARGS="))
        self.assertIn(f"--overlap {HOLD}", line)
        self.assertNotIn("メモリ（例", output)

    def test_a_new_hold_job_is_made_at_launch(self):
        # mode, agent, interactive, where=new hold job, partition (default), time (partition limit),
        # repo, binds, fuse, secrets, goal, save, name, launch
        rc, output = self.wizard(["1", "1", "1", "n", "2", "", "", str(self.second), "n", "n", "n", "", "", "", "y"])
        self.assertEqual(rc, 0, output)
        self.assertIn("partition gpu のノード node01 を確保します: CPU 64 / メモリ 512000MB（全部）/ GPU 4", output)
        self.assertIn("agentrun hold start --partition gpu", output)
        self.assertIn("確保ジョブ 7777 が動き始めました", output)
        line = next(l for l in output.replace("\r", "").splitlines() if l.startswith("PREPARE_ARGS="))
        self.assertIn("--overlap 7777", line)


if __name__ == "__main__":
    unittest.main()
