"""What an agent can write (/runs, /workspace, the session store) never steers the host side.

The review of v1.0.0 found that the host ran scripts, replayed settings and wrote files in places
the agent could change. These tests pin the defences: the trusted files are read-only in the
container and the runs folder is hidden from /workspace (checked in the generated script and,
when Apptainer is installed, for real), and host-side writes never follow a link the agent left.
"""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

os.environ.setdefault("AGENTRUN_BACKEND", "slurm")
ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "runtime/agentrun"
LAUNCHER = CORE / "agentrun"
sys.path.insert(0, str(CORE))

import host_sessions  # noqa: E402
import safe_files  # noqa: E402
import sessions  # noqa: E402


class SafeFilesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="trust boundary ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run_dir = self.root / "run"
        (self.run_dir / "live").mkdir(parents=True)
        self.secret = self.root / "outside/id_ed25519"
        self.secret.parent.mkdir()
        self.secret.write_text("PRIVATE KEY\n")

    def test_a_link_at_the_name_is_replaced_never_written_through(self):
        link = self.run_dir / "live/exit_code.txt"
        link.symlink_to(self.secret)
        safe_files.write(link, "0\n", self.run_dir)
        self.assertEqual(self.secret.read_text(), "PRIVATE KEY\n")
        self.assertFalse(link.is_symlink())
        self.assertEqual(link.read_text(), "0\n")

    def test_a_linked_folder_on_the_way_is_refused(self):
        shutil.rmtree(self.run_dir / "live")
        (self.run_dir / "live").symlink_to(self.secret.parent)
        with self.assertRaises(safe_files.UnsafePath):
            safe_files.write(self.run_dir / "live/id_ed25519", "x", self.run_dir)
        with self.assertRaises(safe_files.UnsafePath):
            safe_files.read(self.run_dir / "live/id_ed25519", self.run_dir)
        with self.assertRaises(safe_files.UnsafePath):
            safe_files.append(self.run_dir / "live/id_ed25519", "x", self.run_dir)
        self.assertEqual(self.secret.read_text(), "PRIVATE KEY\n")

    def test_reads_and_appends_refuse_a_link_at_the_name(self):
        link = self.run_dir / "live/status.json"
        link.symlink_to(self.secret)
        with self.assertRaises(safe_files.UnsafePath):
            safe_files.read(link, self.run_dir)
        with self.assertRaises(safe_files.UnsafePath):
            safe_files.append(link, "x", self.run_dir)
        self.assertEqual(self.secret.read_text(), "PRIVATE KEY\n")

    def test_prepare_run_puts_a_linked_live_aside_and_removes_links(self):
        (self.run_dir / "session.json.tmp").symlink_to(self.secret)
        shutil.rmtree(self.run_dir / "live")
        (self.run_dir / "live").symlink_to(self.secret.parent)
        changed = safe_files.prepare_run(self.run_dir)
        self.assertTrue((self.run_dir / "live").is_dir() and not (self.run_dir / "live").is_symlink())
        self.assertFalse((self.run_dir / "session.json.tmp").is_symlink())
        self.assertTrue(any("live ->" in line for line in changed))
        self.assertTrue(self.secret.exists())

    def test_finalize_and_save_do_not_follow_the_agents_links(self):
        repo = self.root / "repo"
        repo.mkdir()
        runs = repo / ".agent-runs"
        run = runs / "20260101_000000_assist_claude"
        run.mkdir(parents=True)
        (run / "live").mkdir()
        sessions.init(run, "claude", str(repo), "assist")
        bashrc = self.root / "outside/.bashrc"
        bashrc.write_text("# mine\n")
        (run / "live/exit_code.txt").symlink_to(self.secret)
        (run / "live/status.json").symlink_to(bashrc)
        (run / "session.json.tmp").symlink_to(bashrc)
        result = subprocess.run([sys.executable, str(CORE / "sessions.py"), "finalize", str(run), "--exit-code", "0"],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.secret.read_text(), "PRIVATE KEY\n")
        self.assertEqual(bashrc.read_text(), "# mine\n")
        self.assertEqual(json.loads((run / "live/status.json").read_text())["status"], "success")
        sessions.save(run, sessions.manifest(run))
        self.assertEqual(bashrc.read_text(), "# mine\n")


class LeftHomeTests(unittest.TestCase):
    """A batch job that ended without its clean-up (cancelled while waiting, a node failure)."""

    def test_the_collector_removes_the_credentials_left_in_home(self):
        import history
        with tempfile.TemporaryDirectory(prefix="left home ") as name:
            run = Path(name) / "run"
            (run / "live").mkdir(parents=True)
            (run / "home/.codex").mkdir(parents=True)
            (run / "home/.codex/auth.json").write_text("{}")
            history.remove_left_home(run)
            self.assertFalse((run / "home").exists())
            # A run whose clean-up ran keeps whatever it left (nothing, normally).
            (run / "home").mkdir()
            (run / "live/session_finished.txt").write_text("done\n")
            history.remove_left_home(run)
            self.assertTrue((run / "home").is_dir())
            # A link at home is removed, never what it points to.
            (run / "live/session_finished.txt").unlink()
            (run / "home").rmdir()
            outside = Path(name) / "outside"
            outside.mkdir()
            (outside / "keep").write_text("x")
            (run / "home").symlink_to(outside)
            history.remove_left_home(run)
            self.assertFalse((run / "home").is_symlink())
            self.assertTrue((outside / "keep").exists())


class HostSessionLinkTests(unittest.TestCase):
    """agentrun resume --host: the store is the CLIs' home in the container."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="host link ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "home"
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.runs = self.repo / ".agent-runs"
        self.ident = "11111111-2222-3333-4444-555555555555"
        folder = self.home / ".claude/projects" / host_sessions.claude_folder(self.repo)
        folder.mkdir(parents=True)
        self.claude = folder / f"{self.ident}.jsonl"
        self.claude.write_text(json.dumps({"sessionId": self.ident, "cwd": str(self.repo), "type": "user",
                                           "message": {"role": "user", "content": "hello"}}) + "\n")
        self.secret = self.home / ".ssh/id_ed25519"
        self.secret.parent.mkdir()
        self.secret.write_text("PRIVATE KEY\n")
        patcher = unittest.mock.patch.object(host_sessions, "home", lambda: self.home)
        patcher.start()
        self.addCleanup(patcher.stop)

    def copy_in_store(self, run):
        return sessions.state_dir(run, sessions.manifest(run)) / ".claude/projects/-workspace" / f"{self.ident}.jsonl"

    def test_a_link_in_the_store_is_never_copied_to_the_host(self):
        run = host_sessions.import_conversation(self.repo, self.runs, "claude", self.ident)
        copy = self.copy_in_store(run)
        copy.unlink()
        copy.symlink_to(self.secret)  # the agent points the conversation at a host secret
        with self.assertRaises(ValueError):
            host_sessions.sync_out(run)
        self.assertNotIn("PRIVATE KEY", self.claude.read_text())

    def test_a_linked_store_folder_is_never_written_through(self):
        run = host_sessions.import_conversation(self.repo, self.runs, "claude", self.ident)
        folder = self.copy_in_store(run).parent
        shutil.rmtree(folder)
        folder.symlink_to(self.secret.parent)  # .../-workspace -> ~/.ssh
        with self.claude.open("a") as stream:
            stream.write(json.dumps({"cwd": str(self.repo), "type": "user", "message": {"content": "more"}}) + "\n")
        # The store cannot be read safely, so it counts as changed: both sides moved, nothing is written.
        self.assertEqual(host_sessions.sync_in(run), "conflict")
        self.assertEqual(sorted(p.name for p in self.secret.parent.iterdir()), ["id_ed25519"])
        self.assertEqual(host_sessions.sync_out(run), "branched")

    def test_a_link_record_pointing_elsewhere_is_ignored(self):
        run = host_sessions.import_conversation(self.repo, self.runs, "claude", self.ident)
        store = sessions.state_dir(run, sessions.manifest(run))
        link = json.loads((store / host_sessions.LINK).read_text())
        link["parts"][0]["host"] = str(self.home / ".bashrc")
        (store / host_sessions.LINK).write_text(json.dumps(link))
        self.assertIsNone(host_sessions.read_link(store))
        link["parts"][0]["host"] = str(self.claude)
        link["parts"][0]["store"] = "../../../x"
        (store / host_sessions.LINK).write_text(json.dumps(link))
        self.assertIsNone(host_sessions.read_link(store))


class GeneratedScriptTests(unittest.TestCase):
    """The launch script binds the trusted files read-only and hides the runs folder."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="plan boundary ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = dict(os.environ, HOME=str(self.home))
        for key in ("AGENTRUN_SECRETS_FILE", "AGENTRUN_EXTENSIONS_FILE"):
            self.env.pop(key, None)

    def plan(self, run):
        result = subprocess.run(["bash", "-c", 'source "$1"; shift; parse_run_args --no-secrets --no-gh-broker; '
                                 'write_plan assist claude "$PWD" "" 0 00:10:00 task "$1" "" batch',
                                 "bash", str(LAUNCHER), str(run)],
                                cwd=self.root, env=self.env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return (run / "apptainer_exec.sh").read_text()

    def test_trusted_files_are_read_only_and_the_runs_folder_is_hidden(self):
        run = self.root / ".agent-runs/20260101_000000_assist_claude"
        script = self.plan(run)
        for name in ("apptainer_exec.sh", "submit.sbatch", "launch.json", "session.json", "extensions.json",
                     "saved_settings"):
            self.assertIn(name, script.split("for _agentrun_name in", 1)[1].split(";", 1)[0])
        # The runs folder is replaced by a view of the runs' artifacts when the session starts.
        views = script.split("run_views.py", 1)[1].splitlines()[0]
        self.assertIn("artifacts", views)
        self.assertIn(".agent-runs", views)
        self.assertIn("exit 1", views)  # no view, no session (the folder would be open)
        last = script.splitlines()[-1]
        self.assertLess(last.index(":/runs:rw"), last.index("AGENTRUN_HIDDEN_ARGS"))
        self.assertIn('"${AGENTRUN_PROTECTED_ARGS[@]}"', last)
        self.assertTrue((run / "saved_settings").is_dir())

    def test_a_runs_folder_outside_the_repository_needs_no_hiding(self):
        repo = self.root / "repo"
        repo.mkdir()
        run = self.root / "elsewhere/.agent-runs/20260101_000000_assist_claude"
        result = subprocess.run(["bash", "-c", 'source "$1"; shift; parse_run_args --no-secrets --no-gh-broker --repo "$2"; '
                                 'write_plan assist claude "$2" "" 0 00:10:00 task "$1" "" batch',
                                 "bash", str(LAUNCHER), str(run), str(repo)],
                                cwd=self.root, env=self.env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # Only the repository's own runs folder is asked for (left out when it does not exist).
        views = (run / "apptainer_exec.sh").read_text().split("run_views.py", 1)[1].splitlines()[0]
        self.assertNotIn("elsewhere/.agent-runs artifacts", views)
        self.assertNotIn("elsewhere/.agent-runs .agent-runs", views)

    def test_the_lock_file_is_never_opened_through_a_link(self):
        run = self.root / ".agent-runs/20260101_000000_assist_claude"
        self.plan(run)
        batch = (run / "submit.sbatch").read_text()
        self.assertIn('exec 200>>"$repo/.agentrun.lock"', batch)
        self.assertIn('if [ -L "$repo/.agentrun.lock" ]', batch)
        self.assertIn("prepare-run", batch)


class RunViewTests(unittest.TestCase):
    """run_views.py: what a session sees of a runs folder in its repository."""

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
    def test_in_a_real_container_reports_are_readable_and_nothing_else(self):
        args = self.views(("artifacts", str(self.runs), ".agent-runs"))
        script = ("cat /workspace/.agent-runs/20260101_000000_assist_codex_report/artifacts/report.md; "
                  "ls -A /workspace/.agent-runs/20260102_000000_assist_claude; "
                  "echo x >> /workspace/.agent-runs/20260102_000000_assist_claude/artifacts/report.md && echo WROTE; "
                  "touch /workspace/.agent-runs/new && echo CREATED; "
                  "cat /workspace/.agent-runs/20260102_000000_assist_claude/home/token 2>/dev/null && echo LEAK; true")
        result = subprocess.run(["apptainer", "exec", "--containall", "--cleanenv",
                                 "--bind", f"{self.root}/repo:/workspace:rw", *args,
                                 os.environ["AGENTRUN_LOCAL_E2E_IMAGE"], "bash", "-c", script],
                                capture_output=True, text=True, timeout=120)
        self.assertIn("report of 20260101_000000_assist_codex_report", result.stdout, result.stderr)
        self.assertEqual(result.stdout.splitlines()[1], "artifacts")
        for word in ("WROTE", "CREATED", "LEAK", "SECRET"):
            self.assertNotIn(word, result.stdout)
        self.assertEqual((self.runs / "20260102_000000_assist_claude/artifacts/report.md").read_text(),
                         "report of 20260102_000000_assist_claude\n")


@unittest.skipUnless(shutil.which("apptainer") and os.environ.get("AGENTRUN_LOCAL_E2E_IMAGE"),
                     "needs apptainer and AGENTRUN_LOCAL_E2E_IMAGE")
class ApptainerBindTests(unittest.TestCase):
    """The binds behave as the launcher relies on, with the real Apptainer."""

    def test_a_read_only_file_inside_a_writable_folder_cannot_be_changed(self):
        with tempfile.TemporaryDirectory(prefix="bind ") as name:
            root = Path(name)
            (root / "run").mkdir()
            (root / "empty").mkdir()
            (root / "repo/.agent-runs/other").mkdir(parents=True)
            (root / "run/apptainer_exec.sh").write_text("echo original\n")
            script = ("echo added >> /runs/apptainer_exec.sh; rm -f /runs/apptainer_exec.sh; "
                      "mv /runs/apptainer_exec.sh /runs/moved; ls -A /workspace/.agent-runs; "
                      "touch /workspace/.agent-runs/x; true")
            result = subprocess.run(
                ["apptainer", "exec", "--containall", "--cleanenv",
                 "--bind", f"{root}/repo:/workspace:rw", "--bind", f"{root}/empty:/workspace/.agent-runs:ro",
                 "--bind", f"{root}/run:/runs:rw", "--bind", f"{root}/run/apptainer_exec.sh:/runs/apptainer_exec.sh:ro",
                 os.environ["AGENTRUN_LOCAL_E2E_IMAGE"], "bash", "-c", script],
                capture_output=True, text=True, timeout=120)
            self.assertEqual((root / "run/apptainer_exec.sh").read_text(), "echo original\n", result.stderr)
            self.assertFalse((root / "run/moved").exists())
            self.assertEqual(result.stdout.strip(), "")
            self.assertEqual(sorted(p.name for p in (root / "repo/.agent-runs").iterdir()), ["other"])


if __name__ == "__main__":
    unittest.main()
