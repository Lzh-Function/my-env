"""agentrun resume --agent: a stopped session starts anew with another agent, keeping its run's settings.

The launcher keeps everything a resume keeps (repository, binds, secrets, resources, name, overseer role)
but starts a new conversation the way a fresh interactive session (or overseer) starts: with the start
prompt, not the resume command. resume-all takes the same switch per session (--agent RUN=AGENT), and the
wizard asks for it before resume-all.
"""

import contextlib
import io
import json
import os
from pathlib import Path
import pty
import select
import shlex
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

import test_v101_g1_launcher_bash as g1
import test_v105_all_sessions as v105
from test_v101_g1_launcher_bash import CORE, write_exe
from test_v105_all_sessions import all_sessions, hold
from test_sessions import codex_history, sessions
import test_wizard

sys.path.insert(0, str(CORE))
import run_names  # noqa: E402

SOURCE = "20261201_090000_assist_codex_src"  # the stopped session (run folders sort by their start time)

# srun as the interactive launch calls it: notes its arguments; the container never starts.
FAKE_SRUN = '''#!/bin/sh
printf '%s\\n' "$@" > "$TEST_SRUN_ARGS"
exit 0
'''


class ResumeAgentSwitchTests(g1.Base):
    """The launcher side: agentrun resume RUN --agent AGENT."""

    def setUp(self):
        super().setUp()
        write_exe(self.bin / "srun", FAKE_SRUN)
        self.srun_args = self.root / "srun-args.txt"
        self.env.update(TEST_SRUN_ARGS=str(self.srun_args), WIZARD_UI="plain", TERM="dumb")
        self.env.pop("AGENTRUN_SHARED_DIR", None)

    def saved_run(self, binds=()):
        """A stopped codex session with its own settings, recorded as this launcher records them."""
        run = self.repo / f".agent-runs/{SOURCE}"
        run.mkdir(parents=True)
        sessions.init(run, "codex", str(self.repo), "assist")
        codex_history(sessions.state_dir(run, sessions.manifest(run)), text="codex の最後の発言")
        args = [sys.executable, str(CORE / "run_settings.py"), "save", str(run), f"--repo={self.repo}",
                "--mem=12000M", "--cpus=2", "--time=02:00:00", "--partition=", "--gpus=0", "--goal=",
                "--secrets-file=", "--gh-env-file=", "--overlap-job="] + [f"--bind={bind}" for bind in binds]
        subprocess.run(args, check=True, env=self.env, cwd=self.repo, capture_output=True, text=True)
        self.bash('record_launch_digest "$1"', str(run))
        return run

    def new_runs(self):
        return [path for path in (self.repo / ".agent-runs").iterdir()
                if path.is_dir() and not path.is_symlink() and not path.name.startswith(".") and path.name != SOURCE]

    def drive(self, args, env, answer=b"n\n"):
        """The launcher on a terminal of its own, answering its confirmation (a resume's or a switch's)."""
        pid, master = pty.fork()
        if pid == 0:
            os.chdir(self.repo)
            os.execve(str(g1.LAUNCHER), [str(g1.LAUNCHER), *args], env)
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
                if not answered and ("再開しますか".encode() in output or "始めますか".encode() in output):
                    os.write(master, answer)
                    answered = True
        finally:
            os.close(master)
        _, status = os.waitpid(pid, 0)
        return os.waitstatus_to_exitcode(status), output.decode(errors="replace")

    def switch(self, run, answer=b"y\n"):
        return self.drive(["resume", run.name, "--agent", "claude"], self.env, answer=answer)

    def test_another_agent_starts_a_new_conversation_with_the_runs_settings(self):
        extra = self.root / "data"
        extra.mkdir()
        run = self.saved_run([f"{extra}:/data:ro"])
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            run_names.assign(run, "勾配の確認")
        code, output = self.switch(run)
        self.assertEqual(code, 0, output)
        self.assertIn("引き継ぐ設定（エージェントを切り替えます）", output)
        self.assertIn("codex → claude / assist", output)
        self.assertIn("会話は引き継ぎません。claude で新しい会話を始め", output)
        self.assertIn("会話は引き継がずに、この設定で claude の新しい会話を始めますか？", output)
        self.assertNotIn("警告: この run の起動設定", output)
        [new] = self.new_runs()
        self.assertIn("_assist_claude_", new.name)
        self.assertNotIn("resume-", new.name)
        # A new conversation of its own, which names where its settings came from.
        data = sessions.manifest(new)
        self.assertEqual(data["agent"], "claude")
        self.assertEqual(data["session_key"], new.name)
        self.assertEqual(data["switched_from"], {"run_id": SOURCE, "agent": "codex"})
        self.assertNotIn("native_id", data)
        self.assertNotIn("parent_run_id", data)
        # The start prompt and command of a fresh interactive session, not the resume command.
        prompt = (new / "prompt.txt").read_text()
        self.assertIn("Agent: claude", prompt)
        self.assertIn("Wait for the user's first instruction.", prompt)
        command = shlex.split((new / "apptainer_exec.sh").read_text().splitlines()[-1])[-1]
        self.assertIn("cat /runs/prompt.txt", command)
        self.assertIn(".session_log_waiting", command)
        self.assertNotIn("--resume", command)
        self.assertFalse((new / "live/.agent_stopped_at").exists())
        # Every setting of the run is kept: resources, binds, repository; and the session's name.
        srun = self.srun_args.read_text().splitlines()
        for wanted in ("--time=02:00:00", "--mem=12000M", "--cpus-per-task=2"):
            self.assertIn(wanted, srun)
        launch = json.loads((new / "launch.json").read_text())
        self.assertEqual(launch["binds"], [f"{extra}:/data:ro"])
        self.assertEqual(launch["options"]["repo"], str(self.repo))
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            self.assertEqual(run_names.get(new), "勾配の確認")
        # The old run is continued (a later hold resume / resume-all leaves it), and stays resumable by hand.
        self.assertTrue(hold.resumed_since(run))
        self.assertEqual(sessions.manifest(run)["agent"], "codex")

    def test_the_runs_own_agent_is_a_plain_resume(self):
        run = self.saved_run()
        code, output = self.drive(["resume", run.name, "--agent", "codex"], self.env, answer=b"n\n")
        self.assertEqual(code, 0, output)
        self.assertIn("再開する設定", output)
        self.assertIn("この設定を引き継いで再開しますか？", output)
        self.assertNotIn("切り替え", output)
        self.assertEqual(self.new_runs(), [])

    def test_declining_the_switch_prepares_nothing(self):
        run = self.saved_run()
        code, output = self.switch(run, answer=b"n\n")
        self.assertEqual(code, 0, output)
        self.assertIn("再開を中止しました。新しい実行は作成していません。", output)
        self.assertEqual(self.new_runs(), [])

    def test_an_unknown_agent_a_group_member_and_a_batch_run_are_refused(self):
        run = self.saved_run()
        result = self.cli("resume", run.name, "--agent", "gpt", expected=2)
        self.assertIn("知らないエージェントです: gpt（使えるのは codex、claude、antigravity）", result.stderr)
        result = self.cli("resume", run.name, "--agent", expected=2)
        self.assertIn("--agent には値が必要です", result.stderr)
        (run / "overseer.json").write_text(json.dumps({"version": 1, "shared": str(self.root / "shared"),
                                                       "group": str(self.root / "shared/groups/g1")}))
        (run / "capsule.yaml").write_text(f"run_id: {SOURCE}\nmode: assist\noverseer: true\n")
        result = self.cli("resume", run.name, "--agent", "claude", expected=2)
        self.assertIn("グループチャット（" + str(self.root / "shared/groups/g1") + "）のメンバーなので、"
                      "エージェントを切り替えられません", result.stderr)
        batch = self.repo / ".agent-runs/batch-run"
        sessions.init(batch, "codex", str(self.repo), "experiment")
        codex_history(sessions.state_dir(batch, sessions.manifest(batch)))
        result = self.cli("resume", batch.name, "--agent", "claude", expected=2)
        self.assertIn("対話（assist）と監督セッションの run だけです（この run は experiment）", result.stderr)
        self.assertEqual(sorted(p.name for p in self.new_runs()), ["batch-run"])

    def test_an_exported_switch_from_does_not_reach_a_fresh_launch(self):
        source = self.saved_run()
        for value in ("/nonexistent/run", str(source)):
            env = dict(self.env, SWITCH_FROM=value, SWITCH_FROM_AGENT="codex")
            self.cli("experiment", "--agent", "codex", "--no-secrets", "--no-gh-broker", "a task", env=env)
            run = (self.repo / ".agent-runs/latest").resolve()
            self.assertNotIn("switched_from", sessions.manifest(run))
        self.assertEqual(self.bash('printf "%s" "${SWITCH_FROM-unset}"', env=dict(self.env, SWITCH_FROM="x")).stdout,
                         "unset")

    def test_an_overseer_starts_anew_as_an_overseer(self):
        shared = self.root / "shared"
        (shared / "overseer").mkdir(parents=True)
        self.env["AGENTRUN_SHARED_DIR"] = str(shared)
        run = self.saved_run()
        (run / "overseer.json").write_text(json.dumps({"version": 1, "shared": str(shared)}))
        (run / "capsule.yaml").write_text(f"run_id: {SOURCE}\nmode: assist\nagent: codex\noverseer: true\n")
        code, output = self.switch(run)
        self.assertEqual(code, 0, output)
        self.assertIn("監督セッションとして起動（", output)
        [new] = self.new_runs()
        self.assertIn("overseer: true", (new / "capsule.yaml").read_text())
        self.assertTrue((new / "overseer.json").is_file())
        self.assertIn("Wait for the user's first instruction.", (new / "prompt.txt").read_text())
        self.assertEqual(sessions.manifest(new)["switched_from"], {"run_id": SOURCE, "agent": "codex"})


class ResumeAllSwitchTests(v105.AllSessionsBase):
    """resume-all --agent RUN=AGENT: parsed, checked against the plan before anything starts, shown, and
    passed on to each window's agentrun resume."""

    def test_the_options_are_parsed_and_checked(self):
        self.assertEqual(all_sessions.parse_switches(["run-a=claude", "名前=付き=codex", "run-a=claude"]),
                         {"run-a": "claude", "名前=付き": "codex"})
        for bad, words in ((["run-a"], "RUN=AGENT の形"), (["=claude"], "RUN=AGENT の形"), (["run-a="], "RUN=AGENT の形"),
                           (["run-a=gpt"], "知らないエージェントです: gpt"),
                           (["run-a=claude", "run-a=codex"], "違うエージェント")):
            with self.assertRaises(ValueError, msg=bad) as caught:
                all_sessions.parse_switches(bad)
            self.assertIn(words, str(caught.exception))
        result = self.tool("resume", "--agent", "x=gpt", "--dry-run", expected=2)
        self.assertIn("resume-all: 知らないエージェントです: gpt", result.stderr)
        result = self.tool("resume", "--role", "unknown", "--yes", expected=2)
        self.assertIn("--role", result.stderr)

    def plan(self):
        own = self.session("20261201_090200_assist_codex_own", "8001")
        boss = self.session("20261201_090300_assist_claude_boss", "8002", agent="claude", overseer=True)
        member = self.session("20261201_090100_assist_claude_member", "8003", agent="claude",
                              group=str(self.root / "shared/groups/g1"))
        held = self.session("20261201_090000_assist_codex_held", "8004")
        batch = self.session("20261201_090600_experiment_codex_batch", "8005")
        data = sessions.manifest(batch)
        data["mode"] = "experiment"
        sessions.save(batch, data)
        plan = all_sessions.Plan()
        plan.own = [{"run": own, "kind": "own", "overseer": False}, {"run": boss, "kind": "own", "overseer": True},
                    {"run": batch, "kind": "own", "overseer": False}]
        plan.hold = [{"run": held, "folder": self.folder.resolve(), "partition": "gpu", "time": "1-00:00:00"}]
        plan.group = [member]
        return plan, {"own": own, "boss": boss, "member": member, "held": held, "batch": batch}

    def test_the_runs_are_found_by_id_or_name_and_unknown_ones_stop_everything(self):
        plan, runs = self.plan()
        with mock.patch.dict(os.environ, self.env):
            run_names.assign(runs["boss"], "監督さん")
            switches = all_sessions.switches_for(plan, {runs["own"].name: "claude", "監督さん": "codex",
                                                        runs["held"].name: "codex"})
            # The held run's own agent: a plain resume, not a switch.
            self.assertEqual(switches, {str(runs["own"]): "claude", str(runs["boss"]): "codex"})
            for wanted, words in (({"nothing-like-it": "claude"}, "再開する対話セッションの一覧にありません"),
                                  ({runs["member"].name: "codex"}, "グループチャットのメンバーなので"),
                                  ({runs["batch"].name: "claude"}, "experiment の run です")):
                with self.assertRaises(ValueError, msg=wanted) as caught:
                    all_sessions.switches_for(plan, wanted)
                self.assertIn(words, str(caught.exception))
            run_names.assign(runs["own"], "監督さん")
            with self.assertRaises(ValueError) as caught:
                all_sessions.switches_for(plan, {"監督さん": "codex"})
            self.assertIn("複数あります", str(caught.exception))

    def test_the_runs_own_agent_keeps_a_plain_resume_and_still_counts(self):
        plan, runs = self.plan()
        with mock.patch.dict(os.environ, self.env):
            # A batch run with its own agent: a plain resume, as agentrun resume --agent with it.
            self.assertEqual(all_sessions.switches_for(plan, {runs["batch"].name: "codex"}), {})
            run_names.assign(runs["own"], "work")
            for wanted in ({runs["own"].name: "codex", "work": "claude"}, {"work": "claude", runs["own"].name: "codex"}):
                with self.assertRaises(ValueError, msg=wanted) as caught:
                    all_sessions.switches_for(plan, wanted)
                self.assertIn(f"--agent で {runs['own'].name} に違うエージェントを指定しています", str(caught.exception))
            self.assertEqual(all_sessions.switches_for(plan, {runs["own"].name: "claude", "work": "claude"}),
                             {str(runs["own"]): "claude"})

    def test_a_run_an_extension_resumes_is_refused_by_its_reason(self):
        plan, runs = self.plan()
        other = self.session("20261201_090700_assist_codex_other", "8006")
        plan.group = []
        plan.extensions = [{"extension": "group", "id": "g1", "title": "g1", "job": "", "partition": "",
                            "runs": [str(runs["member"]), str(other)]}]
        with mock.patch.dict(os.environ, self.env):
            for target, words in ((runs["member"].name, "グループチャットのメンバーなので"),
                                  (other.name, "拡張が再開するセッションなので")):
                with self.assertRaises(ValueError, msg=target) as caught:
                    all_sessions.switches_for(plan, {target: "codex"})
                self.assertIn(words, str(caught.exception))

    def test_switchable_keeps_its_output_to_the_rows(self):
        plan, runs = self.plan()

        def scanned():
            print("拡張 group の状態を確かめられませんでした（timed out）。この拡張の分は除いて続けます。")
            return plan

        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch.object(all_sessions, "open_records", lambda: []), \
                mock.patch.object(all_sessions, "scanned", scanned), mock.patch.object(all_sessions, "narrow", lambda p: p), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            self.assertEqual(all_sessions.switchable(), 0)
        self.assertIn("拡張 group の状態を確かめられませんでした", errors.getvalue())
        rows = [line.split("\t") for line in output.getvalue().splitlines()]
        self.assertEqual([row[:2] for row in rows], [[str(runs["held"]), "codex"], [str(runs["own"]), "codex"],
                                                      [str(runs["boss"]), "claude"]])
        self.assertTrue(all(len(row) == 3 for row in rows))

    def test_saved_roles_are_only_listed_for_ordinary_assist_sessions(self):
        plan, runs = self.plan()
        (runs["own"] / "launch.json").write_text(json.dumps({"role": "orchestrator"}))
        # A hold job's sessions do not have an overseer flag in the plan.
        plan.hold.append(dict(plan.hold[0], run=runs["boss"]))
        del plan.own[1]
        self.set_jobs({})
        with mock.patch.dict(os.environ, self.env):
            all_sessions.narrow(plan)
        roles = {item["run"]: item.get("saved_role") for item in plan.hold + plan.own}
        self.assertEqual(roles, {runs["held"]: "worker", runs["own"]: "orchestrator",
                                 runs["boss"]: None, runs["batch"]: None})

    def test_the_plan_shows_the_switch_and_the_windows_pass_it_on(self):
        plan, runs = self.plan()
        plan.own = plan.own[:2]
        switches = {str(runs["own"]): "claude", str(runs["held"]): "antigravity"}
        names = {str(item["run"]): item["run"].name for item in plan.hold + plan.own}
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            all_sessions.show_switches(plan, switches, names)
        self.assertIn("エージェントを切り替えるもの 2 件（会話は引き継がず", output.getvalue())
        self.assertIn(f"{runs['own'].name}: codex → claude", output.getvalue())
        self.assertIn(f"{runs['held'].name}: codex → antigravity", output.getvalue())
        with mock.patch.dict(os.environ, self.env):
            self.assertEqual(hold.window_names([runs["own"]], switches), ["second repo·claude"])
            self.assertEqual(hold.window_names([runs["own"]]), ["second repo·codex"])
        calls = []

        def windows(runs_, job, folder=None, start=0, names=None, taken=None, scripts=None, words=None):
            calls.append((runs_[0], words(runs_[0]) if words else ["resume", runs_[0].name, "--overlap", job]))
            return ["@1"]

        with mock.patch.dict(os.environ, self.env), mock.patch.object(hold, "open_resume_windows", windows), \
                mock.patch.object(hold, "tmux_names", lambda: set()), \
                mock.patch.object(all_sessions, "hold_jobs_for", lambda plan_: {"gpu": "7777"}), \
                mock.patch.object(all_sessions, "resumed_meanwhile", lambda *args: ""), \
                contextlib.redirect_stdout(io.StringIO()):
            rc, first, results = all_sessions.open_all(plan, names, switches)
        self.assertEqual((rc, first), (0, "@1"))
        self.assertEqual(dict((str(run), words) for run, words in calls), {
            str(runs["held"]): ["resume", runs["held"].name, "--overlap", "7777", "--agent", "antigravity"],
            str(runs["own"]): ["resume", str(runs["own"]), "--no-hold", "--agent", "claude"],
            str(runs["boss"]): ["resume", str(runs["boss"]), "--no-hold"]})
        self.assertEqual(set(results.values()), {"resumed"})

    def test_a_dry_run_shows_the_switch_and_an_unknown_run_stops_before_anything(self):
        write_exe(self.bin / "tmux", "#!/bin/sh\nexit 1\n")  # resume-all only needs it to be there here
        own = self.session("20261201_090200_assist_codex_own", "8001")
        directory = self.home / ".agentrun/stop-all"
        directory.mkdir(parents=True, mode=0o700)
        record = directory / "20261201_100000.json"
        record.write_text(json.dumps({
            "version": 1, "stopped_at": 1, "resumed_at": None, "hold_jobs": [],
            "sessions": [{"run": str(own), "run_id": own.name, "kind": "own", "job": "8001", "step": "0",
                          "overseer": False, "hold_folder": None}],
            "extensions": [], "batch": [], "results": {}}))
        self.set_jobs({})
        output = self.tool("resume", "--dry-run", "--agent", f"{own.name}=claude").stdout
        self.assertIn("専用のジョブで動いていた対話セッション 1 件", output)
        self.assertIn("エージェントを切り替えるもの 1 件", output)
        self.assertIn(f"{own.name}: codex → claude", output)
        self.assertIn("[role: worker]", output)
        self.assertIn(f"{own}\tcodex\t", self.tool("switchable").stdout)
        (own / "launch.json").write_text(json.dumps({"role": "orchestrator"}))
        self.assertIn(f"{own}\tcodex\torchestrator\t", self.tool("switchable", "--with-role").stdout)
        output = self.tool("resume", "--dry-run").stdout
        self.assertIn("[role: orchestrator]", output)
        self.assertIn("各社の利用枠", output)
        output = self.tool("resume", "--dry-run", "--from", record, "--role", "worker").stdout
        self.assertIn("[role: worker]", output)
        self.assertNotIn("各社の利用枠", output)
        self.assertEqual(json.loads((own / "launch.json").read_text())["role"], "orchestrator")
        result = self.tool("resume", "--yes", "--agent", "typo=claude", expected=2)
        self.assertIn("resume-all: --agent の typo は、再開する対話セッションの一覧にありません", result.stderr)
        self.assertIn("--agent を付けずに agentrun resume-all --dry-run で一覧を見て", result.stderr)
        self.assertIsNone(json.loads(record.read_text())["resumed_at"])
        self.assertFalse(self.sbatch_log.exists())


class WizardSwitchTests(unittest.TestCase):
    """The wizard's question before resume-all, with the plan and the commands it runs stubbed."""

    execute = test_wizard.WizardTests.execute

    def setUp(self):
        self.root = Path(__file__).resolve().parent
        self.env = dict(os.environ, WIZARD_UI="plain", TERM="dumb", INPUTRC="/dev/null")

    def ask(self, answers, listing=True):
        rows = ("printf '%s\\t%s\\t%s\\t%s\\n' /r/one codex worker 'one  codex  [再開可能]' "
                "/r/two claude orchestrator 'two  claude'") if listing else ":"
        script = ('source "$1"; wizard_python() { ' + rows + '; }; '
                  'wizard_cli() { printf "CLI %s\\n" "$*"; }; rc=0; wizard_resume_all_switches || rc=$?; '
                  'printf "RC=%s SWITCHES=%s\\n" "$rc" "${WIZARD_SWITCHES[*]}"')
        return self.execute([], "".join(f"{answer}\n" for answer in answers), env=self.env,
                            command=["bash", "-c", script, "bash", str(CORE / "agentrun")])

    def test_the_default_is_no_switch(self):
        rc, output = self.ask(["", ""])
        self.assertEqual(rc, 0, output)
        self.assertIn("CLI resume-all --dry-run", output)
        self.assertIn("エージェントを切り替えて始め直すセッションはありますか？", output)
        self.assertIn("[y/N]", output)
        self.assertIn("RC=0 SWITCHES=\r\n", output)

    def test_the_role_can_change_with_or_without_an_agent_switch(self):
        rc, output = self.ask(["2", "n"])
        self.assertEqual(rc, 0, output)
        self.assertIn("各セッションの前回の設定を引き継ぐ", output)
        self.assertIn("RC=0 SWITCHES=--role orchestrator\r\n", output)
        rc, output = self.ask(["3", "y", "1", "1", "3"])
        self.assertEqual(rc, 0, output)
        self.assertIn("RC=0 SWITCHES=--role worker --agent /r/one=claude\r\n", output)

    def test_leaving_the_role_question_stops_before_selecting_agents(self):
        for answer, code in ((":back", 10), (":cancel", 130)):
            rc, output = self.ask([answer])
            self.assertEqual(rc, 0, output)
            self.assertNotIn("エージェントを切り替えて", output)
            self.assertIn(f"RC={code} SWITCHES=\r\n", output)

    def test_sessions_and_agents_are_picked(self):
        # Keep roles → Yes → the first session → its first other agent (claude) → the second → "keep" → done.
        rc, output = self.ask(["", "y", "1", "1", "2", "3", "3"])
        self.assertEqual(rc, 0, output)
        self.assertIn("1. one  codex  [再開可能] → claude", output)
        self.assertIn("切り替えない（claude のまま再開する）", output)
        self.assertIn("RC=0 SWITCHES=--agent /r/one=claude\r\n", output)

    def test_a_dialog_ui_waits_before_covering_the_plan(self):
        # The dialog stub notes where it was drawn and answers "いいえ" on the descriptor the wizard reads.
        self.env.update(WIZARD_UI="whiptail", DIALOG_BIN="fake_dialog")
        rows = "printf '%s\\t%s\\t%s\\t%s\\n' /r/one codex overseer 'one  codex'"
        script = ('source "$1"; WIZARD_UI=whiptail DIALOG_BIN=fake_dialog; wizard_python() { ' + rows + '; }; '
                  'fake_dialog() { printf "DIALOG\\n" >/dev/tty; printf "いいえ" >&2; }; '
                  'wizard_cli() { printf "CLI %s\\n" "$*"; }; rc=0; wizard_resume_all_switches || rc=$?; '
                  'printf "RC=%s SWITCHES=%s\\n" "$rc" "${WIZARD_SWITCHES[*]}"')
        rc, output = self.execute([], "\n", env=self.env, command=["bash", "-c", script, "bash", str(CORE / "agentrun")])
        self.assertEqual(rc, 0, output)
        self.assertLess(output.index("CLI resume-all --dry-run"), output.index("上の一覧を確かめてから進んでください"))
        self.assertLess(output.index("上の一覧を確かめてから進んでください"), output.index("DIALOG"))
        self.assertEqual(output.count("DIALOG"), 1)  # only an overseer, no role question
        self.assertIn("RC=0 SWITCHES=\r\n", output)

    def test_nothing_to_switch_asks_nothing(self):
        rc, output = self.ask([], listing=False)
        self.assertEqual(rc, 0, output)
        self.assertNotIn("CLI resume-all", output)
        self.assertIn("RC=0 SWITCHES=", output)


if __name__ == "__main__":
    unittest.main()
