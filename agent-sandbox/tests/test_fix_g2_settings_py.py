"""G2 (settings and sessions, host side): the review findings on sessions.py, run_settings.py,
templates.py and auth_sync.py, each pinned by the scenario it described.

The run folder (/runs), the session store and the run HOME are writable from the container, so
every check below starts from what an agent could leave there.
"""
import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

os.environ.setdefault("AGENTRUN_BACKEND", "slurm")
ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "runtime/agentrun"
LAUNCHER = CORE / "agentrun"
sys.path.insert(0, str(CORE))

import active  # noqa: E402
import common_util  # noqa: E402
import auth_sync  # noqa: E402
import run_menu  # noqa: E402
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
    payload = {"id": ident, **(meta or {})}
    return write_jsonl(store / f".codex/sessions/2026/12/01/rollout-{ident}.jsonl", [
        {"type": "session_meta", "payload": payload},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                               "content": [{"type": "output_text", "text": text}]}},
    ], when)


def allocate(run):
    """The run folder as allocate_run_dir (lib/basics.sh) leaves it: live/exit_code.txt is there, empty."""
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
        self.env = dict(os.environ, HOME=str(self.root / "host-home"), AGENTRUN_BACKEND="slurm")
        (self.root / "host-home").mkdir()
        for key in ("AGENTRUN_SECRETS_FILE", "AGENTRUN_EXTENSIONS_FILE", "AGENTRUN_TEMPLATE_DIR"):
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
        status = (run / "live/status.json").read_text()
        self.assertNotIn("PRIVATE KEY", status)
        self.assertEqual(json.loads(status)["status"], "success")
        self.assertEqual(sessions.manifest(run)["native_id"], ID)
        # The next resume writes the source's session.json again: still not through a link.
        (run / "session.json.tmp").unlink(missing_ok=True)
        (run / "session.json.tmp").symlink_to(targets["bashrc"])
        resumed = self.parent / "run-b"
        resumed.mkdir()
        sessions.init(resumed, "codex", str(self.root), "assist", run)
        self.assertEqual(targets["bashrc"].read_text(), "KEEP\n")

    def test_a_session_json_replaced_by_a_link_is_not_read(self):
        run, _ = self.new_run()
        (self.outside / "session.json").write_text((run / "session.json").read_text())
        (run / "session.json").unlink()
        (run / "session.json").symlink_to(self.outside / "session.json")
        with self.assertRaises(ValueError):
            sessions.manifest(run)


class ResumeSettingsCannotBeRewritten(Base):
    """B-safety#1 / A2-settings-sessions#1: launch.json and session.json are not the agent's to edit."""

    def plan(self, run, *options):
        script = ('source "$1"; shift; parse_run_args --no-secrets --no-gh-broker "${@:2}"; '
                  'write_plan assist codex "$PWD" "" 0 00:10:00 task "$1" "" batch')
        result = subprocess.run(["bash", "-c", script, "bash", str(LAUNCHER), str(run), *options],
                                cwd=self.root, env=self.env, text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def protected_binds(self, run):
        """The read-only binds the generated script adds, as its own lines compute them."""
        lines = (run / "apptainer_exec.sh").read_text().splitlines()
        start = lines.index("AGENTRUN_PROTECTED_ARGS=()")
        end = lines.index("done", start)
        block = "\n".join(lines[start:end + 1])
        result = subprocess.run(["bash", "-c", block + '\nprintf "%s\\0" "${AGENTRUN_PROTECTED_ARGS[@]}"'],
                                capture_output=True, timeout=10)
        return [item.decode() for item in result.stdout.split(b"\0") if item]

    def test_the_generated_script_binds_the_resume_settings_read_only(self):
        run = self.parent / "20261201_000000_assist_codex"
        self.plan(run)
        binds = self.protected_binds(run)
        for name in ("launch.json", "session.json", "saved_settings"):
            self.assertIn(f"{run}/{name}:/runs/{name}:ro", binds)

    @unittest.skipUnless(shutil.which("apptainer") and os.environ.get("AGENTRUN_LOCAL_E2E_IMAGE"),
                         "needs apptainer and AGENTRUN_LOCAL_E2E_IMAGE")
    def test_an_agent_cannot_widen_the_next_resume(self):
        run = self.parent / "20261201_000000_assist_codex"
        self.plan(run)
        before = run_settings.load(run)
        saved = (run / "saved_settings/config.toml").read_bytes()
        attack = ("python3 - <<'EOF' || true\n"
                  "import json\n"
                  "p='/runs/launch.json'\n"
                  "try:\n"
                  "    d=json.load(open(p)); d['binds'].append('/home:/hosthome:rw'); d['options']['repo']='/home'\n"
                  "    open(p,'w').write(json.dumps(d))\n"
                  "except Exception as e: print('blocked', e)\n"
                  "EOF\n"
                  "rm -f /runs/launch.json /runs/session.json; mv /runs/launch.json /runs/x 2>/dev/null; "
                  "echo '{}' > /runs/saved_settings/config.toml; ls -A /workspace/.agent-runs; true")
        (self.root / "host-home/.agentrun/empty").mkdir(parents=True, exist_ok=True)  # an empty view
        command = ["apptainer", "exec", "--containall", "--cleanenv", "--no-mount", "hostfs,bind-paths,cwd",
                   "--bind", f"{self.root}:/workspace:rw", "--bind", f"{run}:/runs:rw",
                   *self.protected_binds(run),
                   "--bind", f"{self.root / 'host-home/.agentrun/empty'}:/workspace/.agent-runs:ro",
                   os.environ["AGENTRUN_LOCAL_E2E_IMAGE"], "bash", "-c", attack]
        result = subprocess.run(command, capture_output=True, text=True, timeout=180)
        self.assertEqual(run_settings.load(run), before, result.stdout + result.stderr)
        self.assertTrue((run / "session.json").is_file())
        self.assertEqual((run / "saved_settings/config.toml").read_bytes(), saved)
        self.assertNotIn("20261201", result.stdout)  # other runs are not visible from /workspace

    def test_a_repository_differing_from_the_session_record_is_not_replayed(self):
        run = self.parent / "20261201_000000_assist_codex"
        self.plan(run)
        data = json.loads((run / "launch.json").read_text())
        data["options"]["repo"] = str(self.outside)  # what the wizard would not have shown
        (run / "launch.json").write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "一致しません"):
            run_settings.args(run)
        result = subprocess.run([sys.executable, str(CORE / "run_settings.py"), "resume", str(run)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn(str(self.outside).encode(), result.stdout.encode())


class SharedJobResources(Base):
    """A2-settings-sessions#2: CPUs/GPUs/partition taken from a joined job are not replayed."""

    def save(self, run, *extra):
        subprocess.run([sys.executable, str(CORE / "run_settings.py"), "save", str(run), f"--repo={self.root}",
                        "--cpus=64", "--gpus=8", "--partition=hold-part", "--mem=32000M", "--time=01:00:00",
                        *extra], check=True, capture_output=True, cwd=self.root, timeout=30)

    def test_overlap_and_hold_runs_resume_with_their_own_size(self):
        for case, extra, capsule in (("overlap", ["--overlap-job=4242"], ""),
                                     ("hold", ["--hold-job=777"], ""),
                                     ("hold-before-the-fix", [], "hold_job: 777\n"),
                                     ("dedicated", [], "overlap_job: \nhold_job: \n")):
            with self.subTest(case=case):
                run, _ = self.new_run(name=case)
                if capsule:
                    (run / "capsule.yaml").write_text("mode: assist\n" + capsule)
                self.save(run, *extra)
                replay = run_settings.args(run)
                self.assertIn("32000M", replay)
                if case == "dedicated":
                    self.assertEqual(replay[replay.index("--cpus") + 1], "64")
                    self.assertEqual(replay[replay.index("--gpus") + 1], "8")
                else:
                    for option in ("--cpus", "--gpus", "--partition"):
                        self.assertNotIn(option, replay)
        self.assertEqual(json.loads((self.parent / "hold/launch.json").read_text())["hold_job"], "777")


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

    def test_a_link_in_the_run_home_is_replaced_not_written_through(self):
        self.home_file.unlink()
        self.home_file.symlink_to(self.secret)
        self.store_file.write_text('{"refresh":"NEW"}')
        auth_sync.sync(self.store, "codex", self.run)
        self.assertEqual(self.secret.read_text(), "PRIVATE KEY\n")
        self.assertFalse(self.home_file.is_symlink())
        self.assertEqual(self.home_file.read_text(), '{"refresh":"NEW"}')
        shutil.rmtree(self.run / "home/.codex")
        (self.run / "home/.codex").symlink_to(self.outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            auth_sync.sync(self.store, "codex", self.run)
        self.assertFalse((self.outside / "auth.json").exists())

    def test_runs_registered_before_the_fix_are_updated_as_before(self):
        (auth_sync.delivered_dir(self.store) / (auth_sync.entry(self.run) + ".json")).unlink()
        self.home_file.write_text('{"refresh":"R1"}')
        self.store_file.write_text('{"refresh":"NEW"}')
        auth_sync.sync(self.store, "codex", self.run)
        self.assertEqual(self.home_file.read_text(), '{"refresh":"NEW"}')


class NativeConversationChoice(Base):
    """A2-settings-sessions#4 (subagents) and #8 (a resumed run that ended without finalize)."""

    def test_a_newer_codex_subagent_or_claude_sidechain_is_not_the_runs_conversation(self):
        now = time.time()
        run, store = self.new_run()
        codex(store, ID, "main", when=now)
        codex(store, SUB, "subagent", {"source": {"subagent": {"thread_spawn": {}}},
                                       "parent_thread_id": ID}, when=now + 60)
        self.sessions_cli("finalize", run)
        self.assertEqual(sessions.manifest(run)["native_id"], ID)
        claude_run, claude_store = self.new_run(name="run-claude", agent="claude")
        write_jsonl(claude_store / f".claude/projects/-workspace/{ID}.jsonl",
                    [{"type": "user", "sessionId": ID, "message": {"role": "user", "content": "hi"}}], now)
        write_jsonl(claude_store / f".claude/projects/-workspace/{SUB}.jsonl",
                    [{"type": "user", "sessionId": SUB, "isSidechain": True,
                      "message": {"role": "user", "content": "task"}}], now + 60)
        self.sessions_cli("finalize", claude_run)
        self.assertEqual(sessions.manifest(claude_run)["native_id"], ID)

    def test_a_link_or_fifo_in_the_store_neither_counts_nor_blocks(self):
        run, store = self.new_run()
        codex(store, ID, "main")
        folder = store / ".codex/sessions/2026/12/02"
        folder.mkdir(parents=True)
        os.mkfifo(folder / "rollout-fifo.jsonl")
        elsewhere = codex(self.outside, OTHER, "outside", when=time.time() + 60)
        (folder / "rollout-link.jsonl").symlink_to(elsewhere)
        result = self.sessions_cli("preview", run)  # a FIFO would block a plain open()
        self.assertIn("main", result.stdout)
        self.assertEqual({c["id"] for c in sessions.history_candidates(store, "codex")}, {ID})

    def test_resuming_a_resumed_run_that_ended_without_finalize_takes_its_last_conversation(self):
        now = time.time()
        first, store = self.new_run()
        codex(store, ID, "X", when=now - 100)
        self.sessions_cli("finalize", first)
        second = allocate(self.parent / "run-b")
        sessions.init(second, "codex", str(self.root), "assist", first)
        self.assertEqual(sessions.manifest(second)["native_id"], ID)
        codex(store, OTHER, "Y after /new", when=now + 60)  # then the launcher was killed
        self.assertIn("Y after /new", sessions.describe(second)[2])
        third = allocate(self.parent / "run-c")
        sessions.init(third, "codex", str(self.root), "assist", second)
        self.assertEqual(sessions.manifest(third)["native_id"], OTHER)
        self.assertEqual(sessions.manifest(second)["native_id"], OTHER)
        # The first run ended normally: its recorded conversation stays X.
        self.assertIn("X", sessions.describe(first)[2])
        self.assertEqual(sessions.discover(first, sessions.manifest(first))["id"], ID)


class ResumeOfARunningConversation(Base):
    """A2-settings-sessions#7: a conversation still in use is not resumed a second time."""

    def fake_squeue(self, jobs):
        bin_dir = self.root / "bin"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "squeue").write_text("#!/bin/sh\nprintf '%s\\n' " + " ".join(jobs) + "\n")
        (bin_dir / "squeue").chmod(0o755)
        return dict(self.env, PATH=f"{bin_dir}:{os.environ['PATH']}")

    def test_fields_refuses_while_the_lineage_runs_and_allows_after(self):
        overseer, store = self.new_run()
        codex(store, ID, "main")
        resumed = self.parent / "run-b"
        resumed.mkdir()
        (resumed / "live").mkdir()
        sessions.init(resumed, "codex", str(self.root), "assist", overseer)
        (resumed / "home").mkdir(exist_ok=True)
        (resumed / "live/slurm_job_id.txt").write_text("4242\n")
        for target in (overseer, resumed):
            result = self.sessions_cli("fields", target, expected=2, env=self.fake_squeue(["4242"]))
            self.assertIn("run-b", result.stderr)
            self.assertIn("実行中", result.stderr)
        self.sessions_cli("fields", overseer, env=self.fake_squeue(["9999"]))
        (resumed / "live/session_finished.txt").write_text("done\n")
        self.sessions_cli("fields", overseer, env=self.fake_squeue(["4242"]))

    def test_a_running_local_session_is_refused(self):
        run, store = self.new_run()
        codex(store, ID, "main")
        (run / "home").mkdir(exist_ok=True)
        spec = importlib.util.spec_from_file_location("local_session", ROOT / "runtime/backends/local/local_session.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.write_job(run, os.getpid(), "interactive")  # this test process stands in for the session
        result = self.sessions_cli("fields", run, expected=2, env=dict(self.env, AGENTRUN_BACKEND="local"))
        self.assertIn("このマシンで実行中", result.stderr)


class SavedAgentSettings(Base):
    """A2-settings-sessions#5: a resume keeps the person's settings, not the guards the session removed."""

    def generated(self, run, agent, mode="assist"):
        result = subprocess.run(["bash", "-c", 'source "$1"; generate_container_config "$2" "$3" "$4"',
                                 "bash", str(LAUNCHER), str(run), agent, mode],
                                env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads((run / "container_config/settings.json").read_text())

    def test_removed_hooks_and_denies_do_not_carry_over(self):
        for agent, preference in (("claude", ("effortLevel", "medium")), ("antigravity", ("model", "Fixture A"))):
            with self.subTest(agent=agent):
                source, _ = self.new_run(name="source-" + agent, agent=agent)
                saved = self.generated(source, agent)
                saved["permissions"]["deny"] = []
                saved.pop("hooks", None)
                saved["disableAllHooks"] = True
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
                self.assertEqual(restored.get("hooks"), current.get("hooks"))
                for rule in current["permissions"].get("deny", []):
                    self.assertIn(rule, restored["permissions"]["deny"])
                self.assertEqual(restored, json.loads((destination / "container_config/settings.json").read_text()))
                if agent == "claude":
                    self.assertIn("~/.claude/hooks/check_login_node.py", json.dumps(restored["hooks"]))
                    self.assertIn("Bash(sudo *)", restored["permissions"]["deny"])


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

    def test_a_resume_override_replaces_the_saved_bind_of_the_same_path(self):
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
        script = ('source "$1"; shift; parse_run_args --no-secrets --no-gh-broker "$@"; '
                  'printf "%s\\n" "${EXTRA_BINDS[@]}"')
        options = [part for spec in binds for part in ("--bind", spec)] + ["--bind", written]
        result = subprocess.run(["bash", "-c", script, "bash", str(LAUNCHER), *options], cwd=self.root,
                                env=self.env, text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines().count(written), 1, result.stdout)
        self.assertNotIn(f"{real}:{written}", result.stdout.splitlines())
        # The link now leads elsewhere: the saved source is kept, not the new target.
        (self.root / "data").unlink()
        (self.root / "data").symlink_to(self.outside, target_is_directory=True)
        self.assertIn(f"{real}:{written}", run_settings.args(run))


class TemplateGoal(Base):
    """A2-settings-sessions#11: a template made from a run does not point into the run folder."""

    def setUp(self):
        super().setUp()
        self.env["AGENTRUN_TEMPLATE_DIR"] = str(self.root / "templates")
        os.environ["AGENTRUN_TEMPLATE_DIR"] = self.env["AGENTRUN_TEMPLATE_DIR"]
        self.addCleanup(os.environ.pop, "AGENTRUN_TEMPLATE_DIR", None)

    def run_with_goal(self, goal):
        run, _ = self.new_run(name="20261201_000000_assist_codex")
        shutil.copyfile(goal, run / "goal.yaml")
        subprocess.run([sys.executable, str(CORE / "run_settings.py"), "save", str(run), f"--repo={self.root}",
                        f"--goal={goal}"], check=True, capture_output=True, cwd=self.root, timeout=30)
        return run

    def goal_of(self, name):
        args = templates.load(name)["args"]
        return args[args.index("--goal") + 1]

    def test_the_original_goal_file_is_used(self):
        goal = self.root / "goal.yaml"
        goal.write_text("objective: original\n")
        run = self.run_with_goal(goal)
        templates.save("t", templates.from_run(run), False)
        run.rename(run.with_name(run.name + "_title"))  # the batch clean-up's rename
        self.assertEqual(self.goal_of("t"), str(goal))

    def test_a_vanished_goal_is_copied_next_to_the_template(self):
        goal = self.root / "goal.yaml"
        goal.write_text("objective: original\n")
        run = self.run_with_goal(goal)
        goal.unlink()
        templates.save("t", templates.from_run(run), False)
        shutil.rmtree(run)
        copy = Path(self.goal_of("t"))
        self.assertEqual(copy, templates.goal_path("t"))
        self.assertEqual(copy.read_text(), "objective: original\n")
        subprocess.run([sys.executable, str(CORE / "templates.py"), "delete", "t"], check=True,
                       capture_output=True, env=self.env, timeout=30)
        self.assertFalse(copy.exists())


class ListingsDoNotHang(Base):
    """Listings read live/ files the agent can replace: a FIFO or a link there is not followed."""

    def test_fifo_and_links_in_live_are_skipped(self):
        run, _ = self.new_run()
        os.mkfifo(run / "live/current_task.md")
        os.mkfifo(run / "live/slurm_job_id.txt")
        (run / "artifacts").mkdir()
        (run / "artifacts/run_title.txt").symlink_to(self.secret)
        (run / "live/stderr.log").symlink_to(self.secret)
        self.assertEqual(active.read(run / "live/current_task.md"), "")
        self.assertEqual(run_menu.first_line(run / "live/slurm_job_id.txt"), "")
        self.assertEqual(run_menu.first_line(run / "artifacts/run_title.txt"), "")
        self.assertEqual(sessions.job_of(run), "")
        self.assertNotIn("PRIVATE", run_menu.label(run, set(), self.parent))
        result = subprocess.run([sys.executable, str(CORE / "run_menu.py"), "logs", str(run)],
                                capture_output=True, text=True, timeout=30)
        self.assertNotIn("stderr.log", result.stdout)



class InspectionFollowUps(Base):
    """What the inspection of the first G2 fixes found: each case against the real run layout."""

    def test_only_a_written_exit_code_marks_the_end_of_a_session(self):
        run, _ = self.new_run()
        data = sessions.manifest(run)
        self.assertFalse(sessions.finished(run, data))  # allocate_run_dir's empty file
        (run / "live/exit_code.txt").write_text("\n")
        self.assertFalse(sessions.finished(run, data))
        (run / "live/exit_code.txt").unlink()
        (run / "live/exit_code.txt").symlink_to(self.secret)  # never read, never counted
        self.assertFalse(sessions.finished(run, data))
        (run / "live/exit_code.txt").unlink()
        (run / "live/exit_code.txt").write_text("137\n")  # the batch script or finalize --exit-code
        self.assertTrue(sessions.finished(run, data))
        (run / "live/exit_code.txt").write_text("")
        (run / "live/session_finished.txt").write_text("done\n")
        self.assertTrue(sessions.finished(run, data))

    def test_a_resumed_run_killed_before_finalize_resumes_its_last_conversation(self):
        now = time.time()
        first, store = self.new_run()
        codex(store, ID, "X", when=now - 100)
        self.sessions_cli("finalize", first, "--exit-code", "0")
        second = allocate(self.parent / "run-b")
        self.sessions_cli("init", second, "codex", self.root, "assist", first)
        codex(store, OTHER, "Y after /new", when=now + 60)  # SIGKILL: no finalize, exit code empty
        self.assertEqual(self.sessions_cli("fields", second).stdout.splitlines()[0], "codex")
        third = allocate(self.parent / "run-c")
        self.sessions_cli("init", third, "codex", self.root, "assist", second)
        self.assertEqual(sessions.manifest(third)["native_id"], OTHER)
        self.assertEqual(sessions.discover(first, sessions.manifest(first))["id"], ID)

    def test_the_reviewer_home_gets_a_new_login_too(self):
        store = self.root / "host-home/.agentrun/auth"
        (store / "codex/.codex").mkdir(parents=True)
        store_file = store / "codex/.codex/auth.json"
        store_file.write_text('{"refresh":"R0"}')
        run, _ = self.new_run()
        worker = run / "home/.codex/auth.json"
        reviewer = run / "home/.reviewer/codex/.codex/auth.json"
        for target in (worker, reviewer):
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(store_file, target)
        auth_sync.register(store, run)
        store_file.write_text('{"refresh":"NEW"}')
        self.assertEqual(auth_sync.sync(store, "codex", run), ["worker HOME", "reviewer HOME"])
        self.assertEqual(worker.read_text(), '{"refresh":"NEW"}')
        self.assertEqual(reviewer.read_text(), '{"refresh":"NEW"}')
        # From then on each HOME is compared with what it was given.
        reviewer.write_text('{"refresh":"REVIEWER-REFRESHED"}')
        store_file.write_text('{"refresh":"NEWER"}')
        notes = []
        self.assertEqual(auth_sync.sync(store, "codex", run, notes), ["worker HOME"])
        self.assertEqual(worker.read_text(), '{"refresh":"NEWER"}')
        self.assertEqual(reviewer.read_text(), '{"refresh":"REVIEWER-REFRESHED"}')
        self.assertEqual(len(notes), 1)
        self.assertIn("reviewer HOME", notes[0])

    def test_a_run_that_recorded_a_subagent_resumes_its_parent(self):
        now = time.time()
        run, store = self.new_run()
        codex(store, ID, "main", when=now)
        codex(store, SUB, "subagent", {"source": {"subagent": {"thread_spawn": {}}},
                                       "parent_thread_id": ID}, when=now + 60)
        # What the launcher before the fix recorded: the newest file, the subagent's.
        data = sessions.manifest(run)
        data.update(native_id=SUB, native_cli="codex", finalized_at=now + 61)
        sessions.save(run, data)
        self.assertEqual(sessions.discover(run, sessions.manifest(run))["id"], ID)
        resumed = allocate(self.parent / "run-b")
        sessions.init(resumed, "codex", str(self.root), "assist", run)
        self.assertEqual(sessions.manifest(resumed)["native_id"], ID)
        # No parent recorded (a Claude sidechain): the run's latest own conversation.
        claude_run, claude_store = self.new_run(name="run-claude", agent="claude")
        now = time.time()  # both written during this run
        write_jsonl(claude_store / f".claude/projects/-workspace/{ID}.jsonl",
                    [{"type": "user", "sessionId": ID, "message": {"role": "user", "content": "hi"}}], now + 1)
        write_jsonl(claude_store / f".claude/projects/-workspace/{SUB}.jsonl",
                    [{"type": "user", "sessionId": SUB, "isSidechain": True,
                      "message": {"role": "user", "content": "task"}}], now + 60)
        data = sessions.manifest(claude_run)
        data.update(native_id=SUB, native_cli="claude", finalized_at=now + 61)
        sessions.save(claude_run, data)
        self.assertEqual(sessions.discover(claude_run, sessions.manifest(claude_run))["id"], ID)
        # An ID with no history at all is still not resumable.
        data.update(native_id=OTHER)
        sessions.save(claude_run, data)
        self.assertIsNone(sessions.discover(claude_run, sessions.manifest(claude_run)))

    def busy(self, target, jobs, steps):
        """sessions.running_with(target) with squeue listing these running jobs and the Slurm
        backend's step query giving these steps (a LookupError: the backend has no step query)."""
        bin_dir = self.root / "bin"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "squeue").write_text("#!/bin/sh\nprintf '%s\\n' " + " ".join(jobs) + "\n")
        (bin_dir / "squeue").chmod(0o755)

        def query():
            if isinstance(steps, Exception):
                raise steps
            return "".join(step + "\n" for step in steps)

        with mock.patch.dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", AGENTRUN_BACKEND="slurm"), \
                mock.patch.object(common_util, "running_steps", query):
            return sessions.running_with(target, sessions.manifest(target))

    def test_a_session_on_a_hold_job_is_running_while_its_step_is(self):
        first, store = self.new_run()
        codex(store, ID, "main")
        self.sessions_cli("finalize", first, "--exit-code", "0")
        for case, marker in (("hold", ("live/hold_job.txt", "4242\n")),
                             ("overlap", ("capsule.yaml", "mode: assist\noverlap_job: 4242\n"))):
            with self.subTest(case=case):
                run = allocate(self.parent / ("run-" + case))
                sessions.init(run, "codex", str(self.root), "assist", first)
                (run / "home").mkdir(exist_ok=True)
                (run / "live/slurm_job_id.txt").write_text("4242\n")
                (run / marker[0]).write_text(marker[1])
                # The session's step is gone (its launcher died, home was left): the job runs on.
                (run / "live/slurm_step_id.txt").write_text("3\n")
                self.assertEqual(self.busy(first, ["4242"], ["4242.1"]), [])
                self.assertEqual(self.busy(first, ["4242"], ["4242.3"]), [f"run-{case}（job 4242 の step 3）"])
                # A Slurm backend without the step query: the job is checked, as before.
                self.assertEqual(self.busy(first, ["4242"], LookupError()), [f"run-{case}（job 4242）"])
                # Slurm cannot be asked: not counted (resume warns and goes on).
                self.assertEqual(self.busy(first, ["4242"], RuntimeError("squeue failed")), [])
                # Not started yet (a queued hold run has no step): the running job stands for it.
                (run / "live/slurm_step_id.txt").write_text("")
                self.assertEqual(self.busy(first, ["4242"], []), [f"run-{case}（job 4242）"])
                (run / "live/session_finished.txt").write_text("done\n")
        # A dedicated job is checked by its job ID, whatever step it recorded.
        run = allocate(self.parent / "run-dedicated")
        sessions.init(run, "codex", str(self.root), "assist", first)
        (run / "home").mkdir(exist_ok=True)
        (run / "live/slurm_job_id.txt").write_text("5151\n")
        (run / "live/slurm_step_id.txt").write_text("0\n")
        self.assertEqual(self.busy(first, ["5151"], []), ["run-dedicated（job 5151）"])
        self.assertEqual(self.busy(first, [], ["5151.0"]), [])

    def test_the_step_query_comes_from_the_slurm_backend(self):
        import backend
        slurm_util = backend.module("slurm", "slurm_util")
        with mock.patch.object(slurm_util, "running_steps", lambda: "7.2\n", create=True):
            self.assertEqual(common_util.running_steps(), "7.2\n")


if __name__ == "__main__":
    unittest.main()
