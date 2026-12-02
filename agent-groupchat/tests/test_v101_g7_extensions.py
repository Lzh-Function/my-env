"""v1.0.1 (G7): fixes from the v1.0.0 review. The group folder was inside the overseer's workspace
(bound into every overseer session as /workspace:rw), so a model could rewrite the scripts the login
node runs, read the login shell's environment written into them, speak as the user through said/
and point `stop` at other steps. Also: resume read the ended runs, SIGTERM forgot an unfinished
talk, and one long reply emptied the next message. The scripts v1.0.0 left in overseer/groups/
(with the terminal's environment in them) are removed at the next group command."""

import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
AGENTRUN = ROOT.parent / "one-node-slurm-agents-capsule"
sys.path.insert(0, str(ROOT))
os.environ.setdefault("AGENTRUN_ROOT", str(AGENTRUN))

from agent_groupchat import chat, cli, launch  # noqa: E402
from agent_groupchat.chat import Group  # noqa: E402
from agent_groupchat.moderator import CONCLUSION, SUM_UP, Moderator, SessionAsker, agentrun_modules  # noqa: E402

_inbox, overseer = agentrun_modules()


class SharedFolder(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.shared = self.root / "shared"
        self.shared.mkdir()
        patcher = mock.patch.dict(os.environ, {"AGENTRUN_SHARED_DIR": str(self.shared),
                                               "AGENTRUN_LAUNCHER": "/opt/agentrun/agentrun"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temp.cleanup()

    def new_group(self, parent=None, members=("claude", "codex")):
        return Group.create(parent or launch.groups_parent(), list(members), members[0], 5)

    def run_dir(self, name, job="", step="", finished=False, live=False):
        run = self.root / "runs" / name
        (run / "live").mkdir(parents=True)
        if job:
            (run / "live/slurm_job_id.txt").write_text(job + "\n")
        if step:
            (run / "live/slurm_step_id.txt").write_text(step + "\n")
        if finished:
            (run / "live/session_finished.txt").write_text("done\n")
        if live:
            (run / "home").mkdir()
        return run


class GroupFolderTest(SharedFolder):
    """C3-extensions#0, #1, #3: the folder, its scripts and the environment are out of the containers' reach."""

    def test_groups_are_made_outside_the_overseer_workspace(self):
        # agentrun overseer binds overseer.workspace(shared) as /workspace:rw (command_overseer: --repo).
        workspace = overseer.workspace(self.shared).resolve()
        group = self.new_group()
        self.assertEqual(group.folder.parent, self.shared / "groups")
        self.assertFalse(group.folder.resolve().is_relative_to(workspace))
        for path in (group.windows, group.said, group.run_file("claude").parent, group.folder / "group.json"):
            self.assertFalse(path.resolve().is_relative_to(workspace), path)

    def test_a_script_rewritten_while_it_runs_does_not_run_the_new_text(self):
        group = self.new_group()
        marker = self.root / "injected"
        with mock.patch.dict(os.environ, {"SHELL": "/bin/true"}):
            path = launch.script(group, "claude", ["sleep 1"], "done")
        # Control: bash reads a plain script as it goes, so text written past the running line runs.
        plain = self.root / "plain.sh"
        plain.write_text("#!/usr/bin/env bash\nsleep 1\nprintf '%s\\n' done\n")
        for target, should_run in ((plain, True), (path, False)):
            if marker.exists():
                marker.unlink()
            process = subprocess.Popen(["bash", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.4)
            text = target.read_bytes()
            offset = text.index(b"sleep 1\n") + len(b"sleep 1\n")
            with open(target, "r+b") as stream:  # same file, same inode: what a model in /workspace could do
                stream.seek(offset)
                stream.write(f"touch {marker}; exit 0\n".encode() + b"#" * 200 + b"\n")
            process.wait(timeout=20)
            self.assertEqual(marker.exists(), should_run, target)

    def test_a_link_at_a_script_name_is_replaced_not_followed(self):
        group = self.new_group()
        victim = self.root / "bashrc"
        victim.write_text("keep me\n")
        (group.windows / "moderator.sh").symlink_to(victim)
        (group.windows / "moderator.env").symlink_to(victim)
        path = launch.moderator_script(group, "55")
        self.assertEqual(victim.read_text(), "keep me\n")
        self.assertFalse(path.is_symlink())
        self.assertFalse((group.windows / "moderator.env").is_symlink())

    def test_the_environment_is_not_written_into_the_scripts(self):
        group = self.new_group()
        secret = "ghp_secret_value_for_the_test"
        out = self.root / "seen"
        with mock.patch.dict(os.environ, {"GH_TOKEN": secret, "SHELL": "/bin/true"}):
            member = launch.member_script(group, "codex", "123", 0, None)
            path = launch.script(group, "check", [f'printf %s "$GH_TOKEN" > {out}'], "done")
        self.assertNotIn(secret, member.read_text())
        self.assertNotIn(secret, path.read_text())
        environment = group.windows / "check.env"
        self.assertEqual(environment.stat().st_mode & 0o777, 0o600)
        subprocess.run(["bash", str(path)], check=True, timeout=20, stdout=subprocess.DEVNULL)
        self.assertEqual(out.read_text(), secret)  # the window still gets the terminal's environment
        self.assertFalse(environment.exists())  # read once and removed
        launch.remove_environments(group)  # what `stop` does with those a window never read
        leftovers = [p for p in group.folder.rglob("*") if p.is_file() and secret in p.read_text(errors="replace")]
        self.assertEqual(leftovers, [])

    def test_group_json_with_unknown_members_is_refused(self):
        group = self.new_group()
        settings = json.loads((group.folder / "group.json").read_text())
        settings["members"] = ["claude", "codex; touch /tmp/x"]
        (group.folder / "group.json").write_text(json.dumps(settings))
        with self.assertRaises(ValueError):
            group.members

    def test_old_groups_are_listed_and_moved_on_resume(self):
        legacy = chat.legacy_parent(self.shared)
        old = self.new_group(parent=legacy)
        old.append("user", "say", "前の質問")
        old.append("claude", "conclusion", "前の答え")
        previous = launch.overseer_runs(self.shared) / "assist_1"
        previous.mkdir(parents=True)
        old.run_file("claude").write_text(f"{previous}\n")
        old.say("モデルが書いたかもしれない発言")
        (old.windows / "claude.sh").write_text("echo old\n")
        new = self.new_group()
        listed = [g.folder for g in cli.all_groups()]
        self.assertEqual(sorted(listed), sorted([old.folder, new.folder]))
        if old.name == new.name:  # made in the same second: the one in groups/ is found first by name
            self.assertEqual(listed, [new.folder, old.folder])
        self.assertTrue(launch.is_legacy(old))
        self.assertFalse(launch.is_legacy(new))
        moved = launch.move_legacy(old)
        self.assertEqual(moved.folder.parent, self.shared / "groups")
        self.assertEqual([(e["who"], e["text"]) for e in moved.entries()], [("user", "前の質問"), ("claude", "前の答え")])
        self.assertEqual(moved.resume_run("claude"), previous)
        self.assertEqual(moved.take_said(), [])  # lines of the writable folder are not taken as the user's
        self.assertEqual(list(moved.windows.iterdir()), [])
        self.assertFalse(old.folder.exists())
        self.assertTrue((legacy / f".moved-{old.name}").is_dir())
        self.assertNotIn(old.folder, [g.folder for g in cli.all_groups()])


class StopTest(SharedFolder):
    """C3-extensions#3: stop cancels only steps of the group's own job and its own moderator."""

    def test_forged_steps_are_not_taken(self):
        group = self.new_group()
        group.update_settings(job="55", tmux="")
        (group.folder / "moderator.step").write_text("77.0\n")
        self.assertEqual(launch.moderator_step(group), "")
        (group.folder / "moderator.step").write_text("55.3\n")
        self.assertEqual(launch.moderator_step(group), "55.3")
        (group.folder / "moderator.step").write_text("55.3; touch /tmp/x\n")
        self.assertEqual(launch.moderator_step(group), "")
        forged = self.run_dir("forged", job="77", step="2")
        self.assertEqual(launch.step_of(forged, "55"), "")
        self.assertEqual(launch.step_of(self.run_dir("own", job="55", step="1"), "55"), "55.1")

    def test_stop_sends_nothing_to_a_step_of_another_job(self):
        group = self.new_group()
        group.update_settings(job="55", tmux="")
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        log = self.root / "scancel.log"
        (bin_dir / "scancel").write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
        (bin_dir / "squeue").write_text("#!/bin/sh\necho 77.2\necho 77.0\n")
        for tool in ("scancel", "squeue"):
            (bin_dir / tool).chmod(0o755)
        forged = self.run_dir("forged", job="77", step="2", live=True)
        group.run_file("claude").write_text(f"{forged}\n")
        (group.folder / "moderator.step").write_text("77.0\n")
        group.beat()
        with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
            launch.stop(group, yes=True, wait=0)
        self.assertFalse(log.exists(), log.read_text() if log.exists() else "")


class ResumeTest(SharedFolder):
    """C3-extensions#2: after resume the moderator waits for the new runs instead of the ended ones."""

    def test_resume_clears_the_ended_runs_before_the_windows_open(self):
        group = self.new_group()
        ended = self.run_dir("assist_1", finished=True)
        group.run_file("claude").write_text(f"{ended}\n")
        seen = {}

        def windows(target, job, resume):
            seen["current"] = target.member_run("claude")
            seen["resume_from"] = target.resume_run("claude")
            seen["resume"] = resume
            return "agentrun-group-test"

        with mock.patch.object(launch, "require_tmux"), mock.patch.object(launch, "choose_job", return_value="55"), \
                mock.patch.object(launch, "open_windows", side_effect=windows):
            launch.resume(group, "", "", True, False)
        self.assertEqual(seen, {"current": None, "resume_from": ended, "resume": True})
        # A resume whose launch never reported a run still continues from the same conversation.
        self.assertEqual(group.resume_run("claude"), ended)

        # The moderator does not drop the model for the ended run: it waits for the new one.
        new = self.run_dir("assist_resume_2")
        calls = []

        def on_wait():
            calls.append(1)
            if len(calls) == 1:
                (new / "live/.agent_stopped_at").write_text(str(time.time()))
                group.run_file("claude").write_text(f"{new}\n")

        asker = SessionAsker(group, ready_timeout=20)
        self.assertEqual(asker.session("claude", on_wait), new)


class FakeModels:
    def __init__(self, script):
        self.script = {agent: list(replies) for agent, replies in script.items()}
        self.sent = []

    def __call__(self, agent, text, on_wait):
        self.sent.append((agent, text))
        reply = self.script[agent].pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply


class ModeratorTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.group = Group.create(Path(self.temp.name), ["claude", "codex", "antigravity"], "claude", 5)

    def tearDown(self):
        self.temp.cleanup()

    def moderate(self, script, *said):
        models = FakeModels(script)
        moderator = Moderator(self.group, models, out=lambda _text: None, sleep=lambda _: None, color=False)
        for text in said:
            self.group.say(text)
        moderator.run(once=True)
        return models

    def test_a_moderator_stopped_mid_talk_leaves_it_to_be_summed_up(self):
        """C3-extensions#4: SIGTERM (group stop, the end of the job) or SIGHUP is SystemExit here."""
        for stop in (SystemExit(128 + signal.SIGTERM), KeyboardInterrupt()):
            with self.subTest(stop=type(stop).__name__):
                with self.assertRaises(type(stop)):
                    self.moderate({"claude": ["考え"], "codex": [stop]}, f"質問 {type(stop).__name__}")
                state = self.group.state()
                self.assertTrue(state["active"])
                models = self.moderate({"claude": ["続きのまとめ"]})
                self.assertEqual([agent for agent, _ in models.sent], ["claude"])
                self.assertIn(SUM_UP, models.sent[0][1])
                self.assertEqual(self.group.entries()[-1]["kind"], "conclusion")
                self.assertFalse(self.group.state()["active"])

    def test_one_long_reply_still_reaches_the_next_model(self):
        """C3-extensions#5."""
        reply = "冒頭の説明" + "あ" * 16000 + "末尾の提案"
        models = self.moderate({"claude": [reply, f"{CONCLUSION} おわり"], "codex": ["PASS"], "antigravity": ["PASS"]},
                               "長い質問への答えを")
        codex = models.sent[1][1]
        self.assertLess(len(codex), 15000)
        self.assertIn("長い質問への答えを", codex)
        self.assertIn("冒頭の説明", codex)
        self.assertIn("末尾の提案", codex)
        self.assertIn("字を省きました", codex)
        self.assertEqual(self.group.entries()[1]["text"], reply)  # the record keeps it whole


class StopOrderTest(SharedFolder):
    """C3-extensions#4: `group stop` ends the moderator before the sessions, so the talk it was in
    stays active (summed up on resume) instead of running on with every model absent."""

    def test_stop_ends_the_moderator_first_and_the_talk_stays_open(self):
        group = self.new_group()
        group.update_settings(job="55", tmux="")
        run = self.run_dir("assist_claude", job="55", step="1", live=True)
        group.run_file("claude").write_text(f"{run}\n")
        group.say("話し合いの途中で止める質問")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SLURM_", "AGENTRUN_GROUP"))}
        env.update(AGENTRUN_ROOT=str(AGENTRUN), SLURM_JOB_ID="55", SLURM_STEP_ID="3")
        moderator = subprocess.Popen([str(ROOT / "bin/agentgroup"), "moderate", str(group.folder)], env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: moderator.poll() is None and moderator.kill())
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not (group.state()["active"] and launch.moderator_step(group)):
            time.sleep(0.2)
        self.assertTrue(group.state()["active"], "the moderator did not start the talk")
        self.assertEqual(launch.moderator_step(group), "55.3")
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        log = self.root / "scancel.log"
        heartbeat = group.folder / chat.HEARTBEAT
        # scancel of the moderator's step sends it SIGTERM (as Slurm does); a session's step notes
        # whether the moderator was still there, and ends the session.
        (bin_dir / "scancel").write_text(
            "#!/bin/sh\n"
            f'case "$*" in *55.3*) echo "moderator" >> {log}; kill -TERM {moderator.pid} ;;\n'
            f'  *55.1*) if [ -f {heartbeat} ]; then echo "session alive" >> {log}; else echo "session gone" >> {log}; fi\n'
            f'          touch {run}/live/session_finished.txt ;;\nesac\n')
        (bin_dir / "squeue").write_text(
            '#!/bin/sh\ncase "$*" in\n'
            f"  *%j*) printf '55.1|agentrun-assist_claude\\n55.3|{launch.moderator_step_name(group)}\\n' ;;\n"
            "  *) printf '55.1\\n55.3\\n' ;;\nesac\n")
        for tool in ("scancel", "squeue"):
            (bin_dir / tool).chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}), \
                contextlib.redirect_stdout(io.StringIO()):
            launch.stop(group, yes=True, wait=5)
        moderator.wait(timeout=20)
        self.assertEqual(log.read_text().splitlines(), ["moderator", "session gone"])
        state = group.state()
        self.assertTrue(state["active"])  # resume asks the lead to sum up
        self.assertEqual(state["absent"], [])
        self.assertEqual(int(state.get("answered", 0)), 0)
        self.assertFalse(group.moderated())

    def test_an_old_group_does_not_stop_a_run_outside_the_overseer_runs(self):
        """C3-extensions#3: members/*.run of a v1.0.0 group could be rewritten from a session."""
        old = self.new_group(parent=chat.legacy_parent(self.shared))
        old.update_settings(job="55", tmux="")
        outside = self.run_dir("assist_elsewhere", job="55", step="2", live=True)
        old.run_file("claude").write_text(f"{outside}\n")
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        log = self.root / "scancel.log"
        (bin_dir / "scancel").write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
        (bin_dir / "squeue").write_text(
            '#!/bin/sh\ncase "$*" in\n  *%j*) printf \'55.2|agentrun-assist_elsewhere\\n\' ;;\n'
            "  *) printf '55.2\\n' ;;\nesac\n")
        for tool in ("scancel", "squeue"):
            (bin_dir / tool).chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            launch.stop(old, yes=True, wait=0)
        self.assertFalse(log.exists(), log.read_text() if log.exists() else "")
        self.assertIn("run の置き場所の外なので止めませんでした", out.getvalue())
        own = launch.overseer_runs(self.shared) / "assist_own"
        self.assertTrue(launch.is_overseer_run(own, self.shared))
        for path in (outside, own.parent / ".." / "x" / "assist_own", own.parent / "latest", own / "sub"):
            self.assertFalse(launch.is_overseer_run(path, self.shared), path)


class SlurmStepNameTest(SharedFolder):
    """Second review of C3-extensions#3: a step id read from a session's live/ (or an old group's
    files) is cancelled only when Slurm names that step as the session's, or as this group's moderator."""

    def test_stop_cancels_only_steps_slurm_names_as_the_groups(self):
        group = self.new_group()
        group.update_settings(job="55", tmux="")
        own = self.run_dir("assist_own", job="55", step="1", live=True)
        impostor = self.run_dir("assist_bad", job="55", step="2", live=True)  # 55.2 is another session of the user
        group.run_file("claude").write_text(f"{own}\n")
        group.run_file("codex").write_text(f"{impostor}\n")
        (group.folder / "moderator.step").write_text("55.3\n")
        group.beat()
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        log = self.root / "scancel.log"
        (bin_dir / "scancel").write_text(
            f'#!/bin/sh\necho "$@" >> {log}\n'
            f'case "$*" in *55.3*) rm -f {group.folder / chat.HEARTBEAT} ;; *55.1*) touch {own}/live/session_finished.txt ;; esac\n')
        (bin_dir / "squeue").write_text(
            '#!/bin/sh\ncase "$*" in\n'
            f"  *%j*) printf '55.1|agentrun-assist_own\\n55.2|agentrun-assist_mine\\n55.3|{launch.moderator_step_name(group)}\\n' ;;\n"
            "  *) printf '55.1\\n55.2\\n55.3\\n' ;;\nesac\n")
        for tool in ("scancel", "squeue"):
            (bin_dir / tool).chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
            self.assertEqual(launch.step_name("55.2"), "agentrun-assist_mine")
            launch.stop(group, yes=True, wait=0)
        self.assertEqual(log.read_text().splitlines(), ["--signal=TERM 55.3", "--signal=TERM 55.1"])

    def test_the_moderator_step_is_named_after_its_group(self):
        group = self.new_group()
        name = launch.moderator_step_name(group)
        self.assertEqual(name, f"agentrun-group-{group.name}")
        self.assertIn(f"--job-name={name} ", launch.moderator_script(group, "55").read_text())
        self.assertEqual(launch.moderator_names(group), {name})
        old = self.new_group(parent=chat.legacy_parent(self.shared))
        self.assertEqual(launch.moderator_names(old), {launch.moderator_step_name(old), "agentrun-group"})


class OldScriptsTest(SharedFolder):
    """Second review of C3-extensions#1: the scripts v1.0.0 wrote, with the terminal's environment in
    them, are removed from overseer/groups/ (and .moved-NAME), and the user is told to replace tokens."""

    SECRET = "ghp_v1_secret_for_the_test"

    def old_group(self, name):
        group = Group.create(chat.legacy_parent(self.shared), ["claude", "codex"], "claude", 5)
        folder = group.folder.rename(group.folder.with_name(name))
        group = Group(folder)
        for window in ("claude", "codex", "moderator", "input"):
            (group.windows / f"{window}.sh").write_text(f"#!/usr/bin/env bash\nexport GH_TOKEN={self.SECRET}\n")
        return group

    def secrets_left(self):
        return [p for p in self.shared.rglob("*") if p.is_file() and not p.is_symlink()
                and self.SECRET in p.read_text(errors="replace")]

    def test_listing_removes_the_old_scripts_and_warns_once(self):
        first = self.old_group("20250101-000000")
        moved = self.old_group(".moved-20250102-000000")
        outside = self.root / "outside"
        (outside / "windows").mkdir(parents=True)
        (outside / "windows/keep.sh").write_text("keep\n")
        (outside / "keep.sh").write_text("keep\n")
        (outside / "group.json").write_text(json.dumps({"members": ["claude", "codex"]}))
        # Links a session could have left: neither is followed.
        (chat.legacy_parent(self.shared) / "20250103-000000").symlink_to(outside)
        linked = self.old_group("20250104-000000")
        shutil.rmtree(linked.windows)
        linked.windows.symlink_to(outside)
        self.assertTrue(self.secrets_left())
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["list"]), 0)
        self.assertIn("8 個を消しました", err.getvalue())
        self.assertIn("トークンや鍵は入れ替えてください", err.getvalue())
        self.assertEqual(self.secrets_left(), [])
        self.assertTrue((outside / "windows/keep.sh").exists())
        self.assertTrue((outside / "keep.sh").exists())
        self.assertTrue(first.record.exists() and moved.record.exists())  # the record stays
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            cli.main(["list"])
        self.assertEqual(err.getvalue(), "")

    def test_moving_an_old_group_leaves_no_script_behind(self):
        old = self.old_group("20250101-000000")
        old.append("user", "say", "前の質問")  # never taken up by a talk (or added from a session)
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            moved = launch.move_legacy(old)
        self.assertIn("書き換えられていたかもしれません", out.getvalue())
        self.assertEqual(self.secrets_left(), [])
        self.assertEqual(list(moved.windows.iterdir()), [])
        # A line of the old record does not start a talk by itself after the move.
        moderator = Moderator(moved, FakeModels({}), out=lambda _text: None, sleep=lambda _: None, color=False)
        self.assertFalse(moderator.unanswered())

    def test_an_old_run_outside_the_overseer_runs_is_not_carried_over(self):
        old = self.old_group("20250101-000000")
        inside = launch.overseer_runs(self.shared) / "assist_2"
        inside.mkdir(parents=True)
        old.run_file("claude").write_text(f"{inside}\n")
        old.run_file("codex").write_text(f"{self.root / 'elsewhere/assist_9'}\n")
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            moved = launch.move_legacy(old)
        self.assertEqual(moved.resume_run("claude"), inside)
        self.assertIsNone(moved.resume_run("codex"))
        self.assertIn("新しく起動します: codex", out.getvalue())

    def test_a_resolved_run_path_counts_when_the_shared_folder_is_a_link(self):
        """`agentrun shared set` keeps the path as given, while `agentrun overseer resume` writes the run
        with links resolved: the run is still the overseer's."""
        real = self.root / "real"
        self.shared.rename(real)
        self.shared.symlink_to(real)  # AGENTRUN_SHARED_DIR still names the link
        logical = launch.overseer_runs(self.shared) / "assist_3"
        logical.mkdir(parents=True)
        resolved = Path(os.path.realpath(str(logical)))
        self.assertNotEqual(str(resolved), str(logical))
        self.assertTrue(launch.is_overseer_run(logical, self.shared))
        self.assertTrue(launch.is_overseer_run(resolved, self.shared))
        self.assertFalse(launch.is_overseer_run(resolved.parent / "latest", self.shared))
        self.assertFalse(launch.is_overseer_run(real / "elsewhere" / "assist_3", self.shared))
        old = self.old_group("20250101-000000")
        old.run_file("claude").write_text(f"{resolved}\n")
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            moved = launch.move_legacy(old)
        self.assertEqual(moved.resume_run("claude"), resolved)
        self.assertNotIn("新しく起動します: claude", out.getvalue())


if __name__ == "__main__":
    unittest.main()
