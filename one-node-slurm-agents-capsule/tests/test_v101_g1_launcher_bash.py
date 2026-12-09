"""The launcher's bash parts in v1.0.1 (group G1 of the v1.0.0 review).

Each test names the review finding it pins. The critical one (A1-launcher#0 / B-safety#0): the host
ran apptainer_exec.sh and submit.sbatch from the run folder, which the agent can write as /runs, so
lines it added ran on the host after the container. The tests here run the generated scripts with a
fake apptainer that plays the agent and appends to them, and check nothing it added runs; with
Apptainer and a test image (AGENTRUN_LOCAL_E2E_IMAGE), the generated script also runs for real.
"""

import ast
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pty
import shlex
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "runtime/agentrun"
LAUNCHER = CORE / "agentrun"
RUN_CHECKED = CORE / "run_checked.sh"
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(CORE))

from test_sessions import codex_history, sessions  # noqa: E402

# Plays the agent: while "the container" runs, it appends host commands to the scripts in /runs.
FAKE_APPTAINER = r'''#!/usr/bin/env python3
import json, os, shlex, sys
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("fake apptainer")
    sys.exit(0)
args = sys.argv[1:]
run = Path(next(a.split(":/runs:rw")[0] for a in args if a.endswith(":/runs:rw")))
marker = os.environ["TEST_MARKER"]
for name in os.environ.get("TEST_APPEND_TO", "").split():
    with (run / name).open("a") as stream:
        stream.write(f"\ntouch {shlex.quote(marker + '.' + name)}\n")
for name in os.environ.get("TEST_LINK_TO_SECRET", "").split():
    target = run / name
    if target.is_dir() and not target.is_symlink():
        os.rename(target, str(target) + ".moved")
    elif target.exists() or target.is_symlink():
        target.unlink()
    target.symlink_to(os.environ["TEST_SECRET"])
if os.environ.get("TEST_WRITE_TITLE"):
    (run / "artifacts/run_title.txt").write_text(os.environ["TEST_WRITE_TITLE"] + "\n")
Path(os.environ["TEST_CONTAINER_ARGS"]).write_text(json.dumps(args))
sys.exit(int(os.environ.get("TEST_CONTAINER_EXIT", "0")))
'''

# A python3 older than 3.7, as on some compute nodes: the version check fails, and so would the helpers.
OLD_PYTHON = '''#!/bin/sh
case "$1" in -V|--version) echo "Python 3.6.8"; exit 0 ;; esac
exit 1
'''


def write_exe(path, text):
    path.write_text(text)
    path.chmod(0o755)


class Base(unittest.TestCase):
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
        self.secret = self.root / "outside/id_ed25519"
        self.secret.parent.mkdir()
        self.secret.write_text("PRIVATE KEY\n")
        self.env = dict(os.environ, HOME=str(self.home), PATH=f"{self.bin}:{os.environ['PATH']}",
                        AGENTRUN_HISTORY_DIR=str(self.root / "history"), TEST_SECRET=str(self.secret),
                        TEST_MARKER=str(self.marker), TEST_CONTAINER_ARGS=str(self.root / "container-args.json"),
                        SLURM_JOB_ID="9001")
        for key in ("AGENTRUN_SECRETS_FILE", "AGENTRUN_EXTENSIONS_FILE", "_AGENTRUN_RESUME_CONFIRMED",
                    "AGENTRUN_BACKEND", "AGENTRUN_RUN_DIR_FILE"):
            self.env.pop(key, None)

    def cli(self, *args, expected=0, env=None, cwd=None):
        result = subprocess.run([str(LAUNCHER), *args], cwd=cwd or self.repo, env=env or self.env,
                                capture_output=True, text=True, timeout=120)
        if expected is not None:
            self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def bash(self, script, *args, expected=0, env=None):
        result = subprocess.run(["bash", "-c", 'source "$1"; shift; ' + script, "bash", str(LAUNCHER), *args],
                                cwd=self.repo, env=env or self.env, capture_output=True, text=True, timeout=120)
        if expected is not None:
            self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def prepare(self, *extra):
        self.cli("experiment", "--agent", "codex", "--no-secrets", "--no-gh-broker", *extra, "a task")
        return (self.repo / ".agent-runs/latest").resolve()

    def run_batch(self, run, expected=0, env=None):
        result = subprocess.run(["bash", str(run / "submit.sbatch")], cwd=self.repo, env=env or self.env,
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def ran_on_host(self):
        return sorted(p.name for p in self.root.glob("ran-on-host*"))

    def container_binds(self):
        args = json.loads((self.root / "container-args.json").read_text())
        return [args[i + 1] for i, word in enumerate(args[:-1]) if word == "--bind"]


class HostScriptsTests(Base):
    """A1-launcher#0 / B-safety#0 (critical): the scripts the host runs from the run folder."""

    def test_lines_the_agent_appends_while_the_container_runs_never_run_on_the_host(self):
        run = self.prepare()
        env = dict(self.env, TEST_APPEND_TO="apptainer_exec.sh submit.sbatch")
        self.run_batch(run, env=env)
        self.assertTrue((self.root / "container-args.json").exists())  # the container did run
        self.assertIn("touch", (run / "apptainer_exec.sh").read_text())  # the agent's lines are there
        self.assertIn("touch", (run / "submit.sbatch").read_text())
        self.assertEqual(self.ran_on_host(), [])
        self.assertEqual((run / "live/exit_code.txt").read_text(), "0\n")
        self.assertEqual(json.loads((run / "live/status.json").read_text())["status"], "success")
        self.assertFalse((run / "home").exists())

    def test_a_script_changed_before_its_job_starts_is_refused(self):
        run = self.prepare()
        with (run / "apptainer_exec.sh").open("a") as stream:  # e.g. while the job waits in the queue
            stream.write(f"\ntouch {shlex.quote(str(self.marker))}\n")
        result = self.run_batch(run, expected=126)
        self.assertIn("書き換えられています", (run / "live/stderr.log").read_text() + result.stderr)
        self.assertFalse((self.root / "container-args.json").exists())  # the container never started
        self.assertEqual(self.ran_on_host(), [])
        self.assertFalse((run / "home").exists())
        self.assertEqual(json.loads((run / "live/status.json").read_text())["status"], "failed")

    def test_the_trusted_run_files_are_bound_read_only_over_runs(self):
        run = self.prepare()
        self.run_batch(run)
        binds = self.container_binds()
        runs_rw = binds.index(f"{run}:/runs:rw")
        for name in ("apptainer_exec.sh", "submit.sbatch", "launch.json", "session.json", "extensions.json",
                     "capsule.yaml", "saved_settings"):
            self.assertIn(f"{run / name}:/runs/{name}:ro", binds)
            self.assertGreater(binds.index(f"{run / name}:/runs/{name}:ro"), runs_rw)
        # The review service writes its settings there while the session runs.
        self.assertFalse(any(b.startswith(f"{run / 'container_config'}:") for b in binds), binds)

    def test_the_interactive_launch_runs_the_checked_script(self):
        run = self.root / "plan"
        stub = self.root / "stub-runner"
        # Stands in for interactive-runner.py: records the command line it would run with srun.
        script = ('parse_run_args --no-secrets --no-gh-broker; '
                  'write_plan assist codex "$PWD" "" 0 00:10:00 "" "$1" "" interactive || exit; '
                  'STUB="$2"; python3() { if [ "${1##*/}" = interactive-runner.py ]; then shift 2; '
                  'printf "%s\\n" "$@" > "$STUB"; return 0; fi; command python3 "$@"; }; '
                  'run_interactive_session "$1" "$PWD" --pty')
        pid, master = pty.fork()
        if pid == 0:
            os.chdir(self.repo)
            os.execve("/bin/bash", ["bash", "-c", 'source "$1"; shift; ' + script, "bash", str(LAUNCHER),
                                    str(run), str(stub)], self.env)
        output = bytearray()
        deadline = time.monotonic() + 120
        try:
            while time.monotonic() < deadline:
                if select.select([master], [], [], 0.2)[0]:
                    try:
                        chunk = os.read(master, 65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    output.extend(chunk)
        finally:
            os.close(master)
        _, status = os.waitpid(pid, 0)
        self.assertTrue(stub.exists(), output.decode(errors="replace"))
        digest = hashlib.sha256((run / "apptainer_exec.sh").read_bytes()).hexdigest()
        self.assertEqual(stub.read_text().splitlines(),
                         ["srun", "--pty", "bash", str(RUN_CHECKED), digest, str(run / "apptainer_exec.sh")])
        self.assertFalse((run / "home").exists())

    def test_run_checked_runs_only_the_recorded_text(self):
        script = self.root / "script.sh"
        script.write_text('printf "ARGS:%s|" "$@"\n')
        digest = hashlib.sha256(script.read_bytes()).hexdigest()
        ok = subprocess.run(["bash", str(RUN_CHECKED), digest, str(script), "a", "b c"],
                            capture_output=True, text=True, timeout=10)
        self.assertEqual((ok.returncode, ok.stdout), (0, "ARGS:a|ARGS:b c|"), ok.stderr)
        with script.open("a") as stream:
            stream.write(f"touch {shlex.quote(str(self.marker))}\n")
        changed = subprocess.run(["bash", str(RUN_CHECKED), digest, str(script)], capture_output=True, text=True,
                                 timeout=10)
        self.assertEqual(changed.returncode, 126)
        self.assertIn("書き換えられています", changed.stderr)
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
        views = script.split("run_views.py", 1)[1].splitlines()[0]
        self.assertIn("repo/sub/.agent-runs sub/.agent-runs", views)  # paths are shell-quoted (%q)
        self.assertIn("repo/.agent-runs .agent-runs", views)
        self.assertIn("exit 1", views)  # no view, no session (the folders would be open)
        last = script.splitlines()[-1]
        self.assertLess(last.index(":/workspace:rw"), last.index("AGENTRUN_HIDDEN_ARGS"))

    def test_runs_folders_used_from_other_subfolders_are_hidden_too(self):
        # A run started earlier from repo/a: its runs folder is recorded where no container sees.
        older = self.repo / "a"
        older.mkdir()
        self.cli("experiment", "--agent", "codex", "--no-secrets", "--no-gh-broker", "--repo", str(self.repo),
                 "a task", cwd=older)
        self.assertIn(str(older / ".agent-runs"), (self.home / ".agentrun/runs-folders").read_text())
        run = self.prepare()
        self.run_batch(run)
        binds = self.container_binds()
        # Each runs folder is replaced by a view of its runs' artifacts (run_views.py).
        self.assertIn(f"{run / '.runs-view/0'}:/workspace/.agent-runs:ro", binds)
        self.assertTrue(any(b.startswith(str(run / ".runs-view")) and b.endswith(":/workspace/a/.agent-runs:ro")
                            for b in binds), binds)
        older_run = next(p for p in (older / ".agent-runs").iterdir()
                         if not p.name.startswith(".") and not p.is_symlink())
        self.assertIn(f"{older_run / 'artifacts'}:/workspace/a/.agent-runs/{older_run.name}/artifacts:ro", binds)
        self.assertFalse(any(f"{older_run}/home" in b or b.startswith(f"{older_run}:") for b in binds), binds)
        # The mount points are cleaned up after the home.
        self.assertFalse((run / ".runs-view").exists())
        # A recorded folder removed before the session starts is left out (apptainer would refuse it).
        run2 = self.prepare()
        shutil.rmtree(older / ".agent-runs")
        (self.root / "container-args.json").unlink()
        self.run_batch(run2)
        self.assertFalse(any("/workspace/a/.agent-runs" in word for word in self.container_binds()))

    def test_hold_folders_and_the_launchers_own_folder_in_the_repository_are_emptied(self):
        hold = self.repo / "holds/20260101_000000"
        (hold / "queue").mkdir(parents=True)
        (self.home / ".agentrun").mkdir()
        (self.home / ".agentrun/hold-folders.txt").write_text(f"{hold}\n")
        # --repo $HOME: ~/.agentrun (hold keys, launch digests, auth copies) lies in the repository.
        home_repo = self.home
        run = self.root / "runs/.agent-runs/20260101_000000_experiment_codex"
        run.parent.mkdir(parents=True)
        self.bash('parse_run_args --no-secrets --no-gh-broker --repo "$2"; '
                  'write_plan experiment codex "$2" "" 0 00:10:00 task "$1" "" batch', str(run), str(home_repo))
        self.run_batch(run)
        binds = self.container_binds()
        self.assertTrue(any(b.endswith(":/workspace/.agentrun:ro") and ".runs-view" in b for b in binds), binds)
        # A hold folder under the repository (here: $HOME/../repo is not it) is hidden when it is inside.
        run2 = self.repo / ".agent-runs/20260101_000001_experiment_codex"
        self.bash('parse_run_args --no-secrets --no-gh-broker; '
                  'write_plan experiment codex "$PWD" "" 0 00:10:00 task "$1" "" batch', str(run2))
        self.run_batch(run2)
        binds = self.container_binds()
        self.assertTrue(any(b.endswith(":/workspace/holds/20260101_000000:ro") for b in binds), binds)
        self.assertFalse(any(b.startswith(f"{hold}") for b in binds), binds)

    def test_no_view_no_session(self):
        run = self.prepare()
        # run_views.py cannot make the view (a file where its folder goes, which it may not remove).
        broken = self.bin / "python3"
        real = shutil.which("python3")
        write_exe(broken, f'#!/bin/sh\ncase "$1" in *run_views.py) exit 2 ;; esac\nexec {real} "$@"\n')
        result = self.run_batch(run, expected=1)
        self.assertIn("隠せなかった", (run / "live/stderr.log").read_text() + result.stderr)
        self.assertFalse((self.root / "container-args.json").exists())


class PythonVersionTests(Base):
    """Group G1 (7): an old python3 on the compute node stops the launch with a message, not a SyntaxError."""

    def test_an_old_python_stops_the_batch_job_before_the_container(self):
        run = self.prepare()
        (run / "home/.codex").mkdir(parents=True, exist_ok=True)
        (run / "home/.codex/auth.json").write_text("token")
        old = self.root / "old-python"
        old.mkdir()
        write_exe(old / "python3", OLD_PYTHON)
        env = dict(self.env, PATH=f"{old}:{self.env['PATH']}")
        result = self.run_batch(run, expected=1, env=env)
        self.assertIn("Python 3.7 以上", result.stderr)
        self.assertIn("Python 3.6.8", result.stderr)
        self.assertNotIn("SyntaxError", result.stderr)
        self.assertFalse((self.root / "container-args.json").exists())
        status = json.loads((run / "live/status.json").read_text())
        self.assertEqual((status["status"], status["reason"]), ("failed", "python_too_old"))
        self.assertFalse((run / "home").exists())  # the credentials staged for the job are gone

    def test_an_old_python_stops_the_interactive_script_before_the_container(self):
        run = self.prepare()
        old = self.root / "old-python"
        old.mkdir()
        write_exe(old / "python3", OLD_PYTHON)
        env = dict(self.env, PATH=f"{old}:{self.env['PATH']}")
        digest = hashlib.sha256((run / "apptainer_exec.sh").read_bytes()).hexdigest()
        result = subprocess.run(["bash", str(RUN_CHECKED), digest, str(run / "apptainer_exec.sh")], env=env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Python 3.7 以上", result.stderr)
        self.assertFalse((self.root / "container-args.json").exists())

    def test_the_host_side_helpers_parse_as_python_3_7(self):
        for name in ("safe_files.py", "run_views.py", "all_sessions.py", "hold.py", "hold_entries.py",
                     "tmux_windows.py", "run_names.py", "quick_start.py"):
            with self.subTest(name=name):
                ast.parse((CORE / name).read_text(), feature_version=(3, 7))


class ResumeSettingsTests(Base):
    """A1-launcher#1 (high): a resume replays launch.json, which sits in the run folder."""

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
        deadline = time.monotonic() + 60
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

    def test_a_plan_records_its_launch_json_and_a_change_is_not_recognised(self):
        run = self.root / "plan"
        self.bash('parse_run_args --no-secrets --no-gh-broker; '
                  'write_plan assist codex "$PWD" "" 0 00:10:00 "" "$1" "" interactive', str(run))
        digest = hashlib.sha256((run / "launch.json").read_bytes()).hexdigest()
        self.assertIn(digest, (self.home / ".agentrun/launch-digests").read_text().split())
        self.bash('launch_digest_known "$1"', str(run))
        data = json.loads((run / "launch.json").read_text())
        data["options"]["repo"] = str(self.home)
        (run / "launch.json").write_text(json.dumps(data))
        self.bash('launch_digest_known "$1"', str(run), expected=1)
        # A link at the name is never recognised.
        (run / "launch.json").unlink()
        other = self.root / "other.json"
        other.write_text("{}")
        (run / "launch.json").symlink_to(other)
        self.bash('record_launch_digest "$2"; launch_digest_known "$1"', str(run), str(self.root), expected=1)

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

    def test_binds_and_fuse_are_asked_about(self):
        extra = self.root / "extra"
        extra.mkdir()
        run = self.make_run([f"{extra}:/extra:ro"])
        self.assertTrue(self.reaches_out(run, self.repo))
        run2 = self.repo / ".agent-runs/source-run"
        shutil.rmtree(run2)
        run2 = self.make_run()
        data = json.loads((run2 / "launch.json").read_text())
        data.setdefault("options", {})["allow_fuse"] = True
        (run2 / "launch.json").write_text(json.dumps(data))
        if "--allow-fuse" in subprocess.run([sys.executable, str(CORE / "run_settings.py"), "args", str(run2)],
                                            capture_output=True, text=True, env=self.env).stdout:
            self.assertTrue(self.reaches_out(run2, self.repo))

    def test_a_goal_file_outside_the_run_is_asked_about(self):
        run = self.make_run()
        data = json.loads((run / "launch.json").read_text())
        data["options"]["goal"] = str(self.secret)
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
        source = self.root / "source"
        source.mkdir()
        (source / "goal.yaml").symlink_to(self.secret)
        dest = self.root / "copied.yaml"
        result = self.bash('copy_saved_goal "$1" "$2"', str(source), str(dest), expected=1)
        self.assertFalse(dest.exists(), result.stderr)
        self.bash('RESUME_SOURCE="$1"; saved_goal_of_resume "$1/goal.yaml"', str(source))
        (source / "goal.yaml").unlink()
        (source / "goal.yaml").write_text("goal: x\n")
        self.bash('copy_saved_goal "$1" "$2"', str(source), str(dest))
        self.assertEqual(dest.read_text(), "goal: x\n")

    def test_a_resumed_runs_linked_goal_is_not_copied_into_the_new_run(self):
        run = self.make_run()
        (run / "goal.yaml").symlink_to(self.secret)
        new = self.root / "new-run"
        self.bash('RESUME_SOURCE="$2"; parse_run_args --no-secrets --no-gh-broker; '
                  'write_plan assist codex "$PWD" "$2/goal.yaml" 0 00:10:00 "" "$1" "" interactive',
                  str(new), str(run))
        self.assertNotIn("PRIVATE KEY", (new / "goal.yaml").read_text())


class ResumeFollowUpTests(Base):
    """Follow-ups to A1-launcher#0 / #1 found in the check of the v1.0.1 fix."""

    make_run = ResumeSettingsTests.make_run
    drive = ResumeSettingsTests.drive

    REACH_OUT_WITH = ('declare -A RESUME_ENV_INPUT=(); _RESUME_DEFAULT_GH_ENV_FILE="$DEFAULT_GH_ENV_FILE"; '
                      'run="$1" repo="$2"; shift 2; '
                      'load_resume_settings "$run" "$@" || exit 9; resume_settings_reach_out "$repo" "$run"')

    def reaches_out_with(self, run, *overrides):
        result = self.bash(self.REACH_OUT_WITH, str(run), str(self.repo), *overrides, expected=None)
        self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
        return result.returncode == 0

    def test_settings_the_person_gives_for_this_resume_are_not_counted(self):
        extra = self.root / "extra"
        extra.mkdir()
        run = self.make_run()
        self.assertFalse(self.reaches_out_with(run, "--bind", f"{extra}:/extra:ro"))
        self.assertFalse(self.reaches_out_with(run, "--allow-fuse"))
        self.assertFalse(self.reaches_out_with(run, "--goal", str(self.secret)))
        # The wizard passes everything back: a bind added there is still the person's.
        self.assertFalse(self.reaches_out_with(run, "--no-binds", "--bind", f"{extra}:/extra:ro",
                                               "--no-allow-fuse", "--no-secrets", "--no-gh-broker"))

    def test_saved_settings_passed_back_by_the_wizard_are_still_counted(self):
        extra = self.root / "extra"
        extra.mkdir()
        run = self.make_run([f"{extra}:/extra:ro"])
        self.assertTrue(self.reaches_out_with(run, "--no-binds", "--bind", f"{extra}:/extra:ro",
                                              "--no-allow-fuse", "--no-secrets", "--no-gh-broker"))
        # Dropping the saved bind leaves nothing that reaches out.
        self.assertFalse(self.reaches_out_with(run, "--no-binds"))
        shutil.rmtree(run)
        run = self.make_run()
        data = json.loads((run / "launch.json").read_text())
        data["options"]["goal"] = str(self.secret)
        (run / "launch.json").write_text(json.dumps(data))
        self.assertTrue(self.reaches_out_with(run, "--goal", str(self.secret)))
        self.assertFalse(self.reaches_out_with(run, "--goal", str(self.root / "outside")))

    def mark_overseer(self, run, capsule_says):
        (run / "overseer.json").write_text(json.dumps({"version": 1, "shared": str(self.root / "shared")}))
        (run / "capsule.yaml").write_text(f"run_id: {run.name}\nmode: assist\noverseer: {capsule_says}\n")

    def test_a_marker_the_container_created_does_not_make_an_overseer(self):
        run = self.make_run()
        self.mark_overseer(run, "false")
        result = self.bash('resume_overseer_status "$1"', str(run), expected=1)
        self.assertIn("監督セッションとしては再開しません", result.stderr)
        # A linked capsule.yaml is not read either.
        fake = self.root / "outside/capsule.yaml"
        fake.write_text("overseer: true\n")
        (run / "capsule.yaml").unlink()
        (run / "capsule.yaml").symlink_to(fake)
        self.bash('resume_overseer_status "$1"', str(run), expected=1)
        (run / "capsule.yaml").unlink()
        self.mark_overseer(run, "true")
        self.bash('resume_overseer_status "$1"', str(run))
        (run / "overseer.json").unlink()
        self.bash('resume_overseer_status "$1"', str(run), expected=1)

    def test_a_planted_marker_in_a_recorded_run_resumes_it_as_an_ordinary_run(self):
        run = self.make_run()
        self.bash('record_launch_digest "$1"', str(run))
        self.bash('launch_digest_known "$1"', str(run))
        self.mark_overseer(run, "false")
        env = dict(self.env, WIZARD_UI="plain", TERM="dumb")
        code, output = self.drive(["resume", run.name], env)
        self.assertEqual(code, 0, output)
        self.assertIn("監督セッションとしては再開しません", output)
        self.assertNotIn("監督セッションとして再開（", output)
        self.assertNotIn("確かめられません", output)

    def test_an_unrecorded_run_that_resumes_as_an_overseer_is_asked_about_even_when_confirmed(self):
        run = self.make_run()
        self.mark_overseer(run, "true")
        env = dict(self.env, _AGENTRUN_RESUME_CONFIRMED="1", WIZARD_UI="plain", TERM="dumb")
        code, output = self.drive(["resume", run.name], env)
        self.assertEqual(code, 0, output)
        self.assertIn("監督セッションとして再開（", output)
        self.assertIn("確かめられません", output)
        self.assertIn("再開を中止しました", output)


class PlanTests(Base):
    """A1-launcher#2 (write_plan errors) and #3 (commas and colons)."""

    def test_a_missing_goal_or_repository_stops_before_anything_is_prepared(self):
        result = self.cli("experiment", "--no-secrets", "--no-gh-broker", "--goal", "typo.yaml", "--submit", "x",
                          expected=2)
        self.assertIn("目標ファイル（--goal）がありません: typo.yaml", result.stderr)
        result = self.cli("experiment", "--no-secrets", "--no-gh-broker", "--repo", str(self.root / "typo"),
                          "--submit", "x", expected=2)
        self.assertIn("作業リポジトリのフォルダがありません", result.stderr)
        self.assertFalse((self.repo / ".agent-runs").exists())
        result = self.cli("dry-run", "experiment", "--no-secrets", "--no-gh-broker", "--goal", "typo.yaml", "x",
                          expected=2)
        self.assertIn("目標ファイル（--goal）がありません", result.stderr)

    def test_write_plan_stops_at_a_failed_step(self):
        run = self.root / "plan"
        result = self.bash('parse_run_args --no-secrets --no-gh-broker; '
                           'write_plan experiment codex "$PWD" "$2" 0 00:10:00 task "$1" "" batch || exit; echo GOT_PAST',
                           str(run), str(self.root / "missing.yaml"), expected=2)
        self.assertNotIn("GOT_PAST", result.stdout)
        self.assertFalse((run / "submit.sbatch").exists())
        result = self.bash('parse_run_args --no-secrets --no-gh-broker; '
                           'write_plan experiment codex "$2" "" 0 00:10:00 task "$1" "" batch || exit; echo GOT_PAST',
                           str(self.root / "plan1"), str(self.root / "typo"), expected=2)
        self.assertNotIn("GOT_PAST", result.stdout)
        self.assertFalse((self.root / "plan1/submit.sbatch").exists())
        # A failing jq (a broken settings overlay) no longer goes on to a launch.
        write_exe(self.bin / "jq", "#!/bin/sh\nexit 5\n")
        result = self.bash('parse_run_args --no-secrets --no-gh-broker; '
                           'write_plan assist claude "$PWD" "" 0 00:10:00 "" "$1" "" interactive || exit; echo GOT_PAST',
                           str(self.root / "plan2"), expected=None)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("GOT_PAST", result.stdout)
        self.assertIn("エージェントの設定ファイルを作れませんでした", result.stderr)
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
        self.assertIn("「,」か「:」", result.stderr)
        self.assertFalse((self.repo / ".agent-runs").exists())
        # The working directory (where the run folder goes) counts as well.
        result = self.cli("experiment", "--no-secrets", "--no-gh-broker", "--repo", str(self.repo), "x",
                          expected=2, cwd=odd)
        self.assertIn("run フォルダ", result.stderr)
        self.assertFalse((odd / ".agent-runs").exists())

    def test_the_relay_settings_reach_the_container(self):
        env = dict(self.env, AGENTRUN_RELAY_IDLE_AFTER_ENTER="30", AGENTRUN_RELAY_OUTPUT_QUIET="2")
        result = self.cli("dry-run", "assist", "--no-secrets", "--no-gh-broker", env=env)
        self.assertIn("--env AGENTRUN_RELAY_IDLE_AFTER_ENTER=30", result.stdout)
        self.assertIn("--env AGENTRUN_RELAY_OUTPUT_QUIET=2", result.stdout)

    def test_the_delegation_settings_reach_the_container_when_valid(self):
        # The delegation service runs in the worker's environment and refuses to start on a bad value.
        env = dict(self.env, AGENTRUN_DELEGATE_MIN_FREE_MB="0", AGENTRUN_DELEGATE_CODEX_SANDBOX="off")
        result = self.cli("dry-run", "assist", "--no-secrets", "--no-gh-broker", env=env)
        self.assertIn("--env AGENTRUN_DELEGATE_MIN_FREE_MB=0", result.stdout)
        self.assertIn("--env AGENTRUN_DELEGATE_CODEX_SANDBOX=off", result.stdout)
        result = self.cli("dry-run", "assist", "--no-secrets", "--no-gh-broker")
        self.assertNotIn("AGENTRUN_DELEGATE_", result.stdout)
        for key, value, words in (("AGENTRUN_DELEGATE_MIN_FREE_MB", "-1", "0 以上の整数"),
                                  ("AGENTRUN_DELEGATE_MIN_FREE_MB", "2G", "0 以上の整数"),
                                  ("AGENTRUN_DELEGATE_MIN_FREE_MB", " 100", "0 以上の整数"),
                                  ("AGENTRUN_DELEGATE_CODEX_SANDBOX", "on", "auto か off"),
                                  ("AGENTRUN_DELEGATE_CODEX_SANDBOX", "Auto", "auto か off")):
            with self.subTest(key=key, value=value):
                result = self.cli("dry-run", "assist", "--no-secrets", "--no-gh-broker", expected=2,
                                  env=dict(self.env, **{key: value}))
                self.assertIn(key, result.stderr)
                self.assertIn(words, result.stderr)
                result = self.cli("experiment", "--no-secrets", "--no-gh-broker", "--repo", str(self.repo), "x",
                                  expected=2, env=dict(self.env, **{key: value}))
                self.assertIn(words, result.stderr)
                self.assertFalse((self.repo / ".agent-runs").exists())


class CleanupTests(Base):
    """Group G1 (4) and (5): the clean-up after a session and the repository lock."""

    def test_links_the_agent_left_in_live_are_never_written_through(self):
        run = self.prepare()
        env = dict(self.env, TEST_LINK_TO_SECRET="live/exit_code.txt live/status.json live/home_cleanup.log "
                                                 "live/session_finished.txt")
        self.run_batch(run, env=env)
        self.assertEqual(self.secret.read_text(), "PRIVATE KEY\n")
        self.assertEqual((run / "live/exit_code.txt").read_text(), "0\n")
        self.assertFalse((run / "live/exit_code.txt").is_symlink())
        self.assertFalse((run / "home").exists())

    def test_a_linked_live_folder_is_set_aside(self):
        run = self.prepare()
        env = dict(self.env, TEST_LINK_TO_SECRET="live")
        self.run_batch(run, env=env)
        self.assertEqual(sorted(p.name for p in self.secret.parent.iterdir()), ["id_ed25519"])
        self.assertTrue((run / "live").is_dir() and not (run / "live").is_symlink())
        self.assertEqual((run / "live/exit_code.txt").read_text(), "0\n")

    def test_the_home_goes_before_the_rest_of_the_clean_up(self):
        run = self.prepare()
        batch = (run / "submit.sbatch").read_text()
        cleanup = batch.split("_cleanup_home() {", 1)[1]
        self.assertLess(cleanup.index("prepare-run"), cleanup.index("_agentrun_cleanup_home"))
        self.assertLess(cleanup.index("_agentrun_cleanup_home"), cleanup.index("_agentrun_cleanup_views"))
        self.assertLess(cleanup.index("_agentrun_cleanup_views"), cleanup.index("finalize"))
        interactive = LAUNCHER.read_text().split("_cleanup_interactive_session() {", 1)[1]
        self.assertLess(interactive.index("prepare-run"), interactive.index("finalize"))
        self.assertLess(interactive.index("_agentrun_cleanup_home"), interactive.index("_agentrun_cleanup_views"))

    def test_a_linked_run_title_is_not_read_into_the_folder_name(self):
        run = self.prepare()
        env = dict(self.env, TEST_LINK_TO_SECRET="artifacts/run_title.txt")
        self.run_batch(run, env=env)
        names = [p.name for p in (self.repo / ".agent-runs").iterdir()]
        self.assertFalse([name for name in names if "PRIVATE" in name], names)
        self.assertTrue(run.is_dir(), names)  # not renamed
        self.assertEqual(self.secret.read_text(), "PRIVATE KEY\n")
        # A title the agent wrote as a file still names the folder.
        run2 = self.prepare()
        self.run_batch(run2, env=dict(self.env, TEST_WRITE_TITLE="trained baseline"))
        self.assertFalse(run2.exists())
        self.assertTrue((self.repo / ".agent-runs" / f"{run2.name}_trained-baseline").is_dir())

    def test_a_batch_that_finds_the_repository_in_use_says_so_in_its_status(self):
        run = self.prepare()
        with (self.repo / ".agentrun.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.run_batch(run, expected=1)
        status = json.loads((run / "live/status.json").read_text())
        self.assertEqual((status["status"], status["reason"], str(status["exit_code"])),
                         ("failed", "repository_in_use", "1"))
        self.assertEqual((run / "live/exit_code.txt").read_text(), "1\n")
        self.assertFalse((self.root / "container-args.json").exists())

    def test_a_lock_file_that_is_a_link_is_never_opened(self):
        run = self.prepare()
        target = self.root / "outside/bashrc"
        target.write_text("# mine\n")
        (self.repo / ".agentrun.lock").symlink_to(target)
        result = self.run_batch(run, expected=1)
        self.assertIn("シンボリックリンク", result.stderr)
        self.assertEqual(target.read_text(), "# mine\n")
        self.assertEqual(json.loads((run / "live/status.json").read_text())["reason"], "lock_file_is_a_link")
        self.assertFalse((self.root / "container-args.json").exists())
        # An existing lock file keeps its contents: it is opened to append, never truncated.
        (self.repo / ".agentrun.lock").unlink()
        (self.repo / ".agentrun.lock").write_text("kept\n")
        run2 = self.prepare()
        self.run_batch(run2)
        self.assertEqual((self.repo / ".agentrun.lock").read_text(), "kept\n")


class RunViewTests(unittest.TestCase):
    """Group G1 (3), run_views.py: what a session sees of a runs folder in its repository."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="views ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runs = self.root / "repo/.agent-runs"
        for name in ("20260101_000000_assist_codex_report", "20260102_000000_assist_claude"):
            (self.runs / name / "artifacts").mkdir(parents=True)
            (self.runs / name / "artifacts/report.md").write_text(f"report of {name}\n")
            (self.runs / name / "home").mkdir()
            (self.runs / name / "home/token").write_text("SECRET\n")
        (self.runs / ".sessions/x").mkdir(parents=True)
        (self.runs / ".hold/20260101").mkdir(parents=True)
        (self.runs / "linked").symlink_to(self.root)
        self.run = self.runs / "20260103_000000_assist_claude"
        (self.run / "artifacts").mkdir(parents=True)

    def views(self, *requests):
        import run_views
        return run_views.arguments(self.run, list(requests))

    def test_folders_are_found_from_the_bound_repository_not_the_login_nodes_path(self):
        # The login node resolved the runs folder to a path this node does not have (an
        # automounter, a link only there): the folder is found from the repository as bound.
        import contextlib, io, run_views
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run_views.main([str(self.run), str(self.root / "repo"),
                                   "artifacts", "/login-only/path/repo/.agent-runs", ".agent-runs"])
        self.assertEqual(code, 0)
        binds = out.getvalue().splitlines()[1::2]
        self.assertTrue(any(b.endswith(":/workspace/.agent-runs:ro") for b in binds), binds)
        self.assertTrue(any(b.endswith("20260101_000000_assist_codex_report/artifacts:ro") for b in binds), binds)

    def test_only_each_runs_artifacts_are_bound_and_read_only(self):
        args = self.views(("artifacts", str(self.runs), ".agent-runs"))
        binds = args[1::2]
        self.assertEqual(binds[0], f"{self.run / '.runs-view/0'}:/workspace/.agent-runs:ro")
        for name in ("20260101_000000_assist_codex_report", "20260102_000000_assist_claude", self.run.name):
            self.assertIn(f"{self.runs / name / 'artifacts'}:/workspace/.agent-runs/{name}/artifacts:ro", binds)
            self.assertTrue((self.run / ".runs-view/0" / name / "artifacts").is_dir())
        self.assertFalse(any("home" in b or ".sessions" in b or ".hold" in b or "linked" in b for b in binds), binds)
        self.assertEqual(sorted(p.name for p in (self.run / ".runs-view/0").iterdir()),
                         sorted(["20260101_000000_assist_codex_report", "20260102_000000_assist_claude", self.run.name]))

    def test_recorded_folders_are_read_when_the_session_starts(self):
        import run_views
        home = self.root / "home"
        (home / ".agentrun").mkdir(parents=True)
        repo = (self.root / "repo").resolve()
        later = repo / "later/.agent-runs"
        (later / "20260104_000000_assist_codex/artifacts").mkdir(parents=True)
        (home / ".agentrun/runs-folders").write_text(f"{later}\n{self.root / 'elsewhere/.agent-runs'}\n")
        holds = repo / "holds/20260101"
        holds.mkdir(parents=True)
        (home / ".agentrun/hold-folders.txt").write_text(f"{holds}\n{self.runs / '.hold/20260101'}\n")
        requests = run_views.recorded(repo, [("artifacts", str(self.runs.resolve()), ".agent-runs")], home)
        self.assertEqual(requests, [("artifacts", str(self.runs.resolve()), ".agent-runs"),
                                    ("artifacts", str(later), "later/.agent-runs"),
                                    ("empty", str(holds), "holds/20260101")])

    def test_the_launchers_own_folder_is_hidden_when_the_repository_holds_it(self):
        import run_views
        home = (self.root / "repo").resolve()  # --repo $HOME
        (home / ".agentrun").mkdir()
        (home / ".agentrun/hold-keys").mkdir()
        requests = run_views.recorded(home, [], home)
        self.assertEqual(requests, [("empty", str(home / ".agentrun"), ".agentrun")])

    def test_an_empty_view_and_a_missing_folder(self):
        args = self.views(("empty", str(self.runs), "holds"), ("artifacts", str(self.root / "gone"), "gone"))
        self.assertEqual(args, ["--bind", f"{self.run / '.runs-view/0'}:/workspace/holds:ro"])

    def test_the_view_is_made_afresh(self):
        (self.run / ".runs-view").mkdir()
        (self.run / ".runs-view/planted").symlink_to(self.root)
        self.views(("artifacts", str(self.runs), ".agent-runs"))
        self.assertFalse((self.run / ".runs-view/planted").exists())


@unittest.skipUnless(shutil.which("apptainer") and os.environ.get("AGENTRUN_LOCAL_E2E_IMAGE"),
                     "needs apptainer and AGENTRUN_LOCAL_E2E_IMAGE")
class RealContainerTests(Base):
    """The generated apptainer_exec.sh with the real Apptainer: what the agent can and cannot change."""

    PROBE = r'''
echo added >> /runs/apptainer_exec.sh && echo WROTE_SCRIPT
echo '{}' > /runs/launch.json && echo WROTE_LAUNCH
rm -f /runs/submit.sbatch && echo REMOVED_SUBMIT
echo report > /runs/artifacts/report.md && echo OWN_ARTIFACT
cat /workspace/.agent-runs/other-run/artifacts/report.md
ls -A /workspace/.agent-runs/other-run
cat /workspace/.agent-runs/other-run/home/token 2>/dev/null && echo LEAK
echo x >> /workspace/.agent-runs/other-run/artifacts/report.md 2>/dev/null && echo WROTE_OTHER
touch /workspace/.agent-runs/new 2>/dev/null && echo CREATED
true
'''

    def setUp(self):
        super().setUp()
        # Runs the real apptainer with the launcher's arguments, the test image and a probe for the agent.
        write_exe(self.bin / "apptainer", f'''#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
os.environ["PATH"] = os.environ["PATH"].split(":", 1)[1]  # the real one, after this wrapper's folder
if args == ["--version"]:
    os.execvp("apptainer", ["apptainer", "--version"])
image = next(i for i, a in enumerate(args) if a.endswith(".sif"))
os.execvp("apptainer", ["apptainer"] + args[:image] + [os.environ["AGENTRUN_LOCAL_E2E_IMAGE"], "bash", "-c",
          {self.PROBE!r}])
''')

    def test_the_trusted_files_are_read_only_and_other_runs_show_only_their_artifacts(self):
        other = self.repo / ".agent-runs/other-run"
        (other / "artifacts").mkdir(parents=True)
        (other / "artifacts/report.md").write_text("report of the other run\n")
        (other / "home").mkdir()
        (other / "home/token").write_text("SECRET\n")
        run = self.prepare()
        original = (run / "apptainer_exec.sh").read_text()
        result = self.run_batch(run)
        out = (run / "live/stdout.log").read_text() + result.stdout
        log = (run / "live/stderr.log").read_text() + result.stderr
        self.assertIn("OWN_ARTIFACT", out, log)
        self.assertIn("report of the other run", out, log)
        for word in ("WROTE_SCRIPT", "WROTE_LAUNCH", "REMOVED_SUBMIT", "LEAK", "WROTE_OTHER", "CREATED", "SECRET"):
            self.assertNotIn(word, out)
        self.assertEqual((run / "apptainer_exec.sh").read_text(), original)
        self.assertTrue((run / "submit.sbatch").exists())
        self.assertEqual((other / "artifacts/report.md").read_text(), "report of the other run\n")
        self.assertFalse((self.repo / ".agent-runs/new").exists())


if __name__ == "__main__":
    unittest.main()
