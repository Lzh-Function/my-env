import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = ROOT / "bin/procwatch"
sys.path.insert(0, str(ROOT))


class ProcwatchTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.work = self.root / "work"
        self.work.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("PROCWATCH_")}
        self.env["PROCWATCH_DIR"] = str(self.state)

    def tearDown(self):
        for record in self.state.glob("*.json"):
            data = json.loads(record.read_text())
            if data.get("pgid") and data.get("exit_code") is None and data.get("signal") is None:
                try:
                    os.killpg(data["pgid"], 9)
                except ProcessLookupError:
                    pass
        self.temp.cleanup()

    def cli(self, *args, expected=0, stdin=None, cwd=None, **env):
        result = subprocess.run([str(LAUNCHER), *args], cwd=cwd or self.work, input=stdin, text=True,
                                capture_output=True, env=dict(self.env, **env), timeout=60)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def record(self, name):
        return json.loads((self.state / f"{name}.json").read_text())

    def test_start_records_exit_code_and_wait_times_out_while_running(self):
        output = self.cli("start", "train", "--", "bash", "-c", "echo loss 0.5; sleep 2; echo done; exit 3")
        self.assertIn("開始しました: train", output)
        record = self.record("train")
        self.assertEqual(record["cwd"], str(self.work))
        self.assertIsInstance(record["pid"], int)
        self.assertIn("実行中", self.cli("wait", "train", "--timeout", "0.5", expected=124))
        output = self.cli("wait", "train")
        self.assertIn("train: 終了（exit 3）", output)
        self.assertIn("loss 0.5\ndone", output)
        record = self.record("train")
        self.assertEqual((record["exit_code"], record["seen"]), (3, True))
        self.assertIn("終了（exit 3）", self.cli("list"))
        self.assertIn("実行中のプロセスはありません", self.cli("list", "--running"))

    def test_interactive_parent_gets_a_finite_default_without_stopping_the_job(self):
        from agent_procwatch import cli

        record = {"name": "train", "pid": os.getpid(), "started_epoch": 1000}
        self.state.mkdir()
        path = self.state / "train.json"
        path.write_text(json.dumps(record))
        with patch.dict(os.environ, PROCWATCH_DIR=str(self.state), AGENTRUN_ROLE="worker",
                        PROCWATCH_NOTIFY_INBOX=str(self.root / "inbox")), \
                patch.object(cli.time, "monotonic", side_effect=[100., 400.]), patch.object(cli, "out") as out:
            self.assertEqual(cli.wait(["train"], None), 124)
            self.assertIn("wait-any", out.call_args.args[0])
        self.assertEqual(self.record("train"), record)
        for value in ("inf", "nan"):
            self.cli("wait", "train", "--timeout", value, expected=2)

    def test_a_running_name_is_refused_and_a_finished_one_is_kept_aside(self):
        self.cli("start", "job", "--", "sleep", "30")
        self.assertIn("既に使われています", self.cli("start", "job", "--", "true", expected=2))
        self.assertIn("シグナル 15 で停止", self.cli("stop", "job", "--grace", "3"))
        self.cli("start", "job", "--", "true")
        self.cli("wait", "job", "--timeout", "10")
        old = sorted(p.name for p in (self.state / "old").iterdir())
        self.assertEqual(len(old), 2)
        self.assertEqual({Path(n).suffix for n in old}, {".json", ".log"})
        self.assertEqual(self.record("job")["exit_code"], 0)

    def test_stop_kills_the_whole_process_group(self):
        self.cli("start", "tree", "--", "bash", "-c", "sleep 60 & sleep 60; wait")
        time.sleep(0.5)
        pgid = self.record("tree")["pgid"]
        self.cli("stop", "tree", "--grace", "3")
        time.sleep(0.3)
        alive = subprocess.run(["pgrep", "-g", str(pgid)], capture_output=True, text=True).stdout.split()
        self.assertEqual(alive, [])

    def test_a_vanished_process_is_lost_not_running(self):
        self.cli("start", "gone", "--", "sleep", "60")
        record = self.record("gone")
        os.kill(record["supervisor_pid"], 9)  # nothing is left to record the end
        os.killpg(record["pgid"], 9)
        time.sleep(0.3)
        self.assertIn("行方不明", self.cli("status", "gone"))

    def test_a_command_that_cannot_start_is_recorded_as_exit_127(self):
        self.assertIn("起動できませんでした", self.cli("start", "bad", "--", "no-such-command-xyz", expected=1))
        self.assertEqual(self.record("bad")["exit_code"], 127)

    def test_names_and_arguments_are_checked(self):
        self.assertIn("名前に使えるのは", self.cli("start", "../x", "--", "true", expected=2))
        self.assertIn("-- のあとに", self.cli("start", "x", expected=2))
        self.assertIn("という記録はありません", self.cli("status", "nothing", expected=2))

    def test_stop_hook_holds_unattended_agents_only_and_speaks_each_cli(self):
        self.cli("start", "eval", "--", "sleep", "3")
        # Off unless asked: interactive sessions answer at once.
        self.assertEqual(self.cli("hook", "stop", stdin=json.dumps({"cwd": str(self.work)})), "")
        claude = json.loads(self.cli("hook", "stop", "--on-stop", "block", stdin=json.dumps({"cwd": str(self.work)})))
        self.assertEqual(claude["decision"], "block")
        self.assertIn("procwatch wait eval --timeout 540", claude["reason"])
        agy = json.loads(self.cli("hook", "stop", stdin=json.dumps({"hookEventName": "Stop", "cwd": str(self.work)}),
                                  PROCWATCH_ON_STOP="block"))
        self.assertEqual(agy["decision"], "continue")
        # Another project's processes do not hold this agent, unless the scope is everything.
        other = self.root / "other"
        other.mkdir()
        self.assertEqual(self.cli("hook", "stop", "--on-stop", "block", stdin=json.dumps({"cwd": str(other)})), "")
        self.assertIn("block", self.cli("hook", "stop", "--on-stop", "block", stdin=json.dumps({"cwd": str(other)}),
                                        PROCWATCH_SCOPE="all"))
        self.assertIn("eval: 終了（exit 0）", self.cli("wait"))  # no names: every running process
        # Read with wait: nothing holds the agent any more.
        self.assertEqual(self.cli("hook", "stop", "--on-stop", "block", stdin=json.dumps({"cwd": str(self.work)})), "")
        # Never read: reminded once, then let go.
        self.cli("start", "unread", "--", "true")
        time.sleep(0.5)
        reminder = json.loads(self.cli("hook", "stop", "--on-stop", "block", stdin="{}"))
        self.assertIn("have not looked at their results", reminder["reason"])
        self.assertEqual(self.cli("hook", "stop", "--on-stop", "block", stdin="{}"), "")
        # Broken input never fails the agent's turn.
        self.assertEqual(self.cli("hook", "stop", "--on-stop", "block", stdin="not json"), "")
        self.assertEqual(self.cli("hook", "stop", stdin="{\"hookEventName\": \"Stop\"}"), "{}\n")

    def test_run_shows_output_and_hands_long_processes_over(self):
        result = subprocess.run([str(LAUNCHER), "run", "--", "bash", "-c", "echo quick; exit 4"], cwd=self.work,
                                env=self.env, text=True, capture_output=True, timeout=30)
        self.assertEqual((result.returncode, result.stdout), (4, "quick\n"))
        result = subprocess.run([str(LAUNCHER), "run", "--name", "slow", "--detach-after", "1", "--",
                                 "bash", "-c", "echo begin; sleep 3; echo end"], cwd=self.work,
                                env=self.env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 124, result.stdout + result.stderr)
        self.assertIn("begin", result.stdout)
        self.assertIn("止めずに記録に引き継ぎました: slow", result.stdout)
        output = self.cli("wait", "slow", "--timeout", "20")
        self.assertIn("slow: 終了（exit 0）", output)
        self.assertIn("begin\nend", output)
        names = [p.stem for p in self.state.glob("*.json")]
        self.assertTrue(any(n.startswith("bash-") or n.startswith("echo-") for n in names), names)

    def test_an_ended_process_is_announced_in_the_inbox_unless_its_result_was_seen(self):
        live = self.root / "live"
        live.mkdir()
        inbox = live / "inbox"

        def notices(count, timeout=20):
            deadline = time.time() + timeout
            while time.time() < deadline:
                found = sorted(p for p in inbox.glob("*.json")) if inbox.is_dir() else []
                if len(found) >= count:
                    return [json.loads(p.read_text()) for p in found]
                time.sleep(0.2)
            return [json.loads(p.read_text()) for p in sorted(inbox.glob("*.json"))] if inbox.is_dir() else []

        guidance = self.cli("start", "train", "--", "bash", "-c", "exit 3",
                            PROCWATCH_NOTIFY_INBOX=str(inbox), AGENTRUN_ROLE="orchestrator")
        self.assertIn("agent-delegate process train", guidance)
        self.assertIn("応答を終えて通知", guidance)
        self.assertIn("不調時のみ", guidance)
        self.assertIn("agent-delegate wait-any --timeout 300", guidance)
        [message] = notices(1)
        self.assertEqual((message["kind"], message["from"], message["process"]), ("process", "procwatch", "train"))
        self.assertEqual(message["exit_code"], 3)
        self.assertEqual(message["started_epoch"], self.record("train")["started_epoch"])
        self.assertEqual(message["id"], self.record("train")["notification_id"])
        self.assertLessEqual(message["started_epoch"], message["ended_epoch"])
        self.assertLessEqual(message["ended_epoch"], message["created_at"])
        self.assertIn("プロセス train が終了しました（exit 3）。ログ: ", message["text"])
        self.assertTrue(message["id"].endswith(".json") is False and len(message["id"]) > 20)
        # Seen in the foreground (`run`) or by `wait`: nothing to announce.
        self.cli("run", "--name", "quick", "--", "true", PROCWATCH_NOTIFY_INBOX=str(inbox))
        guidance = self.cli("start", "waited", "--", "sleep", "0.5", PROCWATCH_NOTIFY_INBOX=str(inbox),
                            AGENTRUN_ROLE="worker")
        self.assertIn("procwatch status waited", guidance)
        self.assertIn("不調時のみ", guidance)
        self.assertIn("agent-delegate wait-any", guidance)
        self.cli("wait", "waited")
        time.sleep(4)
        self.assertEqual(len(notices(1, timeout=0)), 1)
        # Without the setting (outside agentrun, or a batch run) nothing is written.
        self.assertIn("procwatch wait plain", self.cli("start", "plain", "--", "true"))
        time.sleep(4)
        self.assertEqual(len(notices(1, timeout=0)), 1)

    def test_reuse_during_grace_and_a_reported_launch_error_do_not_send_false_notices(self):
        inbox = self.root / "inbox"
        settings = {"PROCWATCH_NOTIFY_INBOX": str(inbox)}
        self.cli("start", "again", "--", "true", **settings)
        deadline = time.monotonic() + 5
        while self.record("again").get("ended_epoch") is None:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)
        self.cli("start", "again", "--", "bash", "-c", "exit 4", **settings)
        self.cli("start", "bad", "--", "command-does-not-exist-agentrun", expected=1, **settings)
        self.assertTrue(self.record("bad")["seen"])
        time.sleep(4)
        notice, = [json.loads(p.read_text()) for p in inbox.glob("*.json")]
        self.assertEqual((notice["process"], notice["exit_code"]), ("again", 4))

    def test_pretool_hook_refuses_background_launches_in_each_cli(self):
        def claude(command, **extra):
            payload = {"tool_name": "Bash", "tool_input": {"command": command, **extra}}
            return subprocess.run([str(LAUNCHER), "hook", "pretool"], input=json.dumps(payload), text=True,
                                  capture_output=True, env=self.env, timeout=30)

        for command in ("nohup python train.py > log 2>&1 &", "python train.py &", "setsid python x.py",
                        "tmux new -d -s t 'python x.py'", "screen -dmS t python x.py", "(sleep 5 &)"):
            result = claude(command)
            self.assertEqual(result.returncode, 2, command)
            self.assertIn("procwatch start NAME", result.stderr)
        for command in ("ls 2>&1 | head", "make &> build.log", "a && b", "curl 'https://x?a=1&b=2'",
                        "python a.py & python b.py & wait", "procwatch start t -- bash -c 'sleep 1 &'"):
            self.assertEqual(claude(command).returncode, 0, command)
        self.assertEqual(claude("sleep 100", run_in_background=True).returncode, 2)
        self.assertEqual(claude("procwatch wait t", run_in_background=True).returncode, 0)
        self.assertEqual(claude("nohup x &").returncode, 2)
        self.env["PROCWATCH_GUARD"] = "off"
        self.assertEqual(claude("nohup x &").returncode, 0)
        del self.env["PROCWATCH_GUARD"]
        agy = {"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": "python x.py &"}}}
        self.assertEqual(json.loads(self.cli("hook", "pretool", stdin=json.dumps(agy)))["decision"], "deny")
        agy["toolCall"]["args"]["CommandLine"] = "ls"
        self.assertEqual(json.loads(self.cli("hook", "pretool", stdin=json.dumps(agy))), {"decision": "allow"})
        for command in ("procwatch start train --ram 8G --gpu auto -- python train.py",
                        "procwatch run --ram-limit=4G --gpu 0 -- bash -c 'make && make test'"):
            self.assertEqual(claude(command).returncode, 0)
            self.assertEqual(claude(["bash", "-lc", command]).returncode, 0)  # Codex argv
            agy["toolCall"]["args"]["CommandLine"] = command
            self.assertEqual(json.loads(self.cli("hook", "pretool", stdin=json.dumps(agy))), {"decision": "allow"})

    def test_prompt_and_hook_settings_are_printed(self):
        self.assertIn("procwatch start NAME -- COMMAND", self.cli("prompt"))
        self.assertIn("--ram-limit", self.cli("prompt"))
        shown = self.cli("hooks", "show", "claude")
        self.assertIn("hook stop --on-stop block", shown)
        self.assertIn("hook pretool", shown)
        self.assertIn("\"Stop\"", shown)


if __name__ == "__main__":
    unittest.main()
