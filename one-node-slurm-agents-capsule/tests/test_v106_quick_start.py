"""v1.0.6: agentrun quick-start（確保ジョブ・tmux・監督セッション・グループチャットをまとめて用意する）を、
mock Slurm と自前の tmux サーバーで確かめる。グループチャットは本物の agent-groupchat を動かす。"""

import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import time
import types
import unittest
from unittest import mock

from test_hold import HoldBase
from test_overlap import LAUNCHER
from test_sessions import sessions
from test_v105_all_sessions import MOCK_SCANCEL, MOCK_SQUEUE

sys.path.insert(0, str(LAUNCHER.parent))
import hold  # noqa: E402
import quick_start  # noqa: E402
import run_names  # noqa: E402

ROOT = LAUNCHER.parents[2]
GROUPCHAT = ROOT.parent / "agent-groupchat"

# sbatch that queues the new hold job as PENDING (the tests then let it run).
MOCK_SBATCH_PENDING = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
Path(os.environ["TEST_SBATCH_LOG"]).write_text(json.dumps(sys.argv[1:]))
path = Path(os.environ["TEST_SLURM_JOBS"])
jobs = json.loads(path.read_text())
folder = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--chdir="))
jobs["7777"] = {"name": "agentrun-hold", "state": "PENDING", "partition": "gpu", "cpus": 64, "workdir": folder}
path.write_text(json.dumps(jobs))
print("7777")
'''


class QuickStartBase(HoldBase):
    def setUp(self):
        super().setUp()
        for name, text in (("squeue", MOCK_SQUEUE), ("scancel", MOCK_SCANCEL), ("sbatch", MOCK_SBATCH_PENDING)):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        self.set_jobs({})
        self.home = Path(self.env["HOME"])
        self.shared = self.root / "shared"
        self.shared.mkdir()
        self.workspace = self.shared / "overseer"
        self.registry = self.root / "extensions.json"
        self.registry.write_text(json.dumps({"extensions": [str(GROUPCHAT)]}))
        self.env.update(AGENTRUN_SHARED_DIR=str(self.shared), AGENTRUN_EXTENSIONS_FILE=str(self.registry),
                        AGENTRUN_HOLD_DIR=str(self.root / "holds"), TEST_RUNS_ROOT=str(self.root))
        # A stand-in for agentrun: logs each call; an overseer keeps its window busy as a real one
        # does; `agentrun group` runs the real group chat (as extensions.py run would).
        fake = self.root / "fake-root"
        launcher = fake / "runtime/agentrun/agentrun"
        launcher.parent.mkdir(parents=True)
        self.calls = self.root / "calls.log"
        launcher.write_text(
            "#!/bin/bash\n"
            "printf '%s|%s|%s|%s\\n' \"$PWD\" \"$*\" \"${_AGENTRUN_RESUME_CONFIRMED:-}\" \"${_AGENTRUN_IN_WINDOW:-}\" >> "
            + shlex.quote(str(self.calls)) + "\n"
            "case \"$1\" in\n"
            "    group) shift; AGENTRUN_ROOT=" + shlex.quote(str(ROOT)) + " AGENTRUN_LAUNCHER=\"$0\" exec "
            + shlex.quote(str(GROUPCHAT / "bin/agentgroup")) + " \"$@\" ;;\n"
            "    overseer) exec sleep 60 ;;\n"
            "esac\n")
        launcher.chmod(0o755)
        self.fake = fake
        sockets = self.root / "tmux"
        sockets.mkdir()
        self.env.update(TMUX_TMPDIR=str(sockets), SHELL="/bin/sh")
        self.env.pop("TMUX", None)
        self.env.pop("TMUX_PANE", None)
        self.env.pop("AGENTRUN_TMUX", None)
        (self.home / ".hushlogin").touch()
        self.addCleanup(subprocess.run, ["tmux", "kill-server"], env=self.env, capture_output=True)

    def running(self, job="7777", partition="gpu"):
        self.set_jobs({job: {"name": "agentrun-hold", "state": "RUNNING", "partition": partition, "cpus": 64,
                             "workdir": str(self.folder)}})

    def quick(self, *args, answers=(), tty=False, sleep=None):
        """(exit code, output) of quick_start.main(ARGS) in this test's environment."""
        output = io.StringIO()
        replies = list(answers)
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(hold, "ROOT", self.fake), \
                mock.patch.object(quick_start, "interactive", return_value=tty), \
                mock.patch("builtins.input", side_effect=lambda prompt="": print(prompt) or replies.pop(0)), \
                mock.patch.object(hold, "time", types.SimpleNamespace(
                    time=time.time, monotonic=time.monotonic, sleep=sleep or (lambda seconds: None))), \
                contextlib.redirect_stdout(output):
            os.chdir(self.root)
            self.addCleanup(os.chdir, Path(__file__).parent)
            rc = quick_start.main(list(args))
        return rc, output.getvalue()

    def let_it_run(self, seconds):
        """hold.wait_running's pause: the queued job gets its node."""
        jobs = json.loads(self.jobs.read_text())
        for job in jobs.values():
            job["state"] = "RUNNING"
        self.set_jobs(jobs)

    def tmux(self, *args):
        return subprocess.run(["tmux", *args], env=self.env, capture_output=True, text=True)

    def windows(self, session="agentrun"):
        listing = self.tmux("list-windows", "-t", f"={session}", "-F", "#{window_name}\t#{@agentrun_kind}")
        return [tuple(line.split("\t")) for line in listing.stdout.splitlines()]

    def logged(self, word, count=1, seconds=15):
        """The launcher calls whose arguments start with WORD, once COUNT of them are there. An
        overseer only from quick-start's window (the group's members run `overseer` too)."""
        deadline = time.time() + seconds
        while True:
            lines = self.calls.read_text().splitlines() if self.calls.exists() else []
            found = [line.split("|") for line in lines if line.split("|")[1].startswith(word)
                     and (word != "overseer" or line.split("|")[3] == "1")]
            if len(found) >= count or time.time() > deadline:
                return found
            time.sleep(0.1)

    def group_folder(self):
        groups = sorted((self.shared / "groups").iterdir())
        self.assertEqual(len(groups), 1)
        return groups[0]

    def overseer_run(self, name, agent="claude", group="", saved=True):
        """An ended overseer run; SAVED: its CLI saved a conversation to resume (as finalize records it)."""
        run = self.workspace / ".agent-runs" / name
        sessions.init(run, agent, str(self.workspace), "assist")
        (run / "capsule.yaml").write_text(f"run_id: {name}\nmode: assist\nagent: {agent}\noverseer: true\n")
        marker = {"version": 1, "shared": str(self.shared)}
        if group:
            marker["group"] = group
        (run / "overseer.json").write_text(json.dumps(marker))
        shutil.rmtree(run / "home", ignore_errors=True)  # ended
        if saved and agent == "claude":
            ident = "conv-" + name.replace("_", "-")
            store = run.parent / ".sessions" / name / ".claude/projects/-workspace"
            store.mkdir(parents=True)
            (store / f"{ident}.jsonl").write_text(json.dumps({"sessionId": ident, "type": "user"}) + "\n")
            data = sessions.manifest(run)
            data.update(native_id=ident, native_cli="claude")
            sessions.save(run, data)
        return run


@unittest.skipUnless(GROUPCHAT.is_dir(), "agent-groupchat is not next to the capsule (the Docker cluster copies only the capsule; CI runs this file on the runner too)")
@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class QuickStartTests(QuickStartBase):
    def test_a_fresh_start_makes_and_waits_for_the_hold_job_then_opens_the_overseer_and_links_the_group(self):
        rc, text = self.quick("--yes", "--no-attach", sleep=self.let_it_run)
        self.assertEqual(rc, 0, text)
        self.assertIn("確保ジョブを作ります: partition gpu のノード node01 を確保します: CPU 64 / メモリ 512000MB（全部）/ GPU 4",
                      text)
        self.assertIn("確保ジョブ 7777 の割り当てを待っています（PENDING）", text)
        self.assertIn("確保ジョブ 7777 が動き始めました", text)
        self.assertIn("監督セッション（claude、新しい会話）を窓 agentrun:監督·claude で起動しました", text)
        self.assertEqual(self.windows(), [("shell", ""), ("監督·claude", "overseer"), ("group·chat", "group")])
        overseer = self.logged("overseer")
        self.assertEqual(overseer, [[str(self.workspace), "overseer --agent claude --overlap 7777 --no-gh-broker", "", "1"]])
        self.assertEqual([call[1] for call in self.logged("group")],
                         ["group resume --or-start --overlap 7777 --yes --no-attach --link"])
        # The group runs in its own tmux session; its chat window is the same window, linked in.
        group = self.group_folder()
        settings = json.loads((group / "group.json").read_text())
        self.assertEqual((settings["job"], settings["link"]), ("7777", True))
        self.assertEqual(self.windows(settings["tmux"])[0], ("group·chat", "group"))
        self.assertIn("監督セッション: 窓「監督·claude」で起動（claude、新しい会話）", text)
        self.assertIn("グループチャット: 窓「group·chat」", text)
        self.assertIn("窓 0（shell）で agentrun assist か agentrun wizard", text)
        self.assertIn("Ctrl-b d で tmux から抜ける", text)

        # Again: the hold job, the overseer still in its window and the running group are left as they are.
        (group / "moderator.alive").write_text(str(time.time()))  # its moderator runs
        rc, text = self.quick("--yes", "--no-attach")
        self.assertEqual(rc, 0, text)
        self.assertIn("今ある確保ジョブを使います: job 7777", text)
        self.assertIn("監督セッションはもう動いています（窓 agentrun:監督·claude）", text)
        sessions_now = self.tmux("list-sessions", "-F", "#{session_name}").stdout.split()
        self.assertEqual(sorted(sessions_now), ["agentrun", settings["tmux"]])
        self.assertEqual(self.windows(), [("shell", ""), ("監督·claude", "overseer"), ("group·chat", "group")])
        self.assertEqual(len(self.logged("overseer")), 1)
        self.assertEqual(sorted((self.shared / "groups").iterdir()), [group])

        # Stopping the group (agentrun group stop, also what stop-all does) closes the linked window too.
        result = subprocess.run([str(self.fake / "runtime/agentrun/agentrun"), "group", "stop", "--yes"],
                                env=self.env, cwd=self.root, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.windows(), [("shell", ""), ("監督·claude", "overseer")])
        self.assertEqual(self.windows(settings["tmux"]), [])

    def test_ctrl_c_while_the_new_hold_job_waits_asks_whether_to_cancel_it(self):
        def interrupt(seconds):
            raise KeyboardInterrupt

        rc, text = self.quick("--yes", "--no-attach", tty=True, answers=["y"], sleep=interrupt)
        self.assertEqual(rc, 1, text)
        self.assertIn("割り当て待ちの確保ジョブ 7777 を取り消しますか？", text)
        self.assertEqual(self.scancel_log.read_text(), "7777\n")
        self.assertNotEqual(self.tmux("has-session", "-t", "=agentrun").returncode, 0)
        # Not asked without --yes on no terminal: nothing is made.
        self.set_jobs({})
        with self.assertRaisesRegex(ValueError, "--yes を付けるか"):
            self.quick("--no-attach")

    def test_without_the_shared_folder_only_the_hold_job_and_tmux_are_made(self):
        self.running()
        del self.env["AGENTRUN_SHARED_DIR"]
        rc, text = self.quick("--no-attach")
        self.assertEqual(rc, 0, text)
        self.assertIn("監督セッション: 共有フォルダが設定されていないので起動しません（agentrun shared set DIR", text)
        self.assertIn("グループチャット: 共有フォルダが設定されていないので起動しません", text)
        self.assertIn("今ある確保ジョブを使います: job 7777", text)
        self.assertFalse(self.sbatch_log.exists())
        self.assertEqual(self.windows(), [("shell", "")])
        self.assertFalse(self.calls.exists())

    def test_without_the_group_chat_extension_only_the_overseer_opens(self):
        self.running()
        self.registry.write_text(json.dumps({"extensions": []}))
        rc, text = self.quick("--no-attach")
        self.assertEqual(rc, 0, text)
        self.assertIn("グループチャット: 起動しません", text)
        self.assertEqual(self.windows(), [("shell", ""), ("監督·claude", "overseer")])
        self.assertEqual(self.logged("group", seconds=0), [])
        # Asked for by name, it says why not.
        self.tmux("kill-window", "-t", "=agentrun:1")
        rc, text = self.quick("--no-attach", "--group", "--no-overseer")
        self.assertIn("グループチャットの拡張（agent-groupchat）が登録されていないので起動しません", text)
        self.assertIn("監督セッション: 起動しません", text)
        self.assertEqual(self.windows(), [("shell", "")])

    def test_the_latest_overseer_conversation_of_the_agent_continues_unless_new(self):
        self.running()
        older = self.overseer_run("20261201_080000_assist_claude")
        latest = self.overseer_run("20261202_080000_resume-assist_claude")
        with mock.patch.dict(os.environ, self.env, clear=True):
            run_names.assign(latest, "週の進み具合")
        self.overseer_run("20261203_080000_assist_codex", agent="codex")  # another agent
        self.overseer_run("20261204_080000_assist_claude", group=str(self.shared / "groups/g"))  # a group member
        rc, text = self.quick("--no-attach", "--no-group")
        self.assertEqual(rc, 0, text)
        self.assertIn(f"監督セッション（claude、前回の会話 {latest.name} の続き）を窓 agentrun:監督·週の進み具合 で起動しました",
                      text)
        self.assertEqual(self.logged("overseer"),
                         [[str(self.workspace), f"overseer resume {latest.name} --overlap 7777", "1", "1"]])
        self.assertNotIn(older.name, text)
        # --new starts a new conversation (the running one closed first).
        self.tmux("kill-window", "-t", "=agentrun:1")
        rc, text = self.quick("--no-attach", "--no-group", "--new", "--overseer", "codex")
        self.assertEqual(rc, 0, text)
        self.assertEqual(self.logged("overseer", 2)[1][1], "overseer --agent codex --overlap 7777 --no-gh-broker")
        self.assertEqual(self.windows(), [("shell", ""), ("監督·codex", "overseer")])


    def test_an_overseer_run_with_no_conversation_saved_is_passed_over(self):
        # The newest one was quit before its CLI saved anything: resuming it could only fail.
        self.running()
        saved = self.overseer_run("20261201_080000_assist_claude")
        empty = self.overseer_run("20261202_080000_assist_claude", saved=False)
        rc, text = self.quick("--no-attach", "--no-group")
        self.assertEqual(rc, 0, text)
        self.assertEqual(self.logged("overseer")[0][1], f"overseer resume {saved.name} --overlap 7777")
        self.assertNotIn(empty.name, text)
        # With none that can be resumed, a new conversation starts.
        self.tmux("kill-window", "-t", "=agentrun:1")
        shutil.rmtree(saved)
        rc, text = self.quick("--no-attach", "--no-group")
        self.assertEqual(rc, 0, text)
        self.assertEqual(self.logged("overseer", 2)[1][1], "overseer --agent claude --overlap 7777 --no-gh-broker")
        self.assertIn("新しい会話", text)

    def test_a_previous_overseer_left_looking_live_counts_only_while_slurm_runs_it(self):
        # Its launcher died without the clean-up (home/ left, no session_finished.txt).
        self.running()
        stale = self.overseer_run("20261202_080000_assist_claude")
        (stale / "home").mkdir()
        (stale / "live").mkdir(exist_ok=True)
        for name, value in (("slurm_job_id.txt", "5555"), ("slurm_step_id.txt", "3"), ("hold_job.txt", "5555")):
            (stale / "live" / name).write_text(value + "\n")
        steps = self.root / "steps.json"
        steps.write_text("{}")
        self.env["TEST_SLURM_STEPS"] = str(steps)
        rc, text = self.quick("--no-attach", "--no-group")
        self.assertEqual(rc, 0, text)
        self.assertNotIn("まだ動いています", text)
        self.assertEqual(self.logged("overseer")[0][1], f"overseer resume {stale.name} --overlap 7777")
        # Its step still runs (another hold job): nothing new is started.
        self.tmux("kill-window", "-t", "=agentrun:1")
        jobs = json.loads(self.jobs.read_text())
        jobs["5555"] = {"name": "agentrun-hold", "state": "RUNNING", "partition": "cpu", "cpus": 64,
                        "workdir": str(self.folder)}
        self.set_jobs(jobs)
        steps.write_text(json.dumps({"5555.3": "agentrun-" + stale.name}))
        rc, text = self.quick("--no-attach", "--no-group", "--partition", "gpu")
        self.assertIn(f"前回の監督セッション {stale.name} はまだ動いています（{stale.name}（job 5555 の step 3））", text)
        self.assertEqual(len(self.logged("overseer", 2, seconds=0)), 1)
        self.assertEqual(self.windows(), [("shell", "")])

    def test_without_tmux_no_hold_job_is_made(self):
        with mock.patch.object(quick_start.tmux_windows, "available", return_value=False):
            with self.assertRaisesRegex(ValueError, "tmux が見つかりません"):
                self.quick("--yes", "--no-attach", sleep=self.let_it_run)
        self.assertFalse(self.sbatch_log.exists())

    def test_new_never_starts_a_second_group_while_one_runs(self):
        self.running()
        rc, text = self.quick("--no-attach", "--no-overseer", "--new")
        self.assertEqual(rc, 0, text)
        self.assertEqual([call[1] for call in self.logged("group")],
                         ["group start --overlap 7777 --yes --no-attach --link"])
        group = self.group_folder()
        # Again with --new (or "new" saved as the default): the running group is left as it is.
        rc, text = self.quick("--no-attach", "--no-overseer", "--new")
        self.assertEqual(rc, 0, text)
        self.assertIn("グループチャットはもう動いています（窓 agentrun:group·chat）", text)
        self.assertIn("グループチャット: もう動いています（窓「group·chat」）", text)
        self.assertEqual(len(self.logged("group", seconds=0)), 1)
        self.assertEqual(sorted((self.shared / "groups").iterdir()), [group])
        self.assertEqual(self.windows(), [("shell", ""), ("group·chat", "group")])
        # Not linked (taken out of agentrun by hand), it is still not started twice.
        self.tmux("unlink-window", "-t", "=agentrun:1")
        rc, text = self.quick("--no-attach", "--no-overseer", "--new")
        self.assertIn("グループチャットはもう動いています（tmux のセッション agentrun-group）", text)
        self.assertEqual(len(self.logged("group", seconds=0)), 1)
        self.assertEqual(sorted((self.shared / "groups").iterdir()), [group])

    def test_a_failed_group_command_is_reported_even_with_a_stale_group_window(self):
        self.running()
        rc, _ = self.quick("--no-attach", "--no-overseer", "--no-group")
        # A chat window left in agentrun by a group that no longer runs (its own session is gone).
        self.tmux("new-window", "-d", "-t", "=agentrun:", "-n", "group·chat", "sleep 60")
        self.tmux("set-option", "-w", "-t", "=agentrun:1", "@agentrun_kind", "group")
        self.tmux("set-option", "-w", "-t", "=agentrun:1", "@agentrun_group_window", "f" * 64)
        failing = types.SimpleNamespace(run=lambda *args, **kwargs: subprocess.CompletedProcess(args, 3),
                                        DEVNULL=subprocess.DEVNULL)
        with mock.patch.object(quick_start, "subprocess", failing):
            rc, text = self.quick("--no-attach", "--no-overseer", "--group")
        self.assertEqual(rc, 1, text)
        self.assertIn("グループチャット: 起動できませんでした（終了コード 3", text)


@unittest.skipUnless(GROUPCHAT.is_dir(), "agent-groupchat is not next to the capsule (the Docker cluster copies only the capsule; CI runs this file on the runner too)")
class QuickStartSettingsTests(QuickStartBase):
    def test_the_defaults_are_saved_privately_and_used_next_time(self):
        rc, text = self.quick("--save-only", "--partition", "small", "--time", "1-00:00:00", "--no-overseer",
                              "--no-group", "--new")
        self.assertEqual(rc, 0, text)
        path = self.home / ".agentrun/quick-start.json"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(path.read_text()), {"partition": "small", "time": "1-00:00:00",
                                                        "overseer": "none", "group": False, "continue": False})
        with mock.patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stdout(io.StringIO()) as out:
            quick_start.main(["--show-defaults"])
        self.assertEqual(out.getvalue().splitlines(),
                         ["small", "1-00:00:00", "none", "off", "new", "1", str(self.shared)])
        # Options still win over them; a broken file falls back to the built-in defaults.
        with mock.patch.dict(os.environ, self.env, clear=True):
            values = quick_start.effective(quick_start.parser().parse_args(["--overseer", "codex", "--continue"]))
            self.assertEqual((values["partition"], values["overseer"], values["continue"]), ("small", "codex", True))
            path.write_text("[1, 2")
            self.assertEqual(quick_start.load_settings(), quick_start.DEFAULTS)
            with self.assertRaisesRegex(ValueError, "制限時間の形式"):
                quick_start.effective(quick_start.parser().parse_args(["--time", "soon"]))

    def test_the_command_is_wired_into_agentrun(self):
        self.assertIn("agentrun quick-start", self.launcher("--help").stdout)
        self.assertIn("invalid choice", self.launcher("quick-start", "--overseer", "gpt", expected=2).stderr)
        self.assertIn("一緒に指定できません", self.launcher("quick-start", "--new", "--continue", expected=2).stderr)


class QuickStartWizardTests(QuickStartBase):
    STUB = 'source "$1"; wizard_cli() { printf "CLI_ARGS=%s\\n" "$*"; }; command_wizard'

    def test_the_first_menu_asks_and_runs_quick_start_then_offers_to_save(self):
        self.registry.write_text(json.dumps({"extensions": []}))
        # quick-start, partition (default), time (partition limit), overseer (Enter: claude), new,
        # Enter after the command, save, back in the first menu: cancel
        rc, output = self.execute([], ["4", "", "", "", "2", "", "y", ":cancel"],
                                  command=["bash", "-c", self.STUB, "bash", str(LAUNCHER)])
        self.assertEqual(rc, 130, output)
        self.assertIn("作業を始める（quick-start", output)
        self.assertIn("確保ジョブがないので、新しく作ります。", output)
        self.assertIn("partition gpu のノード node01 を確保します: CPU 64", output)
        lines = [line for line in output.replace("\r", "").splitlines() if line.startswith("CLI_ARGS=")]
        self.assertEqual(lines, ["CLI_ARGS=quick-start --partition gpu --overseer claude --new --yes --no-attach",
                                 "CLI_ARGS=quick-start --partition gpu --overseer claude --new --save-only"])
        self.assertIn("agentrun quick-start --partition gpu --overseer claude --new", output)


if __name__ == "__main__":
    unittest.main()
