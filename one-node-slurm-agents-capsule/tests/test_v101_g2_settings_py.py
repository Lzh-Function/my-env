"""v1.0.1, G2 (settings and sessions, host side): the review findings on sessions.py,
run_settings.py, auth_sync.py and common_util.py, each pinned by the scenario it described.

The run folder (/runs), the session store and the run HOME are writable from the container, so
every check below starts from what an agent could leave there. Ported from the local-backend
branch's tests/test_fix_g2_settings_py.py to v1.0.0's single launcher (no local backend).
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "runtime/agentrun"
LAUNCHER = CORE / "agentrun"
sys.path.insert(0, str(CORE))

import auth_sync  # noqa: E402
import common_util  # noqa: E402
import run_settings  # noqa: E402
import sessions  # noqa: E402
import templates  # noqa: E402

ID = "12345678-1234-1234-1234-123456789abc"
OTHER = "22345678-1234-1234-1234-123456789abc"
SUB = "32345678-1234-1234-1234-123456789abc"


def write_jsonl(path, entries, when=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries))
    if when is not None:
        os.utime(path, (when, when))
    return path


def codex(store, ident, text, meta=None, when=None):
    payload = dict({"id": ident}, **(meta or {}))
    return write_jsonl(store / f".codex/sessions/2026/12/01/rollout-{ident}.jsonl", [
        {"type": "session_meta", "payload": payload},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                               "content": [{"type": "output_text", "text": text}]}},
    ], when)


def allocate(run):
    """The run folder as allocate_run_dir leaves it: live/exit_code.txt is there, empty."""
    run.mkdir()
    (run / "live").mkdir()
    (run / "live/exit_code.txt").write_text("")
    return run


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="g2 settings ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.parent = self.root / ".agent-runs"
        self.parent.mkdir()
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.secret = self.outside / "id_ed25519"
        self.secret.write_text("PRIVATE KEY\n")
        self.env = dict(os.environ, HOME=str(self.root / "host-home"))
        (self.root / "host-home").mkdir()
        for key in ("AGENTRUN_SECRETS_FILE", "AGENTRUN_EXTENSIONS_FILE", "AGENTRUN_TEMPLATE_DIR",
                    "AGENTRUN_BACKEND"):
            self.env.pop(key, None)

    def new_run(self, name="run-a", agent="codex", source=None):
        run = self.parent / name
        allocate(run)
        sessions.init(run, agent, str(self.root), "assist", source)
        return run, sessions.state_dir(run, sessions.manifest(run))

    def sessions_cli(self, *args, expected=0, env=None):
        result = subprocess.run([sys.executable, str(CORE / "sessions.py"), *map(str, args)],
                                capture_output=True, text=True, timeout=30, env=env or self.env)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def launcher(self, script, *args, cwd=None, env=None):
        return subprocess.run(["bash", "-c", 'source "$1"; shift; ' + script, "bash", str(LAUNCHER), *map(str, args)],
                              cwd=cwd or self.root, env=env or self.env, text=True, capture_output=True, timeout=60)


class HostWritesInTheRunFolder(Base):
    """A2-settings-sessions#0 / B-safety#2: finalize, save and init never follow the agent's links."""

    def test_finalize_and_resume_never_write_or_read_through_links(self):
        run, store = self.new_run()
        codex(store, ID, "done")
        targets = {name: self.outside / name for name in ("bashrc", "exit", "status")}
        for target in targets.values():
            target.write_text("KEEP\n")
        (run / "live/exit_code.txt").unlink()
        (run / "live/exit_code.txt").symlink_to(targets["exit"])
        (run / "live/status.json").symlink_to(targets["status"])
        (run / "live/slurm_job_id.txt").symlink_to(self.secret)  # would copy the key into status.json
        (run / "session.json.tmp").symlink_to(targets["bashrc"])
        self.sessions_cli("finalize", run, "--exit-code", "0")
        for target in targets.values():
            self.assertEqual(target.read_text(), "KEEP\n")
        self.assertEqual(self.secret.read_text(), "PRIVATE KEY\n")
        status = (run / "live/status.json").read_text()
        self.assertFalse((run / "live/status.json").is_symlink())
        self.assertNotIn("PRIVATE KEY", status)
        self.assertEqual(json.loads(status)["status"], "success")
        self.assertEqual((run / "live/exit_code.txt").read_text(), "0\n")
        self.assertEqual(sessions.manifest(run)["native_id"], ID)
        self.assertEqual((run / "session.json").stat().st_mode & 0o777, 0o600)
        # The next resume writes the source's session.json again: still not through a link.
        (run / "session.json.tmp").unlink()
        (run / "session.json.tmp").symlink_to(targets["bashrc"])
        resumed = allocate(self.parent / "run-b")
        sessions.init(resumed, "codex", str(self.root), "assist", run)
        self.assertEqual(targets["bashrc"].read_text(), "KEEP\n")
        self.assertEqual(sessions.manifest(resumed)["native_id"], ID)

    def test_a_linked_live_folder_is_refused_not_written_through(self):
        run, store = self.new_run()
        codex(store, ID, "done")
        shutil.rmtree(run / "live")
        (run / "live").symlink_to(self.outside, target_is_directory=True)
        self.sessions_cli("finalize", run, "--exit-code", "0", expected=2)
        self.assertEqual(sorted(p.name for p in self.outside.iterdir()), ["id_ed25519"])

    def test_a_session_json_replaced_by_a_link_is_not_read(self):
        run, _ = self.new_run()
        (self.outside / "session.json").write_text((run / "session.json").read_text())
        (run / "session.json").unlink()
        (run / "session.json").symlink_to(self.outside / "session.json")
        with self.assertRaises(ValueError):
            sessions.manifest(run)

    def test_the_agy_onboarding_file_is_not_written_through_a_link(self):
        first, store = self.new_run(name="agy-a", agent="antigravity")
        onboarding = store / ".gemini/antigravity-cli/cache/onboarding.json"
        self.assertTrue(json.loads(onboarding.read_text())["onboardingComplete"])
        onboarding.unlink()
        target = self.outside / "elsewhere.json"
        target.write_text("KEEP\n")
        onboarding.symlink_to(target)
        (store / ".gemini/antigravity-cli/conversations").mkdir(parents=True, exist_ok=True)
        (store / ".gemini/antigravity-cli/conversations" / (ID + ".db")).write_bytes(b"db")
        second = allocate(self.parent / "agy-b")
        sessions.init(second, "antigravity", str(self.root), "assist", first)
        self.assertEqual(target.read_text(), "KEEP\n")


class ResumeSettingsCannotBeRewritten(Base):
    """B-safety#1 / A2-settings-sessions#1: a repository changed in launch.json is not replayed."""

    def plan(self, run):
        script = ('parse_run_args --no-secrets --no-gh-broker; '
                  'write_plan assist codex "$PWD" "" 0 00:10:00 task "$1" "" batch')
        result = self.launcher(script, run)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_repository_differing_from_the_session_record_is_not_replayed(self):
        run = self.parent / "20261201_000000_assist_codex"
        self.plan(run)
        # The launcher writes both files with the same resolved repository.
        self.assertIn(str(self.root), run_settings.args(run))
        data = json.loads((run / "launch.json").read_text())
        data["options"]["repo"] = str(self.outside)  # what the wizard would not have shown
        (run / "launch.json").write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "一致しません"):
            run_settings.args(run)
        result = subprocess.run([sys.executable, str(CORE / "run_settings.py"), "resume", str(run)],
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn(str(self.outside).encode(), result.stdout)

    def test_old_runs_without_a_repository_mismatch_still_resume(self):
        run, _ = self.new_run()
        subprocess.run([sys.executable, str(CORE / "run_settings.py"), "save", str(run), f"--repo={self.root}"],
                       check=True, capture_output=True, cwd=self.root, timeout=30)
        self.assertEqual(run_settings.args(run)[:2], ["--repo", str(self.root)])
        (run / "launch.json").unlink()  # a run from before launch.json: read from its scripts
        self.assertTrue(run_settings.load(run)["legacy"])


class SharedJobResources(Base):
    """A2-settings-sessions#2: CPUs/GPUs/partition taken from a joined job are not replayed."""

    def save(self, run, *extra):
        subprocess.run([sys.executable, str(CORE / "run_settings.py"), "save", str(run), f"--repo={self.root}",
                        "--cpus=64", "--gpus=8", "--partition=hold-part", "--mem=32000M", "--time=01:00:00",
                        *extra], check=True, capture_output=True, cwd=self.root, timeout=30)

    def test_overlap_and_hold_runs_resume_with_their_own_size(self):
        # hold-v100: what v1.0.0's write_plan leaves for a run on a hold job (capsule.yaml only).
        for case, extra, capsule in (("overlap", ["--overlap-job=4242"], ""),
                                     ("hold", ["--hold-job=777"], ""),
                                     ("hold-v100", [], "overlap_job: \nhold_job: 777\n"),
                                     ("dedicated", [], "overlap_job: \nhold_job: \n")):
            with self.subTest(case=case):
                run, _ = self.new_run(name=case)
                if capsule:
                    (run / "capsule.yaml").write_text("mode: assist\n" + capsule)
                self.save(run, *extra)
                replay = run_settings.args(run)
                self.assertIn("32000M", replay)
                self.assertIn("01:00:00", replay)
                if case == "dedicated":
                    self.assertEqual(replay[replay.index("--cpus") + 1], "64")
                    self.assertEqual(replay[replay.index("--gpus") + 1], "8")
                    self.assertEqual(replay[replay.index("--partition") + 1], "hold-part")
                else:
                    for option in ("--cpus", "--gpus", "--partition"):
                        self.assertNotIn(option, replay)
        self.assertEqual(json.loads((self.parent / "hold/launch.json").read_text())["hold_job"], "777")

    def test_the_launcher_resume_asks_for_the_profile_size_not_the_hold_jobs(self):
        run, _ = self.new_run(name="hold-v100")
        (run / "capsule.yaml").write_text("mode: assist\noverlap_job: \nhold_job: 777\n")
        self.save(run)
        script = ('_RESUME_DEFAULT_GH_ENV_FILE=""; declare -A RESUME_ENV_INPUT=(); '
                  'load_resume_settings "$1" --no-gh-broker; '
                  'printf "CPUS=%s GPUS=%s PARTITION=%s MEM=%s\\n" "${CPUS:-}" "$GPUS" "${PARTITION:-}" "${MEM:-}"')
        result = self.launcher(script, run)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        line = [x for x in result.stdout.splitlines() if x.startswith("CPUS=")][-1]
        self.assertNotIn("64", line)
        self.assertNotIn("GPUS=8", line)
        self.assertNotIn("hold-part", line)
        self.assertIn("MEM=32000M", line)


class AuthSyncKeepsRefreshedTokens(Base):
    """A2-settings-sessions#3: an import does not put back a token the session already replaced."""

    def setUp(self):
        super().setUp()
        self.store = self.root / "host-home/.agentrun/auth"
        (self.store / "codex/.codex").mkdir(parents=True)
        self.store_file = self.store / "codex/.codex/auth.json"
        self.store_file.write_text('{"refresh":"R0"}')
        self.run, _ = self.new_run()
        (self.run / "home/.codex").mkdir(parents=True, exist_ok=True)
        self.home_file = self.run / "home/.codex/auth.json"
        shutil.copyfile(self.store_file, self.home_file)  # what stage_auth_file does at launch
        auth_sync.register(self.store, self.run)

    def test_a_refreshed_token_survives_an_import_of_the_old_one(self):
        self.home_file.write_text('{"refresh":"R1"}')  # the CLI refreshed it in the session
        notes = []
        self.assertEqual(auth_sync.sync(self.store, "codex", self.run, notes), [])
        self.assertEqual(self.home_file.read_text(), '{"refresh":"R1"}')
        self.assertEqual(notes, [])  # nothing new in the store: nothing to say

    def test_a_new_login_reaches_an_unchanged_session(self):
        self.store_file.write_text('{"refresh":"NEW"}')
        self.assertEqual(auth_sync.sync(self.store, "codex", self.run), ["worker HOME"])
        self.assertEqual(self.home_file.read_text(), '{"refresh":"NEW"}')
        # Delivered once: the session refreshing it afterwards is again respected.
        self.home_file.write_text('{"refresh":"NEW2"}')
        auth_sync.sync(self.store, "codex", self.run)
        self.assertEqual(self.home_file.read_text(), '{"refresh":"NEW2"}')

    def test_both_changed_keeps_the_session_and_says_so(self):
        self.home_file.write_text('{"refresh":"R1"}')
        self.store_file.write_text('{"refresh":"NEW"}')
        notes = []
        auth_sync.sync(self.store, "codex", self.run, notes)
        self.assertEqual(self.home_file.read_text(), '{"refresh":"R1"}')
        self.assertEqual(len(notes), 1)
        self.assertIn("上書きしません", notes[0])

    def test_the_sync_command_reports_what_it_kept(self):
        self.home_file.write_text('{"refresh":"R1"}')
        self.store_file.write_text('{"refresh":"NEW"}')
        result = subprocess.run([sys.executable, str(CORE / "auth_sync.py"), "sync", "--store", str(self.store),
                                 "--agent", "codex", "--run", str(self.run)],
                                capture_output=True, text=True, timeout=30,
                                env=dict(self.env, PATH="/nonexistent"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[KEPT] codex", result.stdout)
        self.assertEqual(self.home_file.read_text(), '{"refresh":"R1"}')

    def test_a_link_in_the_run_home_is_replaced_not_written_through(self):
        self.home_file.unlink()
        self.home_file.symlink_to(self.secret)
        self.store_file.write_text('{"refresh":"NEW"}')
        auth_sync.sync(self.store, "codex", self.run)
        self.assertEqual(self.secret.read_text(), "PRIVATE KEY\n")
        self.assertFalse(self.home_file.is_symlink())
        self.assertEqual(self.home_file.read_text(), '{"refresh":"NEW"}')

    def test_runs_registered_before_the_fix_are_updated_as_before(self):
        (auth_sync.delivered_dir(self.store) / (auth_sync.entry(self.run) + ".json")).unlink()
        self.home_file.write_text('{"refresh":"R1"}')
        self.store_file.write_text('{"refresh":"NEW"}')
        auth_sync.sync(self.store, "codex", self.run)
        self.assertEqual(self.home_file.read_text(), '{"refresh":"NEW"}')

    def test_the_reviewer_home_gets_a_new_login_too(self):
        reviewer = self.run / "home/.reviewer/codex/.codex/auth.json"
        reviewer.parent.mkdir(parents=True)
        shutil.copyfile(self.store_file, reviewer)
        self.store_file.write_text('{"refresh":"NEW"}')
        self.assertEqual(auth_sync.sync(self.store, "codex", self.run), ["worker HOME", "reviewer HOME"])
        self.assertEqual(self.home_file.read_text(), '{"refresh":"NEW"}')
        self.assertEqual(reviewer.read_text(), '{"refresh":"NEW"}')
        # From then on each HOME is compared with what it was given.
        reviewer.write_text('{"refresh":"REVIEWER-REFRESHED"}')
        self.store_file.write_text('{"refresh":"NEWER"}')
        notes = []
        self.assertEqual(auth_sync.sync(self.store, "codex", self.run, notes), ["worker HOME"])
        self.assertEqual(self.home_file.read_text(), '{"refresh":"NEWER"}')
        self.assertEqual(reviewer.read_text(), '{"refresh":"REVIEWER-REFRESHED"}')
        self.assertEqual(len(notes), 1)
        self.assertIn("reviewer HOME", notes[0])


class NativeConversationChoice(Base):
    """A2-settings-sessions#4: a subagent's or sidechain's conversation is not the run's own."""

    def test_a_newer_codex_subagent_or_claude_sidechain_is_not_the_runs_conversation(self):
        now = time.time()
        run, store = self.new_run()
        codex(store, ID, "main", when=now)
        codex(store, SUB, "subagent", {"source": {"subagent": {"thread_spawn": {}}},
                                       "parent_thread_id": ID}, when=now + 60)
        self.sessions_cli("finalize", run)
        self.assertEqual(sessions.manifest(run)["native_id"], ID)
        self.assertIn("codex resume " + ID, sessions.command(run))
        self.assertIn("main", sessions.describe(run)[2])
        claude_run, claude_store = self.new_run(name="run-claude", agent="claude")
        write_jsonl(claude_store / f".claude/projects/-workspace/{ID}.jsonl",
                    [{"type": "user", "sessionId": ID, "message": {"role": "user", "content": "hi"}}], now)
        write_jsonl(claude_store / f".claude/projects/-workspace/{SUB}.jsonl",
                    [{"type": "user", "sessionId": SUB, "isSidechain": True,
                      "message": {"role": "user", "content": "task"}}], now + 60)
        self.sessions_cli("finalize", claude_run)
        self.assertEqual(sessions.manifest(claude_run)["native_id"], ID)

    def test_a_run_that_recorded_a_subagent_resumes_its_parent(self):
        now = time.time()
        run, store = self.new_run()
        codex(store, ID, "main", when=now)
        codex(store, SUB, "subagent", {"source": {"subagent": {"thread_spawn": {}}},
                                       "parent_thread_id": ID}, when=now + 60)
        # What v1.0.0 recorded: the newest file, the subagent's.
        data = sessions.manifest(run)
        data.update(native_id=SUB, native_cli="codex")
        sessions.save(run, data)
        self.assertEqual(sessions.discover(run, sessions.manifest(run))["id"], ID)
        resumed = allocate(self.parent / "run-b")
        sessions.init(resumed, "codex", str(self.root), "assist", run)
        self.assertEqual(sessions.manifest(resumed)["native_id"], ID)
        # No parent recorded (a Claude sidechain): the run's latest own conversation.
        claude_run, claude_store = self.new_run(name="run-claude", agent="claude")
        now = time.time()
        write_jsonl(claude_store / f".claude/projects/-workspace/{ID}.jsonl",
                    [{"type": "user", "sessionId": ID, "message": {"role": "user", "content": "hi"}}], now + 1)
        write_jsonl(claude_store / f".claude/projects/-workspace/{SUB}.jsonl",
                    [{"type": "user", "sessionId": SUB, "isSidechain": True,
                      "message": {"role": "user", "content": "task"}}], now + 60)
        data = sessions.manifest(claude_run)
        data.update(native_id=SUB, native_cli="claude")
        sessions.save(claude_run, data)
        self.assertEqual(sessions.discover(claude_run, sessions.manifest(claude_run))["id"], ID)
        # An ID with no history at all is still not resumable.
        data.update(native_id=OTHER)
        sessions.save(claude_run, data)
        self.assertIsNone(sessions.discover(claude_run, sessions.manifest(claude_run)))


class ResumeOfARunningConversation(Base):
    """A2-settings-sessions#7: a conversation still in use is not resumed a second time."""

    def fake_squeue(self, jobs, steps=()):
        bin_dir = self.root / "bin"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "squeue").write_text(
            "#!/bin/sh\n"
            'for a in "$@"; do [ "$a" = --steps ] && { printf \'%s\\n\' ' + " ".join(steps or ["x"]) + "; exit 0; }; done\n"
            "printf '%s\\n' " + " ".join(jobs or ["x"]) + "\n")
        (bin_dir / "squeue").chmod(0o755)
        return dict(self.env, PATH=f"{bin_dir}:{os.environ['PATH']}")

    def lineage(self):
        overseer, store = self.new_run()
        codex(store, ID, "main")
        resumed = allocate(self.parent / "run-b")
        sessions.init(resumed, "codex", str(self.root), "assist", overseer)
        (resumed / "home").mkdir(exist_ok=True)
        return overseer, resumed

    def test_fields_refuses_while_the_lineage_runs_and_allows_after(self):
        overseer, resumed = self.lineage()
        (resumed / "live/slurm_job_id.txt").write_text("4242\n")
        for target in (overseer, resumed):
            result = self.sessions_cli("fields", target, expected=2, env=self.fake_squeue(["4242"]))
            self.assertIn("run-b", result.stderr)
            self.assertIn("実行中", result.stderr)
        self.sessions_cli("fields", overseer, env=self.fake_squeue(["9999"]))
        (resumed / "live/session_finished.txt").write_text("done\n")
        self.sessions_cli("fields", overseer, env=self.fake_squeue(["4242"]))

    def test_the_launcher_resume_stops_before_creating_a_run(self):
        overseer, resumed = self.lineage()
        (resumed / "live/slurm_job_id.txt").write_text("4242\n")
        before = sorted(p.name for p in self.parent.iterdir())
        result = self.launcher('command_resume "$1"', overseer.name, env=self.fake_squeue(["4242"]))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("実行中の run", result.stderr)
        self.assertEqual(sorted(p.name for p in self.parent.iterdir()), before)

    def test_slurm_unreachable_warns_and_goes_on(self):
        overseer, resumed = self.lineage()
        (resumed / "live/slurm_job_id.txt").write_text("4242\n")
        result = self.sessions_cli("fields", overseer, env=dict(self.env, PATH="/nonexistent"))
        self.assertIn("確認できませんでした", result.stderr)

    def busy(self, target, jobs, steps):
        """sessions.running_with(target) with these running jobs and steps."""
        def query(fields):
            return "".join(job + "\n" for job in jobs)

        def step_query():
            if isinstance(steps, Exception):
                raise steps
            return "".join(step + "\n" for step in steps)

        with mock.patch.object(common_util, "squeue_running", query), \
                mock.patch.object(common_util, "running_steps", step_query):
            return sessions.running_with(target, sessions.manifest(target))

    def test_a_session_on_a_hold_job_is_running_while_its_step_is(self):
        first, store = self.new_run()
        codex(store, ID, "main")
        self.sessions_cli("finalize", first, "--exit-code", "0")
        for case, marker in (("hold", ("live/hold_job.txt", "4242\n")),
                             ("hold-interactive", ("capsule.yaml", "mode: assist\noverlap_job: \nhold_job: 4242\n")),
                             ("overlap", ("capsule.yaml", "mode: assist\noverlap_job: 4242\nhold_job: \n"))):
            with self.subTest(case=case):
                run = allocate(self.parent / ("run-" + case))
                sessions.init(run, "codex", str(self.root), "assist", first)
                (run / "home").mkdir(exist_ok=True)
                (run / "live/slurm_job_id.txt").write_text("4242\n")
                (run / marker[0]).write_text(marker[1])
                # The session's step is gone (its launcher died, home was left): the job runs on.
                (run / "live/slurm_step_id.txt").write_text("3\n")
                self.assertEqual(self.busy(first, ["4242"], ["4242.1", "4242.batch"]), [])
                self.assertEqual(self.busy(first, ["4242"], ["4242.3"]), [f"run-{case}（job 4242 の step 3）"])
                # Slurm cannot be asked: not counted (resume warns and goes on).
                self.assertEqual(self.busy(first, ["4242"], RuntimeError("squeue failed")), [])
                # Not started yet (a queued hold run has no step): the running job stands for it.
                (run / "live/slurm_step_id.txt").write_text("")
                self.assertEqual(self.busy(first, ["4242"], []), [f"run-{case}（job 4242）"])
                (run / "live/session_finished.txt").write_text("done\n")
        # A batch run queued in a hold job: no job ID of its own yet, the hold job stands for it.
        run = allocate(self.parent / "run-queued")
        sessions.init(run, "codex", str(self.root), "assist", first)
        (run / "home").mkdir(exist_ok=True)
        (run / "live/slurm_job_id.txt").write_text("")
        (run / "live/hold_job.txt").write_text("4242\n")
        self.assertEqual(self.busy(first, ["4242"], []), ["run-queued（job 4242）"])
        (run / "live/session_finished.txt").write_text("done\n")
        # A dedicated job is checked by its job ID, whatever step it recorded.
        run = allocate(self.parent / "run-dedicated")
        sessions.init(run, "codex", str(self.root), "assist", first)
        (run / "home").mkdir(exist_ok=True)
        (run / "live/slurm_job_id.txt").write_text("5151\n")
        (run / "live/slurm_step_id.txt").write_text("0\n")
        self.assertEqual(self.busy(first, ["5151"], []), ["run-dedicated（job 5151）"])
        self.assertEqual(self.busy(first, [], ["5151.0"]), [])

    def fake_queue(self, lines):
        """squeue that lists these "JOBID|NAME" lines for the queued-jobs query and nothing else."""
        bin_dir = self.root / "bin"
        bin_dir.mkdir(exist_ok=True)
        listing = "".join(line + "\n" for line in lines)
        (bin_dir / "squeue-queue.txt").write_text(listing)
        (bin_dir / "squeue").write_text(
            "#!/bin/sh\n"
            'for a in "$@"; do case "$a" in --format=%A\\|%j) cat "$(dirname "$0")/squeue-queue.txt"; exit 0;; esac; done\n'
            "exit 0\n")
        (bin_dir / "squeue").chmod(0o755)
        return dict(self.env, PATH=f"{bin_dir}:{os.environ['PATH']}")

    def waiting(self, target, queued):
        """sessions.running_with(target) while these "JOBID|NAME" jobs are queued and nothing runs."""
        def query():
            if isinstance(queued, Exception):
                raise queued
            return "".join(line + "\n" for line in queued)

        with mock.patch.object(common_util, "squeue_running", lambda fields: ""), \
                mock.patch.object(common_util, "running_steps", lambda: ""), \
                mock.patch.object(common_util, "queued_jobs", query), \
                mock.patch.dict(os.environ, AGENTRUN_HISTORY_DIR=str(self.root / "history")):
            return sessions.running_with(target, sessions.manifest(target))

    def test_an_interactive_resume_waiting_for_its_job_counts_as_running(self):
        overseer, resumed = self.lineage()
        # The launcher empties live/slurm_job_id.txt; the job writes it only when it starts.
        (resumed / "live/slurm_job_id.txt").write_text("")
        self.assertEqual(self.waiting(overseer, ["777|agentrun-run-b"]), ["run-b（job 777、開始待ちまたは実行中）"])
        # Another run's job, or none queued (the srun was cancelled): not this run.
        self.assertEqual(self.waiting(overseer, ["778|agentrun-run-c", "779|agentrun-assist-codex"]), [])
        self.assertEqual(self.waiting(overseer, []), [])
        # Slurm cannot be asked: not counted, with a warning.
        with mock.patch("sys.stderr") as stderr:
            self.assertEqual(self.waiting(overseer, RuntimeError("squeue failed")), [])
        self.assertIn("開始待ちのジョブを確認できませんでした", "".join(c.args[0] for c in stderr.write.call_args_list))
        (resumed / "live/session_finished.txt").write_text("done\n")
        self.assertEqual(self.waiting(overseer, ["777|agentrun-run-b"]), [])

    def test_a_batch_resume_waiting_for_its_job_counts_as_running(self):
        overseer, resumed = self.lineage()
        (resumed / "live/slurm_job_id.txt").write_text("")
        from history_export import archive_key
        record = self.root / "history/jobs" / (archive_key(resumed.parent, resumed.name) + ".json")
        record.parent.mkdir(parents=True)
        record.write_text(json.dumps({"run_id": resumed.name, "job_ref": "888;cluster", "status": "watching"}))
        # A batch job is named agentrun-<mode>-<agent>: the ID sbatch returned identifies it.
        self.assertEqual(self.waiting(overseer, ["888|agentrun-assist-codex"]), ["run-b（job 888、開始待ちまたは実行中）"])
        self.assertEqual(self.waiting(overseer, ["889|agentrun-assist-codex"]), [])
        # A record of a run queued in a hold job names the hold job: live/hold_job.txt covers it.
        record.write_text(json.dumps({"run_id": resumed.name, "job_ref": "888", "hold": True}))
        self.assertEqual(self.waiting(overseer, ["888|agentrun-hold"]), [])

    def test_fields_and_the_launcher_stop_while_the_resumed_job_waits(self):
        overseer, resumed = self.lineage()
        (resumed / "live/slurm_job_id.txt").write_text("")
        env = self.fake_queue(["777|agentrun-run-b"])
        result = self.sessions_cli("fields", overseer, expected=2, env=env)
        self.assertIn("run-b（job 777、開始待ちまたは実行中）", result.stderr)
        before = sorted(p.name for p in self.parent.iterdir())
        result = self.launcher('command_resume "$1"', overseer.name, env=env)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("実行中の run", result.stderr)
        self.assertEqual(sorted(p.name for p in self.parent.iterdir()), before)
        self.sessions_cli("fields", overseer, env=self.fake_queue(["778|agentrun-run-c"]))

    def test_the_step_query_asks_squeue_for_steps(self):
        env = self.fake_squeue(["4242"], ["4242.3", "4242.batch"])
        with mock.patch.dict(os.environ, PATH=env["PATH"]):
            self.assertEqual(common_util.running_steps().split(), ["4242.3", "4242.batch"])


class SavedAgentSettings(Base):
    """A2-settings-sessions#5: a resume keeps the person's settings, not the guards the session removed."""

    def generated(self, run, agent, mode="assist"):
        result = self.launcher('generate_container_config "$1" "$2" "$3"', run, agent, mode)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads((run / "container_config/settings.json").read_text())

    def test_removed_hooks_and_denies_do_not_carry_over(self):
        for agent, preference in (("claude", ("effortLevel", "medium")), ("antigravity", ("model", "Fixture A"))):
            with self.subTest(agent=agent):
                source, _ = self.new_run(name="source-" + agent, agent=agent)
                saved = self.generated(source, agent)
                saved["permissions"]["deny"] = ["Bash(git push *)"] if agent == "claude" else []
                saved.pop("hooks", None)
                saved["disableAllHooks"] = True
                if agent == "claude":
                    saved["allowManagedHooksOnly"] = True
                else:
                    saved["enableTerminalSandbox"] = not saved.get("enableTerminalSandbox")
                saved[preference[0]] = preference[1]
                saved["permissions"]["allow"] = saved["permissions"].get("allow", []) + ["Bash(make *)"]  # /permissions
                saved["statusLine"] = {"type": "command", "command": "echo mine"}
                (source / "saved_settings").mkdir()
                (source / "saved_settings/settings.json").write_text(json.dumps(saved))
                destination = self.parent / ("dest-" + agent)
                destination.mkdir()
                current = self.generated(destination, agent)
                run_settings.restore(source, destination)
                restored = json.loads((destination / "home" / run_settings.CONFIG[agent]).read_text())
                # The person's own changes stay; the guards are the current ones again.
                self.assertEqual(restored[preference[0]], preference[1])
                self.assertIn("Bash(make *)", restored["permissions"]["allow"])
                self.assertEqual(restored["statusLine"]["command"], "echo mine")
                self.assertNotIn("disableAllHooks", restored)
                self.assertNotIn("allowManagedHooksOnly", restored)
                self.assertEqual(restored.get("hooks"), current.get("hooks"))
                self.assertEqual(restored.get("enableTerminalSandbox"), current.get("enableTerminalSandbox"))
                self.assertNotIn("Bash(git push *)", restored["permissions"]["deny"])
                for rule in current["permissions"].get("deny", []):
                    self.assertIn(rule, restored["permissions"]["deny"])
                self.assertEqual(restored, json.loads((destination / "container_config/settings.json").read_text()))
                if agent == "claude":
                    self.assertIn("~/.claude/hooks/check_login_node.py", json.dumps(restored["hooks"]))
                    self.assertIn("Bash(sudo *)", restored["permissions"]["deny"])

    def test_codex_config_is_carried_over_as_saved(self):
        source, _ = self.new_run(name="source-codex")
        (source / "saved_settings").mkdir()
        (source / "saved_settings/config.toml").write_text('model = "mine"\n')
        destination = self.parent / "dest-codex"
        destination.mkdir()
        run_settings.restore(source, destination)
        self.assertEqual((destination / "home/.codex/config.toml").read_text(), 'model = "mine"\n')


class BindDestination(Base):
    """A2-settings-sessions#6: `--bind /data/proj` resumes at /data/proj, even through a link."""

    def test_a_bind_without_destination_keeps_the_path_as_written(self):
        real = self.root / "gpfs/data/proj"
        real.mkdir(parents=True)
        (self.root / "data").symlink_to(self.root / "gpfs/data", target_is_directory=True)
        self.assertEqual(run_settings.bind(str(self.root / "data/proj"), self.root),
                         f"{real}:{self.root / 'data/proj'}")
        self.assertEqual(run_settings.bind("data/proj", self.root), f"{real}:{self.root / 'data/proj'}")
        self.assertEqual(run_settings.bind(f"{self.root / 'data/proj'}:/data:ro", self.root), f"{real}:/data:ro")
        plain = self.root / "plain"
        plain.mkdir()
        self.assertEqual(run_settings.bind(str(plain), self.root), f"{plain}:{plain}")

    def test_a_resume_replays_the_same_mount_and_an_override_replaces_it(self):
        real = self.root / "gpfs/data/proj"
        real.mkdir(parents=True)
        (self.root / "data").symlink_to(self.root / "gpfs/data", target_is_directory=True)
        repo = self.root / "repo"
        (repo / "inside").mkdir(parents=True)
        (repo / "link").symlink_to(repo / "inside", target_is_directory=True)
        run = allocate(self.parent / "run-bind")
        sessions.init(run, "codex", str(repo), "assist")
        written = str(self.root / "data/proj")
        subprocess.run([sys.executable, str(CORE / "run_settings.py"), "save", str(run), f"--repo={repo}",
                        f"--bind={written}", f"--bind={repo / 'link'}"],
                       check=True, capture_output=True, cwd=self.root, timeout=30)
        self.assertEqual(json.loads((run / "launch.json").read_text())["binds"],
                         [f"{real}:{written}", f"{repo / 'inside'}:{repo / 'link'}"])
        replay = run_settings.args(run)
        # Replayed as written (the same mount); a path in the repository keeps its resolved source.
        self.assertIn(written, replay)
        self.assertIn(f"{repo / 'inside'}:{repo / 'link'}", replay)
        binds = [replay[i + 1] for i, word in enumerate(replay) if word == "--bind"]
        options = [part for spec in binds for part in ("--bind", spec)] + ["--bind", written]
        result = self.launcher('parse_run_args --no-secrets --no-gh-broker "$@"; printf "%s\\n" "${EXTRA_BINDS[@]}"',
                               *options)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines().count(written), 1, result.stdout)
        self.assertNotIn(f"{real}:{written}", result.stdout.splitlines())
        # The link now leads elsewhere: the saved source is kept, not the new target.
        (self.root / "data").unlink()
        (self.root / "data").symlink_to(self.outside, target_is_directory=True)
        self.assertIn(f"{real}:{written}", run_settings.args(run))

    def test_binds_saved_by_v1_0_0_replay_unchanged(self):
        real = self.root / "gpfs/data/proj"
        real.mkdir(parents=True)
        run, _ = self.new_run()
        subprocess.run([sys.executable, str(CORE / "run_settings.py"), "save", str(run), f"--repo={self.root}"],
                       check=True, capture_output=True, cwd=self.root, timeout=30)
        data = json.loads((run / "launch.json").read_text())
        data["binds"] = [f"{real}:{real}", f"{real}:/data:ro"]
        (run / "launch.json").write_text(json.dumps(data))
        replay = run_settings.args(run)
        self.assertEqual([replay[i + 1] for i, w in enumerate(replay) if w == "--bind"],
                         [f"{real}:{real}", f"{real}:/data:ro"])


class TemplatesFromSharedRuns(Base):
    """A2-settings-sessions#2 through templates.from_run, which uses run_settings.args."""

    def test_a_template_from_a_hold_run_leaves_the_size_to_the_profile(self):
        run, _ = self.new_run(name="20261201_000000_assist_codex")
        (run / "capsule.yaml").write_text("mode: assist\noverlap_job: \nhold_job: 777\n")
        subprocess.run([sys.executable, str(CORE / "run_settings.py"), "save", str(run), f"--repo={self.root}",
                        "--cpus=64", "--gpus=8", "--mem=16G"], check=True, capture_output=True, cwd=self.root,
                       timeout=30)
        args = templates.from_run(run)["args"]
        self.assertNotIn("--cpus", args)
        self.assertNotIn("--gpus", args)
        self.assertIn("16G", args)


if __name__ == "__main__":
    unittest.main()
