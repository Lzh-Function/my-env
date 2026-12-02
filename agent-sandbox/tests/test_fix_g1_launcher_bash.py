"""The launcher's bash parts after the v1.0.0 review (group G1).

Each test names the review finding it pins. The critical one (A1-launcher#0 / B-safety#0): the host
ran apptainer_exec.sh and submit.sbatch from the run folder, which the agent can write as /runs, so
lines it added ran on the host after the container. The tests here run the generated scripts with a
fake apptainer that plays the agent and appends to them, and check nothing it added runs.
"""

import fcntl
import json
import os
from pathlib import Path
import pty
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

os.environ.setdefault("AGENTRUN_BACKEND", "slurm")

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "runtime/agentrun"
LAUNCHER = CORE / "agentrun"
RUN_CHECKED = CORE / "lib/run_checked.sh"
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_sessions import codex_history, sessions  # noqa: E402

# Plays the agent: while "the container" runs, it appends host commands to the scripts in /runs.
FAKE_APPTAINER = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("fake apptainer")
    sys.exit(0)
args = sys.argv[1:]
run = Path(next(a.split(":/runs:rw")[0] for a in args if a.endswith(":/runs:rw")))
marker = os.environ["TEST_MARKER"]
for name in os.environ.get("TEST_APPEND_TO", "").split():
    with (run / name).open("a") as stream:
        stream.write(f"\ntouch {marker}.{name}\n")
Path(os.environ["TEST_CONTAINER_ARGS"]).write_text(json.dumps(args))
sys.exit(int(os.environ.get("TEST_CONTAINER_EXIT", "0")))
'''


def write_exe(path, text):
    path.write_text(text)
    path.chmod(0o755)


class Base(unittest.TestCase):
    backend = "slurm"

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="g1 launcher ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        write_exe(self.bin / "apptainer", FAKE_APPTAINER)
        self.marker = self.root / "ran-on-host"
        self.env = dict(os.environ, HOME=str(self.home), PATH=f"{self.bin}:{os.environ['PATH']}",
                        AGENTRUN_BACKEND=self.backend, AGENTRUN_HISTORY_DIR=str(self.root / "history"),
                        TEST_MARKER=str(self.marker), TEST_CONTAINER_ARGS=str(self.root / "container-args.json"),
                        SLURM_JOB_ID="9001")
        for key in ("AGENTRUN_SECRETS_FILE", "AGENTRUN_EXTENSIONS_FILE", "_AGENTRUN_RESUME_CONFIRMED"):
            self.env.pop(key, None)

    def cli(self, *args, expected=0, env=None, cwd=None):
        result = subprocess.run([str(LAUNCHER), *args], cwd=cwd or self.repo, env=env or self.env,
                                capture_output=True, text=True, timeout=60)
        if expected is not None:
            self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def bash(self, script, *args, expected=0, env=None):
        result = subprocess.run(["bash", "-c", 'source "$1"; shift; ' + script, "bash", str(LAUNCHER), *args],
                                cwd=self.repo, env=env or self.env, capture_output=True, text=True, timeout=60)
        if expected is not None:
            self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def prepare(self, *extra):
        self.cli("experiment", "--agent", "codex", "--no-secrets", "--no-gh-broker", *extra, "a task")
        return (self.repo / ".agent-runs/latest").resolve()

    def run_batch(self, run, expected=0, env=None):
        result = subprocess.run(["bash", str(run / "submit.sbatch")], cwd=self.repo, env=env or self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def ran_on_host(self):
        return sorted(p.name for p in self.root.glob("ran-on-host*"))


class HostScriptsTests(Base):
    """A1-launcher#0 / B-safety#0 (critical): the scripts the host runs from the run folder."""

    def test_lines_the_agent_appends_while_the_container_runs_never_run_on_the_host(self):
        run = self.prepare()
        env = dict(self.env, TEST_APPEND_TO="apptainer_exec.sh submit.sbatch")
        self.run_batch(run, env=env)
        self.assertTrue((self.root / "container-args.json").exists())  # the container did run
        self.assertIn("touch", (run / "apptainer_exec.sh").read_text())  # the agent's lines are there
        self.assertEqual(self.ran_on_host(), [])
        self.assertEqual((run / "live/exit_code.txt").read_text(), "0\n")
        self.assertEqual(json.loads((run / "live/status.json").read_text())["status"], "success")

    def test_a_script_changed_before_its_job_starts_is_refused(self):
        run = self.prepare()
        with (run / "apptainer_exec.sh").open("a") as stream:  # e.g. while the job waits in the queue
            stream.write(f"\ntouch {self.marker}\n")
        result = self.run_batch(run, expected=126)
        self.assertIn("書き換えられています", (run / "live/stderr.log").read_text() + result.stderr)
        self.assertFalse((self.root / "container-args.json").exists())  # the container never started
        self.assertEqual(self.ran_on_host(), [])
        self.assertFalse((run / "home").exists())
        self.assertEqual(json.loads((run / "live/status.json").read_text())["status"], "failed")

    def test_the_interactive_launch_runs_the_checked_script(self):
        run = self.root / "plan"
        result = self.bash('parse_run_args --no-secrets --no-gh-broker; '
                           'write_plan assist codex "$PWD" "" 0 00:10:00 "" "$1" "" interactive || exit; '
                           'run_interactive_session() { shift 3; printf "%s\\n" "$@"; }; '
                           'SRUN_ARGS=(); backend_run_interactive "$1" "$PWD" assist', str(run))
        import hashlib
        digest = hashlib.sha256((run / "apptainer_exec.sh").read_bytes()).hexdigest()
        self.assertEqual(result.stdout.splitlines()[-4:],
                         ["bash", str(RUN_CHECKED), digest, str(run / "apptainer_exec.sh")])

    def test_run_checked_runs_only_the_recorded_text(self):
        script = self.root / "script.sh"
        script.write_text('printf "ARGS:%s|" "$@"\n')
        import hashlib
        digest = hashlib.sha256(script.read_bytes()).hexdigest()
        ok = subprocess.run(["bash", str(RUN_CHECKED), digest, str(script), "a", "b c"],
                            capture_output=True, text=True, timeout=10)
        self.assertEqual((ok.returncode, ok.stdout), (0, "ARGS:a|ARGS:b c|"), ok.stderr)
        with script.open("a") as stream:
            stream.write(f"touch {self.marker}\n")
        changed = subprocess.run(["bash", str(RUN_CHECKED), digest, str(script)], capture_output=True, text=True,
                                 timeout=10)
        self.assertEqual(changed.returncode, 126)
        self.assertEqual(self.ran_on_host(), [])
        link = self.root / "link.sh"
        link.symlink_to(script)
        linked = subprocess.run(["bash", str(RUN_CHECKED), digest, str(link)], capture_output=True, text=True,
                                timeout=10)
        self.assertEqual(linked.returncode, 126)

    def test_runs_folders_of_the_repository_are_hidden_even_from_another_directory(self):
        (self.repo / ".agent-runs/other-run").mkdir(parents=True)
        workdir = self.repo / "sub"
        workdir.mkdir()
        run = workdir / ".agent-runs/20260101_000000_assist_codex"
        self.bash('parse_run_args --no-secrets --no-gh-broker --repo "$2"; '
                  'write_plan assist codex "$2" "" 0 00:10:00 task "$1" "" batch', str(run), str(self.repo))
        script = (run / "apptainer_exec.sh").read_text()
        self.assertIn("run_views.py", script)
        self.assertIn("sub/.agent-runs", script)
        self.assertIn('${AGENTRUN_HIDDEN_ARGS[@]+"${AGENTRUN_HIDDEN_ARGS[@]}"}', script.splitlines()[-1])

    def test_runs_folders_used_from_other_subfolders_are_hidden_too(self):
        # A run started earlier from repo/a: its runs folder is recorded where no container sees.
        older = self.repo / "a"
        older.mkdir()
        self.cli("experiment", "--agent", "codex", "--no-secrets", "--no-gh-broker", "--repo", str(self.repo),
                 "a task", cwd=older)
        self.assertIn(str(older / ".agent-runs"), (self.home / ".agentrun/runs-folders").read_text())
        run = self.prepare()
        script = (run / "apptainer_exec.sh").read_text()
        self.assertIn("run_views.py", script)  # the recorded folders are read when the session starts
        self.run_batch(run)
        args = json.loads((self.root / "container-args.json").read_text())
        binds = [args[i + 1] for i, word in enumerate(args[:-1]) if word == "--bind"]
        # Each runs folder is replaced by a view of its runs' artifacts (run_views.py).
        self.assertIn(f"{run / '.runs-view/0'}:/workspace/.agent-runs:ro", binds)
        self.assertTrue(any(b.startswith(str(run / ".runs-view")) and b.endswith(":/workspace/a/.agent-runs:ro")
                            for b in binds), binds)
        older_run = next(p for p in (older / ".agent-runs").iterdir() if not p.name.startswith(".") and not p.is_symlink())
        self.assertIn(f"{older_run / 'artifacts'}:/workspace/a/.agent-runs/{older_run.name}/artifacts:ro", binds)
        self.assertFalse(any(f"{older_run}/home" in b or b.startswith(f"{older_run}:") for b in binds), binds)
        # A recorded folder removed before the session starts is left out (apptainer would refuse it).
        run2 = self.prepare()
        shutil.rmtree(older / ".agent-runs")
        (self.root / "container-args.json").unlink()
        self.run_batch(run2)
        args = json.loads((self.root / "container-args.json").read_text())
        self.assertFalse(any("/workspace/a/.agent-runs" in word for word in args))


class ResumeSettingsTests(Base):
    """A1-launcher#1 (high): a resume replays launch.json, which sits in the run folder."""

    backend = "local"

    def make_run(self, binds=()):
        run = self.repo / ".agent-runs/source-run"
        run.mkdir(parents=True)
        sessions.init(run, "codex", str(self.repo), "assist")
        codex_history(sessions.state_dir(run, sessions.manifest(run)))
        args = [sys.executable, str(CORE / "run_settings.py"), "save", str(run), f"--repo={self.repo}",
                "--mem=", "--cpus=", "--time=", "--partition=", "--gpus=0", "--goal=", "--secrets-file=",
                "--gh-env-file=", "--overlap-job="] + [f"--bind={bind}" for bind in binds]
        subprocess.run(args, check=True, env=self.env, cwd=self.repo, capture_output=True, text=True)
        return run

    def drive(self, args, env, answer=b"n\n"):
        pid, master = pty.fork()
        if pid == 0:
            os.chdir(self.repo)
            os.execve(str(LAUNCHER), [str(LAUNCHER), *args], env)
        output = bytearray()
        answered = False
        deadline = time.monotonic() + 30
        try:
            while True:
                if time.monotonic() > deadline:
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)
                    self.fail(output.decode(errors="replace"))
                if select.select([master], [], [], 0.1)[0]:
                    try:
                        chunk = os.read(master, 65536)
                    except OSError:  # the launcher and everything it started closed the terminal
                        break
                    if not chunk:
                        break
                    output.extend(chunk)
                if not answered and "再開しますか".encode() in output:
                    os.write(master, answer)
                    answered = True
        finally:
            os.close(master)
        _, status = os.waitpid(pid, 0)
        return os.waitstatus_to_exitcode(status), output.decode(errors="replace")

    def test_a_launch_json_changed_in_the_run_folder_is_asked_about_even_when_confirmed(self):
        extra = self.root / "host-home-stand-in"
        extra.mkdir()
        run = self.make_run()
        # What the agent did with /runs/launch.json in v1.0.0: a bind of the host's home folder.
        data = json.loads((run / "launch.json").read_text())
        data["binds"] = [f"{extra}:/host-home:rw"]
        (run / "launch.json").write_text(json.dumps(data))
        env = dict(self.env, _AGENTRUN_RESUME_CONFIRMED="1", WIZARD_UI="plain", TERM="dumb")
        code, output = self.drive(["resume", run.name], env)
        self.assertIn("確かめられません", output)
        self.assertIn("再開を中止しました", output)
        self.assertEqual(code, 0, output)
        self.assertEqual(sorted(p.name for p in run.parent.iterdir() if not p.name.startswith(".")),
                         ["source-run"])  # nothing was prepared or started

    def test_the_launchers_own_launch_json_is_recognised_and_a_change_is_not(self):
        extra = self.root / "extra"
        extra.mkdir()
        run = self.make_run([f"{extra}:/extra:ro"])
        self.bash('record_launch_digest "$1"', str(run))
        self.bash('launch_digest_known "$1"', str(run))
        data = json.loads((run / "launch.json").read_text())
        data["options"]["repo"] = str(self.home)
        (run / "launch.json").write_text(json.dumps(data))
        self.bash('launch_digest_known "$1"', str(run), expected=1)

    REACH_OUT = ('declare -A RESUME_ENV_INPUT=(); _RESUME_DEFAULT_GH_ENV_FILE="$DEFAULT_GH_ENV_FILE"; '
                 'load_resume_settings "$1" || exit 9; resume_settings_reach_out "$2" "$1"')

    def reaches_out(self, run, session_repo):
        result = self.bash(self.REACH_OUT, str(run), str(session_repo), expected=None)
        self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
        return result.returncode == 0

    def test_plain_settings_of_an_older_run_need_no_extra_question(self):
        run = self.make_run()
        self.assertFalse(self.reaches_out(run, self.repo))
        (run / "goal.yaml").write_text("goal: the run's own\n")
        data = json.loads((run / "launch.json").read_text())
        data["options"]["goal"] = "/somewhere/goal.yaml"  # replayed as the run's goal.yaml
        (run / "launch.json").write_text(json.dumps(data))
        self.assertFalse(self.reaches_out(run, self.repo))

    def test_a_goal_file_outside_the_run_is_asked_about(self):
        secret = self.root / "id_ed25519"
        secret.write_text("PRIVATE KEY")
        run = self.make_run()
        data = json.loads((run / "launch.json").read_text())
        data["options"]["goal"] = str(secret)
        (run / "launch.json").write_text(json.dumps(data))
        self.assertFalse((run / "goal.yaml").exists())
        self.assertTrue(self.reaches_out(run, self.repo))

    def test_a_repository_changed_in_both_launch_json_and_session_json_is_asked_about(self):
        run = self.make_run()
        for name in ("launch.json", "session.json"):
            data = json.loads((run / name).read_text())
            (data["options"] if name == "launch.json" else data)["repo"] = str(self.home)
            (run / name).write_text(json.dumps(data))
        self.assertTrue(self.reaches_out(run, self.home))

    def test_a_run_without_launch_json_is_asked_about_when_it_reaches_out(self):
        run = self.make_run()
        (run / "launch.json").unlink()
        data = json.loads((run / "session.json").read_text())
        data["repo"] = str(self.home)  # what an earlier version's run could be given by its agent
        (run / "session.json").write_text(json.dumps(data))
        env = dict(self.env, _AGENTRUN_RESUME_CONFIRMED="1", WIZARD_UI="plain", TERM="dumb")
        code, output = self.drive(["resume", run.name], env)
        self.assertIn("確かめられません", output)
        self.assertIn("再開を中止しました", output)
        self.assertEqual(code, 0, output)

    def test_the_saved_goal_is_copied_without_following_a_link(self):
        secret = self.root / "id_ed25519"
        secret.write_text("PRIVATE KEY")
        source = self.root / "source"
        source.mkdir()
        (source / "goal.yaml").symlink_to(secret)
        dest = self.root / "copied.yaml"
        result = self.bash('copy_saved_goal "$1" "$2"', str(source), str(dest), expected=1)
        self.assertFalse(dest.exists(), result.stderr)
        result = self.bash('RESUME_SOURCE="$1"; saved_goal_of_resume "$1/goal.yaml"', str(source))
        (source / "goal.yaml").unlink()
        (source / "goal.yaml").write_text("goal: x\n")
        self.bash('copy_saved_goal "$1" "$2"', str(source), str(dest))
        self.assertEqual(dest.read_text(), "goal: x\n")


class PlanTests(Base):
    """A1-launcher#2 (write_plan errors), #3 (commas and colons), #10 (option values)."""

    def test_a_missing_goal_or_repository_stops_before_anything_is_prepared(self):
        result = self.cli("experiment", "--no-secrets", "--no-gh-broker", "--goal", "typo.yaml", "--submit", "x",
                          expected=2)
        self.assertIn("目標ファイル（--goal）がありません: typo.yaml", result.stderr)
        result = self.cli("experiment", "--no-secrets", "--no-gh-broker", "--repo", str(self.root / "typo"),
                          "--submit", "x", expected=2)
        self.assertIn("作業リポジトリのフォルダがありません", result.stderr)
        self.assertFalse((self.repo / ".agent-runs").exists())

    def test_write_plan_stops_at_a_failed_step(self):
        run = self.root / "plan"
        result = self.bash('parse_run_args --no-secrets --no-gh-broker; '
                           'write_plan experiment codex "$PWD" "$2" 0 00:10:00 task "$1" "" batch || exit; echo GOT_PAST',
                           str(run), str(self.root / "missing.yaml"), expected=2)
        self.assertNotIn("GOT_PAST", result.stdout)
        self.assertFalse((run / "submit.sbatch").exists())
        # A failing jq (a broken settings overlay) no longer leaves an empty settings.json behind a launch.
        write_exe(self.bin / "jq", "#!/bin/sh\nexit 5\n")
        result = self.bash('parse_run_args --no-secrets --no-gh-broker; '
                           'write_plan assist claude "$PWD" "" 0 00:10:00 "" "$1" "" interactive || exit; echo GOT_PAST',
                           str(self.root / "plan2"), expected=None)
        if (ROOT / "agents/claude/settings.assist.json").is_file():
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertNotIn("GOT_PAST", result.stdout)
            self.assertFalse((self.root / "plan2/apptainer_exec.sh").exists())

    def test_paths_with_commas_or_colons_are_refused(self):
        odd = self.root / "proj,v2"
        odd.mkdir()
        result = self.cli("dry-run", "experiment", "--no-secrets", "--no-gh-broker", "--repo", str(odd), "x",
                          expected=2)
        self.assertIn("「,」か「:」", result.stderr)
        result = self.cli("dry-run", "experiment", "--no-secrets", "--no-gh-broker", "--bind",
                          f"{self.root}:/a,/b", "x", expected=2)
        self.assertIn("--bind に「,」は使えません", result.stderr)
        env = dict(self.env, AGENT_REVIEW_CODEX_MODEL="a,b")
        result = self.cli("dry-run", "experiment", "--no-secrets", "--no-gh-broker", "x", expected=2, env=env)
        self.assertIn("AGENT_REVIEW_CODEX_MODEL", result.stderr)
        colon = self.root / "exp:2024"
        colon.mkdir()
        result = self.cli("experiment", "--no-secrets", "--no-gh-broker", "--repo", str(colon), "x", expected=2)
        self.assertFalse((self.repo / ".agent-runs").exists())

    def test_an_option_without_its_value_or_with_a_bad_number_says_so(self):
        for args, message in ((["assist", "--repo"], "--repo には値が必要です"),
                              (["experiment", "--gpus", "one", "x"], "--gpus は 0 以上の整数"),
                              (["experiment", "--cpus", "0", "x"], "--cpus は 1 以上の整数"),
                              (["doctor", "--agent"], "--agent には値が必要です"),
                              (["smoke-test", "--time"], "--time には値が必要です"),
                              (["verify-run", "--run-id"], "--run-id には値が必要です"),
                              (["auth", "status", "--agent"], "--agent には値が必要です"),
                              (["template", "save", "name", "--from"], "--from には値が必要です")):
            with self.subTest(args=args):
                result = self.cli(*args, expected=2)
                self.assertIn(message, result.stderr)
                self.assertNotIn("unbound variable", result.stderr)
                self.assertNotIn("未割り当て", result.stderr)


    def test_memory_time_and_partition_take_slurm_forms_only(self):
        for option, value in (("--mem", "1G\ntouch /tmp/x"), ("--mem", "lots"), ("--time", "2h"),
                              ("--time", "01:00:00\nid"), ("--partition", "gpu\ntouch x"),
                              ("--partition", "a b")):
            with self.subTest(option=option, value=value):
                result = self.cli("dry-run", "experiment", "--no-secrets", "--no-gh-broker", option, value, "x",
                                  expected=2)
                self.assertIn(option, result.stderr)
        for option, value in (("--mem", "64000M"), ("--mem", "64G"), ("--time", "1-12:00:00"),
                              ("--time", "90"), ("--partition", "gpu_a100,cpu-1.x")):
            with self.subTest(option=option, value=value):
                self.cli("dry-run", "experiment", "--no-secrets", "--no-gh-broker", option, value, "x")
        result = self.cli("smoke-test", "--mem", "1G\nid", expected=2)
        self.assertIn("--mem", result.stderr)
        self.assertFalse((self.repo / ".agent-runs").exists())


class CleanupTests(Base):
    """A1-launcher#4 (home cleanup and its log), #5 (credentials of a failed submission), #8 (lock)."""

    def test_home_is_removed_whatever_the_agent_left_at_the_log_name(self):
        for kind in ("fifo", "folder", "link"):
            with self.subTest(kind=kind):
                run = self.root / f"run-{kind}"
                (run / "home/.codex").mkdir(parents=True)
                (run / "home/.codex/auth.json").write_text("token")
                (run / "live").mkdir()
                log = run / "live/home_cleanup.log"
                if kind == "fifo":
                    os.mkfifo(log)
                elif kind == "folder":
                    log.mkdir()
                else:
                    log.symlink_to(self.root / "elsewhere.log")
                start = time.monotonic()
                result = subprocess.run(["bash", "-c", 'source "$1"; _agentrun_cleanup_home "$2"', "bash",
                                         str(CORE / "process-cleanup.sh"), str(run)],
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertLess(time.monotonic() - start, 10)
                self.assertFalse((run / "home").exists())
                self.assertFalse((self.root / "elsewhere.log").exists())

    def test_the_interactive_cleanup_logs_fall_back_when_the_name_is_not_a_file(self):
        run = self.root / "run"
        (run / "live/post_exit.log").mkdir(parents=True)
        os.mkfifo(run / "live/home_cleanup.log")
        result = self.bash('_agentrun_log_path "$1/live/post_exit.log"; _agentrun_log_path "$1/live/home_cleanup.log"; '
                           '_agentrun_log_path "$1/live/history_export.log"', str(run))
        self.assertEqual(result.stdout.splitlines(), ["/dev/null", "/dev/null", str(run / "live/history_export.log")])

    def test_a_failed_submission_leaves_no_credentials_in_the_run(self):
        store = self.home / ".agentrun/auth/codex/.codex"
        store.mkdir(parents=True)
        (store / "auth.json").write_text('{"token": "secret"}')
        write_exe(self.bin / "sbatch", "#!/bin/sh\necho 'sbatch: error: invalid partition' >&2\nexit 1\n")
        result = self.cli("experiment", "--agent", "codex", "--no-secrets", "--no-gh-broker", "--no-hold",
                          "--submit", "x", expected=None)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        run = (self.repo / ".agent-runs/latest").resolve()
        self.assertFalse((run / "home/.codex/auth.json").exists())
        self.assertIn("認証ファイルを消しました", result.stderr)

    def test_credentials_stay_when_the_job_was_submitted_before_a_later_step_failed(self):
        store = self.home / ".agentrun/auth/codex/.codex"
        store.mkdir(parents=True)
        (store / "auth.json").write_text('{"token": "secret"}')
        submitted = self.root / "submitted.txt"
        # sbatch queues the job but answers with what history.py cannot read as a job ID.
        write_exe(self.bin / "sbatch", f"#!/bin/sh\nfor a; do last=$a; done\necho \"$last\" > '{submitted}'\n"
                                       "echo 'Submitted batch job 77 (cluster x)'\n")
        write_exe(self.bin / "squeue", f"#!/bin/sh\n[ -f '{submitted}' ] && cat '{submitted}'\nexit 0\n")
        result = self.cli("experiment", "--agent", "codex", "--no-secrets", "--no-gh-broker", "--no-hold",
                          "--submit", "x", expected=None)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        run = (self.repo / ".agent-runs/latest").resolve()
        self.assertTrue((run / "home/.codex/auth.json").exists(), result.stderr)
        self.assertIn("投入された可能性があります", result.stderr)
        self.assertIn(f"agentrun history --watch {run}", result.stderr)
        self.assertNotIn("認証ファイルを消しました", result.stderr)

    def test_credentials_go_when_sbatch_itself_refused_the_job(self):
        store = self.home / ".agentrun/auth/codex/.codex"
        store.mkdir(parents=True)
        (store / "auth.json").write_text('{"token": "secret"}')
        write_exe(self.bin / "sbatch", "#!/bin/sh\necho 'sbatch: error: invalid partition' >&2\nexit 1\n")
        write_exe(self.bin / "squeue", "#!/bin/sh\nexit 0\n")  # the queue answers: no such job
        result = self.cli("experiment", "--agent", "codex", "--no-secrets", "--no-gh-broker", "--no-hold",
                          "--submit", "x", expected=None)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        run = (self.repo / ".agent-runs/latest").resolve()
        self.assertFalse((run / "home/.codex/auth.json").exists())
        self.assertIn("認証ファイルを消しました", result.stderr)
        self.assertIn("invalid partition", result.stderr)

    def test_a_batch_that_finds_the_repository_in_use_says_so_in_its_status(self):
        run = self.prepare()
        with (self.repo / ".agentrun.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.run_batch(run, expected=1)
        status = json.loads((run / "live/status.json").read_text())
        self.assertEqual((status["status"], status["reason"], str(status["exit_code"])), ("failed", "repository_in_use", "1"))
        self.assertEqual((run / "live/exit_code.txt").read_text(), "1\n")
        self.assertFalse((self.root / "container-args.json").exists())


class CommandTests(Base):
    """A1-launcher#6 (auth --all), #7 (sync's reason), #9 (install / uninstall)."""

    backend = "local"

    def test_auth_login_all_goes_on_after_an_agent_fails(self):
        bin_only = self.root / "only-bin"
        bin_only.mkdir()
        write_exe(bin_only / "claude", "#!/bin/sh\nmkdir -p \"$HOME/.claude\"; echo '{}' > \"$HOME/.claude/.credentials.json\"\n")
        write_exe(bin_only / "agy", "#!/bin/sh\nexit 0\n")
        for tool in ("python3", "bash", "awk", "mkdir", "cp", "chmod", "dirname", "cat", "env", "readlink"):
            found = shutil.which(tool)
            if found:
                (bin_only / tool).symlink_to(found)
        env = dict(self.env, PATH=str(bin_only))
        result = self.cli("auth", "login", "--all", expected=1, env=env)
        self.assertIn("ホストに CLI がありません: codex", result.stderr)
        self.assertIn("[auth login] claude", result.stdout)
        self.assertIn("[auth login] antigravity", result.stdout)
        self.assertIn("[auth sync]", result.stdout)
        self.assertIn("できませんでした: codex", result.stderr)
        self.assertTrue((self.home / ".agentrun/auth/claude/.claude/.credentials.json").is_file())

    def test_a_login_that_fails_is_counted_and_not_imported(self):
        bin_only = self.root / "only-bin"
        bin_only.mkdir()
        write_exe(bin_only / "claude", "#!/bin/sh\nmkdir -p \"$HOME/.claude\"; echo '{}' > \"$HOME/.claude/.credentials.json\"\n"
                                       "exit 130\n")  # e.g. the login given up with Ctrl+C
        write_exe(bin_only / "codex", "#!/bin/sh\nmkdir -p \"$HOME/.codex\"; echo '{}' > \"$HOME/.codex/auth.json\"\n")
        write_exe(bin_only / "agy", "#!/bin/sh\nexit 0\n")
        for tool in ("python3", "bash", "awk", "mkdir", "cp", "chmod", "dirname", "cat", "env", "readlink"):
            found = shutil.which(tool)
            if found:
                (bin_only / tool).symlink_to(found)
        env = dict(self.env, PATH=str(bin_only))
        result = self.cli("auth", "login", "--all", expected=1, env=env)
        self.assertIn("claude のログインが完了しませんでした", result.stderr)
        self.assertIn("できませんでした: claude", result.stderr)
        self.assertFalse((self.home / ".agentrun/auth/claude/.claude/.credentials.json").exists())
        self.assertTrue((self.home / ".agentrun/auth/codex/.codex/auth.json").is_file())
        result = self.cli("auth", "login", "--agent", "claude", expected=1, env=env)
        self.assertIn("claude のログインが完了しませんでした", result.stderr)

    def test_an_import_that_cannot_copy_fails(self):
        (self.home / ".codex").mkdir()
        (self.home / ".codex/auth.json").write_text("{}")
        store = self.home / ".agentrun/auth/codex"
        store.mkdir(parents=True)
        (store / ".codex").write_text("a file where the folder should be")
        result = self.cli("auth", "import", "--agent", "codex", expected=None)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[FAIL]", result.stderr)
        self.assertNotIn("[IMPORTED]", result.stdout)

    def test_sync_keeps_the_tracked_file_when_a_step_fails(self):
        tree = self.root / "checkout"
        (tree / "agents/claude").mkdir(parents=True)
        (tree / "common/skills").mkdir(parents=True)
        (tree / "common/AGENTS.md").write_text("rules\n")
        settings = tree / "agents/claude/settings.json"
        settings.write_text('{"model": "x", "hooks": {}}\n')
        write_exe(self.bin / "jq", "#!/bin/sh\necho 'jq: error: broken' >&2\nexit 5\n")
        stub = ('ROOT_DIR="$1"; validate_hook_manifest() { return 0; }; '
                'render_hooks() { printf "{}\\n" > "$2"; }; ')
        # As skill-install calls it: set -e does not apply inside a function on the left of ||.
        result = self.bash(stub + 'failed=0; command_sync_agent claude || failed=1; echo "failed=$failed"',
                           str(tree))
        self.assertIn("failed=1", result.stdout)
        self.assertNotIn("[OK]", result.stdout)
        self.assertIn("settings.json は変えていません", result.stderr)
        self.assertEqual(settings.read_text(), '{"model": "x", "hooks": {}}\n')
        # A render that fails leaves the file as well.
        result = self.bash('ROOT_DIR="$1"; validate_hook_manifest() { return 0; }; render_hooks() { return 1; }; '
                           'command_sync_agent claude', str(tree), expected=1)
        self.assertEqual(settings.read_text(), '{"model": "x", "hooks": {}}\n')

    def test_sync_says_why_the_manifest_was_refused(self):
        write_exe(self.bin / "jq", "#!/bin/sh\nexit 0\n")  # sync needs jq before it reads the manifest
        result = self.bash('validate_hook_manifest() { printf "[FAIL] hooks:unclassified - x.py\\n"; return 1; }; '
                           'command_sync_agent claude', expected=1)
        self.assertIn("[FAIL] hooks:unclassified - x.py", result.stderr)
        self.assertIn("sync-claude を中止しました", result.stderr)

    def test_install_and_uninstall_leave_files_that_are_not_their_links(self):
        target = self.home / ".local/bin/agentrun"
        target.parent.mkdir(parents=True)
        target.write_text("#!/bin/sh\necho my own wrapper\n")
        env = dict(self.env, XDG_DATA_HOME=str(self.home / "share"))
        dry = subprocess.run(["bash", str(ROOT / "install.sh")], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(dry.returncode, 1, dry.stdout + dry.stderr)
        self.assertIn("置き換えません", dry.stderr)
        removed = subprocess.run(["bash", str(ROOT / "uninstall.sh"), "--apply"], env=env, capture_output=True,
                                 text=True, timeout=30)
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(target.read_text(), "#!/bin/sh\necho my own wrapper\n")
        completion = self.home / "share/bash-completion/completions/agentrun"
        completion.parent.mkdir(parents=True)
        completion.symlink_to(ROOT / "runtime/agentrun/agentrun.bash")
        target.unlink()
        target.symlink_to(self.root / "another-copy/agentrun")
        (self.home / ".agentrun").mkdir()
        removed = subprocess.run(["bash", str(ROOT / "uninstall.sh"), "--apply"], env=env, capture_output=True,
                                 text=True, timeout=30)
        self.assertFalse(completion.is_symlink())
        self.assertTrue(target.is_symlink())
        self.assertIn(str(self.home / ".agentrun"), removed.stdout)


class WizardTests(Base):
    """A2-settings-sessions#9, #10, #12: the wizard's choices and free input."""

    def test_choosing_another_template_does_not_keep_the_first_ones_reviewer_settings(self):
        for name, model in (("first", "model-a"), ("second", "model-b")):
            env = dict(self.env, AGENT_REVIEW_CODEX_MODEL=model)
            self.cli("template", "save", name, "--mode", "assist", "--agent", "codex", "--no-secrets", env=env)
        result = self.bash('''
            mode=assist TEMPLATE_NAME='' WIZARD_TEMPLATE_KEEP=0
            declare -A RESUME_ENV_INPUT=(); _RESUME_DEFAULT_GH_ENV_FILE="$DEFAULT_GH_ENV_FILE"
            parse_run_args --no-secrets --no-gh-broker
            wizard_confirm() { return 1; }
            pick() { WANT="$1"; wizard_select() { shift; local o; for o in "$@"; do [ "${o%% *}" != "$WANT" ] || { printf '%s\\n' "$o"; return 0; }; done; return 1; }; }
            pick first; wizard_template; printf 'A=%s\\n' "${AGENT_REVIEW_CODEX_MODEL:-}"
            pick second; wizard_template; printf 'B=%s\\n' "${AGENT_REVIEW_CODEX_MODEL:-}"
            WANT="$WIZARD_NO_TEMPLATE"; wizard_select() { printf '%s\\n' "$WANT"; }; wizard_template
            printf 'NONE=%s\\n' "${AGENT_REVIEW_CODEX_MODEL:-}"
        ''')
        self.assertIn("A=model-a", result.stdout)
        self.assertIn("B=model-b", result.stdout)
        self.assertIn("NONE=\n", result.stdout + "\n")

    def resumable(self, binds):
        run = self.repo / ".agent-runs/wizard-run"
        run.mkdir(parents=True)
        sessions.init(run, "codex", str(self.repo), "assist")
        codex_history(sessions.state_dir(run, sessions.manifest(run)), text="最後の発言")
        subprocess.run([sys.executable, str(CORE / "run_settings.py"), "save", str(run), f"--repo={self.repo}",
                        "--mem=", "--cpus=", "--time=", "--partition=", "--gpus=0", "--goal=", "--secrets-file=",
                        "--gh-env-file=", "--overlap-job="] + [f"--bind={b}" for b in binds],
                       check=True, env=self.env, cwd=self.repo, capture_output=True, text=True)
        return run

    SESSION_STEP = '''
        declare -A RESUME_ENV_INPUT=() WIZARD_EXPLICIT=(); _RESUME_DEFAULT_GH_ENV_FILE="$DEFAULT_GH_ENV_FILE"
        parse_run_args --no-secrets --no-gh-broker "$@"
        local_args=("$@"); wizard_resume_overrides=("${local_args[@]}")
        [ "$#" -eq 0 ] || WIZARD_EXPLICIT[repo]=1
        loaded_source='' selected='' source='' profile='' mode=resume
        wizard_select() { shift; local o; for o in "$@"; do case "$o" in wizard-run*) printf '%s\\n' "$o"; return 0;; esac; done; return 1; }
        wizard_confirm() { printf 'CONFIRM:%s\\n' "$1" >&2; return 0; }
        wizard_banner() { printf 'BANNER:%s\\n' "$1" >&2; }
        wizard_step session; printf 'RC=%s REPO=%s BINDS=%s\\n' "$?" "$REPO" "${#EXTRA_BINDS[@]}"
    '''

    def test_a_saved_bind_that_is_gone_is_offered_to_drop_instead_of_ending_the_wizard(self):
        gone = self.root / "scratch-tmp123"
        gone.mkdir()
        self.resumable([f"{gone}:/scratch-tmp:rw"])
        gone.rmdir()
        result = self.bash(self.SESSION_STEP)
        self.assertIn(f"RC=0 REPO={self.repo} BINDS=0", result.stdout)
        self.assertIn("bind mount の元がありません", result.stderr)
        self.assertIn("外して読み込みますか", result.stderr)

    def test_the_wizards_repo_option_applies_to_a_resume(self):
        other = self.root / "worktree"
        other.mkdir()
        self.resumable([])
        result = self.bash(self.SESSION_STEP, "--repo", str(other))
        self.assertIn(f"RC=0 REPO={other} ", result.stdout)

    def test_free_text_that_starts_with_a_dash_is_passed_as_a_value(self):
        result = self.bash('''
            wizard_input() { printf -- '-v\\n'; }
            wizard_exec() { shift; "$@"; }
            wizard_cli() { printf '%s\\n' "$@"; }
            wizard_run_message RUN
        ''')
        self.assertEqual(result.stdout.splitlines(), ["send", "RUN", "--text=-v"])
        inbox = subprocess.run([sys.executable, str(CORE / "inbox.py"), "send", "no-such-run", "--text=-v"],
                               cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=30)
        self.assertNotIn("expected one argument", inbox.stderr)
        search = subprocess.run([sys.executable, str(CORE / "history_index.py"), "--limit", "30", "--",
                                 "search", "-v"], cwd=self.repo, env=self.env, capture_output=True, text=True,
                                timeout=30)
        self.assertEqual(search.returncode, 0, search.stderr)


if __name__ == "__main__":
    unittest.main()
