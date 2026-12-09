"""v1.0.5: `agentgroup lifecycle`, what agentrun stop-all / resume-all ask the group chat (the
manifest's "lifecycle"): running / stranded as JSON, stop ID... and resume --overlap JOB ID...
without prompts or attaching. Also: group.json keeps the name of the group's last tmux session,
which session_name() gives out again, so stopping an old group closed another group's session."""

import contextlib
import io
import json
import os
import shlex
import shutil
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

from agent_groupchat import chat, cli, launch, lifecycle  # noqa: E402
from agent_groupchat.chat import Group  # noqa: E402

# Slurm and tmux as the tests set them up (state.json): squeue lists the jobs' steps (a job not in
# "jobs" has ended: "Invalid job id"), scancel ends a step (and runs what "ends" says it does),
# tmux has the sessions in "tmux" with their panes' start commands. Every call is logged.
FAKE = r'''
import json, os, sys
STATE = os.path.join(os.environ["FAKE_DIR"], "state.json")
tool, args = os.path.basename(sys.argv[0]), sys.argv[1:]
with open(STATE) as stream:
    state = json.load(stream)
with open(os.path.join(os.environ["FAKE_DIR"], tool + ".log"), "a") as stream:
    stream.write(" ".join(args) + "\n")


def save():
    with open(STATE, "w") as stream:
        json.dump(state, stream)


def value(flag):
    for index, arg in enumerate(args):
        if arg == flag:
            return args[index + 1]
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
    return None


if tool == "squeue":
    if state.get("fail"):
        sys.exit("squeue: error: Unable to contact slurm controller (connect failure)")
    if "--name" in args:
        print("\n".join(state.get("holders", [])))
        sys.exit(0)
    form = value("-o") or value("--format") or "%A"
    job = value("-j") or value("--jobs")
    if job is not None and job not in state["jobs"]:
        sys.exit("slurm_load_jobs error: Invalid job id specified")
    for found, steps in state["jobs"].items():
        if job is not None and found != job:
            continue
        if "--steps" not in args:
            print(form.replace("%A", found))
            continue
        for step, name in steps:
            print(form.replace("%i", step).replace("%j", name))
elif tool == "scancel":
    step = args[-1]
    job = step.split(".")[0]
    state["jobs"][job] = [s for s in state["jobs"].get(job, []) if s[0] != step]
    end = state.get("ends", {}).get(step, {})
    for path in end.get("touch", []):
        open(path, "w").close()
    for path in end.get("remove", []):
        if os.path.exists(path):
            os.unlink(path)
    save()
elif tool == "tmux":
    sessions = state.get("tmux", {})
    target = (value("-t") or "").lstrip("=").rstrip(":")
    if args[0] == "has-session":
        sys.exit(0 if target in sessions else 1)
    if args[0] == "list-panes":
        if target not in sessions:
            sys.exit("can't find session: " + target)
        print("\n".join('"%s"' % command for command in sessions[target]))
    elif args[0] == "list-sessions":
        print("\n".join(sessions))
    elif args[0] == "kill-session":
        sessions.pop(target, None)
        save()
'''


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.shared = self.root / "shared"
        self.shared.mkdir()
        (self.root / "home").mkdir()
        self.fake = self.root / "fake"
        self.fake.mkdir()
        for tool in ("squeue", "scancel", "tmux"):
            path = self.fake / tool
            path.write_text(f"#!{sys.executable}\n{FAKE}")
            path.chmod(0o755)
        self.state = {"jobs": {}, "holders": [], "tmux": {}, "ends": {}}
        self.save()
        patcher = mock.patch.dict(os.environ, {
            "AGENTRUN_SHARED_DIR": str(self.shared), "AGENTRUN_LAUNCHER": "/opt/agentrun/agentrun",
            "AGENTRUN_ROOT": str(AGENTRUN), "HOME": str(self.root / "home"),
            "AGENTRUN_HOLD_DIR": str(self.root / "hold"), "FAKE_DIR": str(self.fake),
            "PATH": f"{self.fake}:{os.environ['PATH']}"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.runs = launch.overseer_runs(self.shared)
        self.runs.mkdir(parents=True)
        self.count = 0

    def save(self):
        (self.fake / "state.json").write_text(json.dumps(self.state))

    def load(self):
        self.state = json.loads((self.fake / "state.json").read_text())
        return self.state

    def log(self, tool):
        path = self.fake / f"{tool}.log"
        return path.read_text().splitlines() if path.exists() else []

    def group(self, members=("claude", "codex"), parent=None, job="55", tmux=""):
        # One second apart: group folders are named after the time they were made.
        self.count += 1
        group = Group(chat.new_group_folder(parent or launch.groups_parent(), f"20261201-00000{self.count}"))
        chat.write_json(group.folder / "group.json", {"version": 1, "members": list(members),
                                                      "created_at": 1764500000.0 + self.count})
        group.save_state({"lead": members[0], "rounds": 5, "seen": {}, "absent": [], "active": False})
        group.record.touch()
        group.update_settings(job=job, tmux=tmux)
        return group

    def member(self, group, agent, job="55", step="", live=True, finished=False, key=None, name=None):
        """A member run of GROUP in the overseer's run folder (members/AGENT.run points at it)."""
        self.count += 1
        run = self.runs / (name or f"20261201_00000{self.count}_overseer_{agent}")
        (run / "live").mkdir(parents=True)
        (run / "live/slurm_job_id.txt").write_text(job + "\n")
        if step:
            (run / "live/slurm_step_id.txt").write_text(step + "\n")
        if live:
            (run / "home").mkdir()
        if finished:
            (run / "live/session_finished.txt").write_text("done\n")
        (run / "session.json").write_text(json.dumps({
            "version": 1, "run_id": run.name, "session_key": key or run.name, "created_at": time.time(),
            "agent": agent, "repo": str(self.runs.parent), "mode": "overseer"}))
        if group is not None:
            group.run_file(agent).write_text(f"{run}\n")
        return run

    def step(self, job, step, name):
        self.state["jobs"].setdefault(job, []).append([f"{job}.{step}", name])
        self.save()

    def own_tmux(self, group, name):
        """A tmux session NAME whose windows run GROUP's scripts (as open_windows makes them)."""
        self.state["tmux"][name] = [f"bash {shlex.quote(str(group.windows / script))}"
                                    for script in ("moderator.sh", "input.sh", "claude.sh")]
        self.save()

    def lifecycle(self, *args):
        """(exit code, stdout, stderr) of `agentgroup lifecycle ARGS`, as entry() ends it."""
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["agentgroup", "lifecycle", *args]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as ended:
            cli.entry()
        return ended.exception.code, out.getvalue(), err.getvalue()

    def items(self, action):
        code, out, err = self.lifecycle(action)
        self.assertEqual(code, 0, err)
        value = json.loads(out)
        self.assertEqual(list(value), ["items"])
        return {Path(item["id"]): item for item in value["items"]}


class ListTest(Base):
    def setUp(self):
        super().setUp()
        self.state["holders"] = ["55|RUNNING|gpu|4|gpu:1|1-00:00:00|10:00|5:00|/hold/55"]
        # Running: the moderator's heartbeat is fresh and both sessions' steps are listed.
        self.running = self.group(tmux="agentrun-group")
        self.running.beat()
        self.claude = self.member(self.running, "claude", step="1")
        self.codex = self.member(self.running, "codex", step="2")
        self.step("55", "1", f"agentrun-{self.claude.name}")
        self.step("55", "2", f"agentrun-{self.codex.name}")
        self.own_tmux(self.running, "agentrun-group")
        # Running without a moderator (it has ended): one session still runs.
        self.members_only = self.group(members=("claude", "codex", "antigravity"))
        self.alone = self.member(self.members_only, "antigravity", step="4")
        self.member(self.members_only, "claude", step="5", live=False, finished=True)
        self.step("55", "4", f"agentrun-{self.alone.name}")
        # Stopped (agentrun group stop): no heartbeat, the sessions cleaned up. Its group.json still
        # names the tmux session the running group has now.
        self.stopped = self.group(job="40", tmux="agentrun-group")
        self.member(self.stopped, "claude", job="40", step="1", live=False, finished=True)
        # Cut off by an unplanned end in job 9 (gone): the heartbeat stayed, a launcher never cleaned up.
        self.crashed = self.group(job="9")
        (self.crashed.folder / chat.HEARTBEAT).write_text(str(time.time() - 7200))
        self.crashed_run = self.member(self.crashed, "claude", job="9", step="0")
        self.crashed.append("user", "say", "止まる前の質問")
        # Cut off too, seen only by its session (no heartbeat left).
        self.cut = self.group(job="9")
        self.cut_run = self.member(self.cut, "codex", job="9", step="3")
        self.save()

    def test_running_lists_the_groups_whose_moderator_or_sessions_run(self):
        items = self.items("running")
        self.assertEqual(set(items), {self.running.folder.resolve(), self.members_only.folder.resolve()})
        item = items[self.running.folder.resolve()]
        self.assertEqual(item["job"], "55")
        self.assertEqual(item["partition"], "gpu")
        self.assertEqual(item["runs"], [str(self.claude.resolve()), str(self.codex.resolve())])
        self.assertIn(self.running.name, item["title"])
        self.assertIn("claude・codex", item["title"])
        self.assertEqual(set(item), {"id", "title", "job", "partition", "runs"})
        # A run that ended is still the one the group continues from: it is the group's, not agentrun's.
        self.assertEqual(len(items[self.members_only.folder.resolve()]["runs"]), 2)

    def test_the_partition_is_empty_when_the_job_is_not_a_hold_job(self):
        self.state["holders"] = []
        self.save()
        items = self.items("running")
        self.assertEqual(items[self.running.folder.resolve()]["partition"], "")

    def test_stranded_lists_the_groups_cut_off_and_not_resumed(self):
        hold = self.root / "hold" / "job9"
        hold.mkdir(parents=True)
        (hold / "hold.json").write_text(json.dumps({"job": "9", "partition": "short", "submitted_at": 1.0}))
        (self.root / "home/.agentrun").mkdir()
        (self.root / "home/.agentrun/hold-folders.txt").write_text(f"{hold}\n")
        items = self.items("stranded")
        self.assertEqual(set(items), {self.crashed.folder.resolve(), self.cut.folder.resolve()})
        item = items[self.crashed.folder.resolve()]
        self.assertEqual((item["job"], item["partition"]), ("9", "short"))
        self.assertEqual(item["runs"], [str(self.crashed_run.resolve())])
        self.assertIn("最後の動き", item["title"])  # agentrun shows when it was cut off

    def test_a_group_resumed_since_is_not_stranded(self):
        # The crashed group's claude conversation was continued later (by hand, or by hold resume).
        self.member(None, "claude", job="70", step="1", finished=True, key=self.crashed_run.name,
                 name=self.crashed_run.name.replace("20261201", "20261202"))
        items = self.items("stranded")
        self.assertEqual(set(items), {self.cut.folder.resolve()})

    def test_a_group_left_in_overseer_groups_is_not_stranded(self):
        legacy = self.group(parent=chat.legacy_parent(self.shared), job="9")
        (legacy.folder / chat.HEARTBEAT).write_text(str(time.time() - 7200))  # writable from a session
        self.assertNotIn(legacy.folder.resolve(), self.items("stranded"))

    def test_stranded_needs_slurm_to_answer(self):
        # step_gone() would take every cut-off session for a running one.
        self.state["fail"] = True
        self.save()
        code, out, err = self.lifecycle("stranded")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("Slurm が応答しない", err)

    def test_no_shared_folder_means_no_groups(self):
        with mock.patch.dict(os.environ, {"AGENTRUN_SHARED_DIR": ""}):
            self.assertEqual(self.items("running"), {})
            self.assertEqual(self.items("stranded"), {})

    def test_the_command_in_the_manifest_answers_without_a_terminal(self):
        manifest = json.loads((ROOT / "agentrun-extension.json").read_text())
        self.assertEqual(manifest["lifecycle"], "bin/agentgroup lifecycle")
        words = shlex.split(manifest["lifecycle"])
        result = subprocess.run([str(ROOT / words[0]), *words[1:], "running"], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        found = {Path(item["id"]) for item in json.loads(result.stdout)["items"]}
        self.assertEqual(found, {self.running.folder.resolve(), self.members_only.folder.resolve()})
        sys.path.insert(0, str(AGENTRUN / "runtime/agentrun"))
        import extensions

        loaded = extensions.load_manifest(ROOT)  # an agentrun that knows "lifecycle" gives its words
        if "lifecycle" in loaded:
            self.assertEqual(Path(loaded["lifecycle"][0]).name, "agentgroup")
            self.assertEqual(loaded["lifecycle"][1:], ["lifecycle"])


class StopTest(Base):
    def test_each_group_is_stopped_with_yes(self):
        first, second = self.group(), self.group()
        calls = []
        with mock.patch.object(launch, "stop", side_effect=lambda g, yes: calls.append((g.folder, yes)) or 0):
            code, out, _ = self.lifecycle("stop", str(first.folder.resolve()), str(second.folder))
        self.assertEqual(code, 0, out)
        self.assertEqual(calls, [(first.folder, True), (second.folder, True)])

    def test_a_group_still_running_afterwards_or_unknown_is_reported(self):
        stuck, other = self.group(), self.group()
        stuck.beat()  # the moderator did not go away
        with mock.patch.object(launch, "stop", return_value=0) as stop:
            code, out, _ = self.lifecycle("stop", str(stuck.folder), str(self.root / "nowhere"), str(other.folder))
        self.assertEqual(code, 1)
        self.assertEqual(stop.call_count, 2)
        self.assertIn(f"グループ {stuck.name} はまだ止まっていません: 司会", out)
        self.assertIn("グループが見つかりません", out)

    def test_an_error_in_one_group_does_not_stop_the_others(self):
        broken, fine = self.group(), self.group()

        def stop(group, yes):
            if group.folder == broken.folder:
                raise RuntimeError("scancel が失敗しました: timeout")
            return 0

        with mock.patch.object(launch, "stop", side_effect=stop) as called:
            code, out, _ = self.lifecycle("stop", str(broken.folder), str(fine.folder))
        self.assertEqual(code, 1)
        self.assertEqual(called.call_count, 2)
        self.assertIn("止められませんでした: scancel が失敗しました", out)

    def test_a_folder_that_is_not_a_known_group_is_not_touched(self):
        elsewhere = self.group(parent=self.root / "elsewhere")
        with mock.patch.object(launch, "stop") as stop:
            code, out, _ = self.lifecycle("stop", str(elsewhere.folder))
        self.assertEqual(code, 1)
        stop.assert_not_called()

    def test_a_running_group_is_stopped_moderator_first_and_its_tmux_closed(self):
        group = self.group(tmux="agentrun-group")
        group.beat()
        (group.folder / "moderator.step").write_text("55.3\n")
        run = self.member(group, "claude", step="1")
        self.step("55", "1", f"agentrun-{run.name}")
        self.step("55", "3", launch.moderator_step_name(group))
        self.state["ends"] = {"55.3": {"remove": [str(group.folder / chat.HEARTBEAT)]},
                              "55.1": {"touch": [str(run / "live/session_finished.txt")]}}
        self.own_tmux(group, "agentrun-group")
        code, out, _ = self.lifecycle("stop", str(group.folder))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.log("scancel"), ["--signal=TERM 55.3", "--signal=TERM 55.1"])
        self.assertIn("kill-session -t =agentrun-group", self.log("tmux"))
        self.assertEqual(group.settings()["tmux"], "")  # never closes a later group's session of that name
        self.assertEqual(group.settings()["job"], "55")

    def test_a_member_still_cleaning_up_keeps_the_tmux_session_until_a_later_stop(self):
        # v1.0.7: closing the session would hang up the launcher before it saved the conversation
        # and removed the home with the credentials.
        group = self.group(tmux="agentrun-group")
        group.beat()
        (group.folder / "moderator.step").write_text("55.3\n")
        run = self.member(group, "claude", step="1")
        self.step("55", "1", f"agentrun-{run.name}")
        self.step("55", "3", launch.moderator_step_name(group))
        self.state["ends"] = {"55.3": {"remove": [str(group.folder / chat.HEARTBEAT)]}, "55.1": {}}
        self.own_tmux(group, "agentrun-group")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(launch.stop(group, yes=True, wait=1), 0)
        self.assertNotIn("kill-session -t =agentrun-group", self.log("tmux"))
        self.assertIn("後片付けが終わるまで閉じません", out.getvalue())
        self.assertEqual(group.settings()["tmux"], "agentrun-group")
        (run / "live/session_finished.txt").write_text("done\n")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(launch.stop(group, yes=True, wait=1), 0)
        self.assertIn("kill-session -t =agentrun-group", self.log("tmux"))
        self.assertEqual(group.settings()["tmux"], "")


class TmuxNameTest(Base):
    """group.json kept "tmux" after stop, and session_name() gives the first free name out again."""

    def setUp(self):
        super().setUp()
        self.old = self.group(tmux="agentrun-group")  # stopped long ago
        self.new = self.group(tmux="agentrun-group")  # runs now, in a session of the same name
        self.new.beat()
        self.own_tmux(self.new, "agentrun-group")

    def test_stopping_an_old_group_never_closes_another_groups_session(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(launch.stop(self.old, yes=True, wait=0), 0)
        self.assertNotIn("kill-session -t =agentrun-group", self.log("tmux"))
        self.assertIn("agentrun-group", self.load()["tmux"])
        self.assertIn("このグループは動いていません", out.getvalue())
        self.assertEqual(self.old.settings()["tmux"], "")
        self.assertEqual(self.new.settings()["tmux"], "agentrun-group")
        code, _, _ = self.lifecycle("stop", str(self.old.folder))
        self.assertEqual(code, 0)
        self.assertNotIn("kill-session -t =agentrun-group", self.log("tmux"))

    def test_an_old_group_with_a_running_session_still_leaves_the_other_session(self):
        run = self.member(self.old, "claude", step="1")
        self.step("55", "1", f"agentrun-{run.name}")
        self.state["ends"] = {"55.1": {"touch": [str(run / "live/session_finished.txt")]}}
        self.save()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            launch.stop(self.old, yes=True, wait=5)
        self.assertEqual(self.log("scancel"), ["--signal=TERM 55.1"])
        self.assertNotIn("kill-session -t =agentrun-group", self.log("tmux"))
        self.assertIn("このグループの窓がないので閉じませんでした", out.getvalue())
        self.assertEqual(self.old.settings()["tmux"], "")

    def test_a_groups_own_leftover_session_is_still_closed(self):
        # The job ended under the group (time limit): only its tmux session is left, as before.
        (self.new.folder / chat.HEARTBEAT).unlink()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            launch.stop(self.new, yes=True, wait=0)
        self.assertIn("kill-session -t =agentrun-group", self.log("tmux"))
        self.assertIn("tmux のセッション agentrun-group を閉じました", out.getvalue())
        self.assertEqual(self.new.settings()["tmux"], "")

    def test_resume_does_not_send_the_user_to_another_groups_session(self):
        self.old.beat()  # its moderator runs somewhere else (another terminal's tmux)
        with self.assertRaises(ValueError) as refused:
            launch.resume(self.old, "55", "", True, False)
        self.assertIn("司会がまだ動いています", str(refused.exception))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(launch.resume(self.new, "55", "", True, False), 1)
        self.assertIn("tmux attach -t agentrun-group", out.getvalue())


class ResumeTest(Base):
    def test_each_group_is_resumed_in_the_job_without_attaching(self):
        first, second = self.group(), self.group()
        with mock.patch.object(launch, "resume", return_value=0) as resume:
            code, out, _ = self.lifecycle("resume", "--overlap", "77", str(first.folder), str(second.folder))
        self.assertEqual(code, 0, out)
        self.assertEqual([(c.args[0].folder, *c.args[1:]) for c in resume.call_args_list],
                         [(first.folder, "77", "", True, False), (second.folder, "77", "", True, False)])

    def test_the_windows_open_in_the_given_job_and_nothing_asks_or_attaches(self):
        group = self.group(job="40")
        ended = self.member(group, "claude", job="40", step="1", live=False, finished=True)
        opened = []

        def windows(target, job, resume):
            opened.append((target.folder, job, resume, target.resume_run("claude")))
            return "agentrun-group-2"

        with mock.patch.object(launch, "open_windows", side_effect=windows), \
                mock.patch.object(launch.os, "execvp") as attach, \
                mock.patch.object(sys, "stdin", io.StringIO()):
            code, out, _ = self.lifecycle("resume", "--overlap", "77", str(group.folder))
        self.assertEqual(code, 0, out)
        self.assertEqual(opened, [(group.folder, "77", True, ended)])
        attach.assert_not_called()
        self.assertIn("tmux attach -t agentrun-group-2 で開きます", out)
        self.assertFalse(any("--name" in line for line in self.log("squeue")))  # no hold job looked for

    def test_a_group_running_again_is_left_as_it_is(self):
        group = self.group()
        group.beat()
        with mock.patch.object(launch, "resume") as resume:
            code, out, _ = self.lifecycle("resume", "--overlap", "77", str(group.folder))
        self.assertEqual(code, 0)
        resume.assert_not_called()
        self.assertIn("もう動いている", out)

    def test_exit_codes(self):
        group = self.group()
        with mock.patch.object(launch, "resume", side_effect=ValueError("tmux が見つかりません")):
            code, out, _ = self.lifecycle("resume", "--overlap", "77", str(group.folder))
        self.assertEqual(code, 1)
        self.assertIn("再開できませんでした: tmux が見つかりません", out)
        with mock.patch.object(launch, "resume", return_value=1):
            self.assertEqual(self.lifecycle("resume", "--overlap", "77", str(group.folder))[0], 1)
        with mock.patch.object(launch, "resume") as resume:
            code, _, err = self.lifecycle("resume", "--overlap", "77x", str(group.folder))
            self.assertEqual(code, 2)
            self.assertIn("ジョブ ID", err)
            with contextlib.redirect_stderr(io.StringIO()):
                for args in (["resume", str(group.folder)], ["resume", "--overlap", "77"], ["stop"], ["nothing"]):
                    with self.assertRaises(SystemExit) as usage:
                        cli.main(["lifecycle", *args])
                    self.assertEqual(usage.exception.code, 2, args)
            resume.assert_not_called()

    def test_an_old_group_is_moved_and_found_again_after_the_move(self):
        legacy = chat.legacy_parent(self.shared)
        old = self.group(parent=legacy, job="40")
        run = self.member(old, "claude", job="40", step="1", live=False, finished=True)
        ident = str(old.folder.resolve())  # what `running` gave before the move
        opened = []
        with mock.patch.object(launch, "open_windows", side_effect=lambda g, j, resume: opened.append(g.folder) or "s"):
            code, out, _ = self.lifecycle("resume", "--overlap", "77", ident)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(opened), 1)
        moved = opened[0]
        self.assertEqual(moved.parent, self.shared / "groups")
        self.assertEqual(Group(moved).resume_run("claude"), run)
        self.assertFalse(Path(ident).exists())
        # Asked again with the old ID (a retry of the same record): the moved group is the one meant.
        another = self.group()  # a different group in groups/ is not taken for it
        with mock.patch.object(launch, "resume", return_value=0) as resume:
            code, out, _ = self.lifecycle("resume", "--overlap", "77", ident)
        self.assertEqual(code, 0, out)
        self.assertEqual(resume.call_args.args[0].folder.resolve(), moved.resolve())
        self.assertNotEqual(resume.call_args.args[0].folder, another.folder)
        with mock.patch.object(launch, "stop", return_value=0) as stop:
            self.assertEqual(self.lifecycle("stop", ident)[0], 0)
        self.assertEqual(stop.call_args.args[0].folder.resolve(), moved.resolve())



class RealGroupsTest(ListTest):
    """overseer/groups/ is writable from the sessions: a link there is never taken for a group, and
    one group that cannot be read never hides the others."""

    def alias(self, target: Group, name: str = "0000") -> Path:
        legacy = chat.legacy_parent(self.shared)
        legacy.mkdir(parents=True, exist_ok=True)
        link = legacy / name
        link.symlink_to(Path("../../groups") / target.name, target_is_directory=True)
        return link

    def test_a_link_in_overseer_groups_is_not_a_group(self):
        link = self.alias(self.running)
        self.assertTrue((link / "group.json").is_file())
        self.assertNotIn(link, [group.folder for group in lifecycle.groups()])
        found = lifecycle.locate(str(self.running.folder))
        self.assertEqual(found.folder, Path(os.path.realpath(self.running.folder)))
        self.assertIsNone(lifecycle.locate(str(link / "..") + "/0000x"))
        code, out, err = self.lifecycle("running")
        self.assertEqual(code, 0, err)
        ids = [item["id"] for item in json.loads(out)["items"]]
        self.assertEqual(sorted(ids), sorted({os.path.realpath(self.running.folder),
                                              os.path.realpath(self.members_only.folder)}))

    def ids(self, out: str) -> list:
        return sorted(item["id"] for item in json.loads(out)["items"])

    def test_an_unreadable_overseer_groups_folder_hides_no_group(self):
        legacy = chat.legacy_parent(self.shared)
        legacy.mkdir(parents=True, exist_ok=True)
        os.chmod(legacy, 0)
        self.addCleanup(os.chmod, legacy, 0o755)
        if os.access(legacy, os.R_OK):
            self.skipTest("this user reads any folder (root)")
        code, out, err = self.lifecycle("running")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.ids(out), sorted({os.path.realpath(self.running.folder),
                                                os.path.realpath(self.members_only.folder)}))
        self.assertIn("読めなかったので飛ばしました", err)
        code, out, err = self.lifecycle("stranded")
        self.assertEqual(code, 0, err)
        self.assertIn(os.path.realpath(self.crashed.folder), self.ids(out))

    def test_a_deeply_nested_group_json_hides_no_group(self):
        legacy = chat.legacy_parent(self.shared)
        planted = self.group(parent=legacy)
        planted.beat()
        (planted.folder / "group.json").write_text("[" * 100000)
        for action in ("running", "stranded"):
            code, out, err = self.lifecycle(action)
            self.assertEqual(code, 0, err)
            self.assertNotIn(os.path.realpath(planted.folder), self.ids(out))
        code, out, err = self.lifecycle("running")
        self.assertIn(os.path.realpath(self.running.folder), self.ids(out))
        self.assertIn("入れ子が深すぎます", err)

    def test_a_group_is_stopped_and_resumed_once_however_often_it_is_named(self):
        group = self.group()
        twice = [str(group.folder), str(group.folder) + "/", str(group.folder)]
        with mock.patch.object(launch, "resume", return_value=0) as resume:
            code, out, _ = self.lifecycle("resume", "--overlap", "77", *twice)
        self.assertEqual(code, 0, out)
        self.assertEqual(resume.call_count, 1)
        with mock.patch.object(launch, "stop", return_value=0) as stop:
            self.assertEqual(self.lifecycle("stop", *twice)[0], 0)
        self.assertEqual(stop.call_count, 1)

    def test_the_same_group_through_a_linked_parent_is_listed_once(self):
        legacy = chat.legacy_parent(self.shared)
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.symlink_to(launch.groups_parent(), target_is_directory=True)
        code, out, err = self.lifecycle("running")
        self.assertEqual(code, 0, err)
        ids = [item["id"] for item in json.loads(out)["items"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 2)

    def test_one_group_that_cannot_be_read_does_not_hide_the_others(self):
        broken = self.group()
        (broken.folder / "members").mkdir(exist_ok=True)
        (broken.folder / "members/claude.run").mkdir()  # reading it raises IsADirectoryError (an OSError)
        for action in ("running", "stranded"):
            code, out, err = self.lifecycle(action)
            self.assertEqual(code, 0, err)
            self.assertIn(f"グループ {broken.name} を読めなかったので飛ばしました", err)
        self.assertEqual(set(self.items("running")), {self.running.folder.resolve(), self.members_only.folder.resolve()})


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class SessionMarkTest(Base):
    """The group's tmux session is known by the mark open_windows sets, whatever the folder's name
    (tmux shows a start command with $ escaped, and non-ASCII letters as _ in a C locale)."""

    def setUp(self):
        super().setUp()
        (self.fake / "tmux").unlink()  # the real tmux, on its own server
        sockets = Path(tempfile.mkdtemp(prefix="gt", dir="/tmp"))
        self.addCleanup(shutil.rmtree, sockets, True)
        patcher = mock.patch.dict(os.environ, {"TMUX_TMPDIR": str(sockets), "SHELL": "/bin/sh"})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("TMUX", None)
        self.addCleanup(subprocess.run, ["tmux", "kill-server"], capture_output=True)
        shared = self.root / "p$x 共有"
        shared.mkdir()
        os.environ["AGENTRUN_SHARED_DIR"] = str(shared)
        launch.overseer_runs(shared).mkdir(parents=True)

    def scripts(self):
        def write(group, name):
            group.windows.mkdir(parents=True, exist_ok=True)
            path = group.windows / f"{name}.sh"
            path.write_text("sleep 60\n")
            return path

        return (mock.patch.object(launch, "moderator_script", side_effect=lambda g, job: write(g, "moderator")),
                mock.patch.object(launch, "input_script", side_effect=lambda g: write(g, "input")),
                mock.patch.object(launch, "member_script", side_effect=lambda g, agent, *_: write(g, agent)))

    def test_the_groups_own_session_is_known_by_its_mark(self):
        group, other = self.group(), self.group()
        self.assertIn("$", str(group.folder))
        first, second, third = self.scripts()
        with first, second, third:
            name = launch.open_windows(group, "55", False)
        self.assertEqual(group.settings()["tmux"], name)
        self.assertTrue(launch.owns_session(group, name))
        self.assertFalse(launch.owns_session(other, name))
        with mock.patch.dict(os.environ, {"LC_ALL": "C"}):
            self.assertTrue(launch.owns_session(group, name))
        # A session an earlier version made (no mark) is still known by its windows' commands.
        subprocess.run(["tmux", "new-session", "-d", "-s", "old", "bash " + shlex.quote(str(self.plain_script()))],
                       check=True)
        self.assertTrue(launch.owns_session(self.plain, "old"))
        self.assertFalse(launch.owns_session(group, "old"))

    def plain_script(self) -> Path:
        shared = self.root / "plain"
        self.plain = Group(shared / "groups/20261201-000009")
        self.plain.windows.mkdir(parents=True)
        path = self.plain.windows / "moderator.sh"
        path.write_text("sleep 60\n")
        return path


if __name__ == "__main__":
    unittest.main()
