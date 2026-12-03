"""The run inbox (runtime/agentrun/inbox.py) and its delivery by the shared hooks."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime/agentrun"))

import inbox  # noqa: E402


class InboxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.live = self.root / "runs/live"
        self.live.mkdir(parents=True)

    def tearDown(self):
        self.temp.cleanup()

    def test_put_take_and_render(self):
        first = inbox.put(self.live, "overseer", "  進み具合を教えて\x1b[31m\r\n2 行目 ", request="進み具合")
        second = inbox.put(self.live, "process", "プロセス train が終了しました（exit 0）。")
        self.assertEqual(first["text"], "進み具合を教えて[31m\n2 行目")  # ESC and CR never reach the CLI
        self.assertEqual(first["request"], "進み具合")
        self.assertEqual([p.stem for p in inbox.pending(self.live)], sorted([first["id"], second["id"]]))
        taken = inbox.take(self.live, "hook-stop")
        self.assertEqual([m["id"] for m in taken], sorted([first["id"], second["id"]]))
        self.assertEqual(inbox.pending(self.live), [])
        self.assertEqual(inbox.take(self.live, "terminal"), [])
        state = inbox.state(self.live, first["id"])
        self.assertEqual(state["via"], "hook-stop")
        self.assertIn("delivered_at", state)
        text = inbox.render(taken)
        self.assertRegex(text, r"^［監督セッション経由のユーザーの依頼 \d{4}-\d{2}-\d{2} \d{2}:\d{2}］\n進み具合を教えて")
        self.assertIn("\n\n［プロセス終了の通知 ", text)
        self.assertTrue(text.startswith(inbox.PREFIXES))

    def test_limits_and_refusals(self):
        with self.assertRaises(inbox.InboxError):
            inbox.put(self.live, "user", " \x1b ")
        with self.assertRaises(inbox.InboxError):
            inbox.put(self.live, "user", "x" * (inbox.TEXT_LIMIT + 1))
        with self.assertRaises(inbox.InboxError):
            inbox.put(self.live, "nobody", "x")
        with self.assertRaises(inbox.InboxError):
            inbox.put(self.root / "missing", "user", "x")
        for number in range(inbox.PENDING_LIMIT):
            inbox.put(self.live, "user", f"m{number}")
        with self.assertRaisesRegex(inbox.InboxError, "undelivered"):
            inbox.put(self.live, "user", "one more")

    def test_group_turns_may_be_longer(self):
        with self.assertRaises(inbox.InboxError):
            inbox.put(self.live, "user", "x" * (inbox.TEXT_LIMIT + 1))
        message = inbox.put(self.live, "group", "x" * 15000)
        self.assertTrue(inbox.render([message]).startswith("［グループチャット "))
        self.assertTrue(inbox.render([message]).startswith(inbox.PREFIXES))
        with self.assertRaises(inbox.InboxError):
            inbox.put(self.live, "group", "x" * 16001)

    def test_symlinked_inbox_is_not_written_or_read(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (self.live / "inbox").symlink_to(elsewhere)
        with self.assertRaisesRegex(inbox.InboxError, "symbolic link"):
            inbox.put(self.live, "user", "x")
        (elsewhere / "1.json").write_text(json.dumps({"id": "1", "kind": "user", "text": "planted"}))
        self.assertEqual(inbox.take(self.live, "hook-stop"), [])

    def test_symlinked_delivered_folder_stops_taking(self):
        inbox.put(self.live, "user", "x")
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (self.live / "inbox/delivered").symlink_to(elsewhere)
        self.assertEqual(inbox.take(self.live, "hook-stop"), [])
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_each_message_is_taken_once_by_concurrent_deliverers(self):
        for number in range(15):
            inbox.put(self.live, "user", f"m{number}")
        results = []
        threads = [threading.Thread(target=lambda: results.append(inbox.take(self.live, "x"))) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        ids = [m["id"] for batch in results for m in batch]
        self.assertEqual(len(ids), 15)
        self.assertEqual(len(set(ids)), 15)

    def test_stop_time(self):
        self.assertEqual(inbox.stopped_at(self.live), 0.0)
        inbox.mark_stopped(self.live)
        self.assertGreater(inbox.stopped_at(self.live), 0)


class HookDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.runs = self.root / "runs"
        self.live = self.runs / "live"
        self.live.mkdir(parents=True)
        self.env = dict(os.environ, AGENTRUN_DIR=str(self.runs), AGENTRUN_TIMEZONE="Asia/Tokyo",
                        HOME=str(self.root), SLURM_JOB_ID="1")

    def tearDown(self):
        self.temp.cleanup()

    def hook(self, name, payload, *prefix):
        result = subprocess.run(["python3", *prefix, str(ROOT / f"common/hooks/{name}.py")],
                                input=json.dumps(payload), env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout) if result.stdout.strip() else None

    def test_mid_turn_delivery_in_claude_code_and_codex(self):
        payload = {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}}
        self.assertIsNone(self.hook("update_run_status", payload))
        inbox.put(self.live, "overseer", "学習を止めて結果をまとめてください。")
        context = self.hook("update_run_status", payload)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("［監督セッション経由のユーザーの依頼 ", context)
        self.assertIn("学習を止めて", context)
        self.assertEqual(inbox.delivered(self.live)[0]["via"], "hook-midturn")
        self.assertIsNone(self.hook("update_run_status", payload))  # delivered once
        # A Claude Code subagent's tool call leaves the messages for the main agent.
        inbox.put(self.live, "user", "x")
        self.assertIsNone(self.hook("update_run_status", dict(payload, agent_id="sub")))
        self.assertEqual(len(inbox.pending(self.live)), 1)

    def test_stop_delivery_keeps_the_agent_working(self):
        inbox.put(self.live, "user", "今どこまで進みましたか？")
        answer = self.hook("session_log", {"hook_event_name": "Stop"})
        self.assertEqual(answer["decision"], "block")
        self.assertIn("［ユーザーからの伝言 ", answer["reason"])
        self.assertIn("session_log.md", answer["reason"])  # the log line is still asked for
        self.assertGreater(inbox.stopped_at(self.live), 0)
        # A stop that already continues because of a hook still gets new messages, then stops.
        inbox.put(self.live, "user", "もう 1 件")
        answer = self.hook("session_log", {"hook_event_name": "Stop", "stop_hook_active": True})
        self.assertIn("もう 1 件", answer["reason"])
        self.assertNotIn("session_log.md", answer["reason"])
        self.assertIsNone(self.hook("session_log", {"hook_event_name": "Stop", "stop_hook_active": True}))

    def test_antigravity_delivery(self):
        agy = [str(ROOT / "common/hooks/worker_hook.py"), "--antigravity"]

        def run(event, payload):
            result = subprocess.run(["python3", *agy, event, str(ROOT / "common/hooks/session_log.py")],
                                    input=json.dumps(payload), env=self.env, capture_output=True, text=True,
                                    timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        inbox.put(self.live, "process", "プロセス train が終了しました（exit 1）。")
        answer = run("PreInvocation", {"hookEventName": "PreInvocation"})
        self.assertIn("プロセス終了の通知", answer["injectSteps"][0]["systemMessage"]["systemMessage"])
        inbox.put(self.live, "user", "止めてください")
        answer = run("Stop", {"hookEventName": "Stop", "fullyIdle": True, "terminationReason": "NO_TOOL_CALL",
                              "continuationActive": True})
        self.assertEqual(answer["decision"], "continue")
        self.assertIn("止めてください", answer["reason"])

    def test_a_turn_that_failed_is_recorded_without_asking_for_a_line(self):
        # Claude's StopFailure (an API error ended the turn): the failure and the stop are recorded,
        # nothing is printed (its output is ignored), and waiting messages stay for the next turn.
        inbox.put(self.live, "user", "あとで読んでください")
        self.assertIsNone(self.hook("session_log", {"hook_event_name": "StopFailure", "error_type": "rate_limit"}))
        when, error = inbox.failed_at(self.live)
        self.assertGreater(when, 0)
        self.assertEqual(error, "rate_limit")
        self.assertGreaterEqual(inbox.stopped_at(self.live), when)
        self.assertEqual(len(inbox.pending(self.live)), 1)
        self.assertFalse((self.live / "session_log.md").exists())
        self.hook("session_log", {"hook_event_name": "StopFailure", "error": {"type": "authentication_failed"}})
        self.assertEqual(inbox.failed_at(self.live)[1], "authentication_failed")
        # The turn is over: the next tool call starts a new turn's clock, and a start prompt's turn
        # that failed no longer waits for its reply.
        (self.live / ".session_log_waiting").touch()
        self.hook("session_log", {"hook_event_name": "StopFailure", "error_type": "rate_limit"})
        self.assertFalse((self.live / ".session_log_waiting").exists())
        self.assertIs(json.loads((self.live / ".session_log_clock.json").read_text())["idle"], True)
        # The stop before a failure is kept (a reply that ended the turn before the failure stays).
        self.assertGreater(inbox.failed_mark(self.live)[2], 0)

    def test_reviewer_role_gets_nothing(self):
        inbox.put(self.live, "user", "x")
        result = subprocess.run(["python3", str(ROOT / "common/hooks/worker_hook.py"),
                                 str(ROOT / "common/hooks/session_log.py")], input=json.dumps({"hook_event_name": "Stop"}),
                                env=dict(self.env, AGENTRUN_ROLE="reviewer"), capture_output=True, text=True, timeout=30)
        self.assertEqual((result.returncode, result.stdout), (0, ""))
        self.assertEqual(len(inbox.pending(self.live)), 1)


class SendCommandTests(unittest.TestCase):
    """agentrun send: the user's own messages, from the login node."""

    def setUp(self):
        import sessions

        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.env = dict(os.environ, HOME=str(self.root / "home"), AGENTRUN_TIMEZONE="Asia/Tokyo")
        registry = self.root / "home/.agentrun/active-runs"
        registry.mkdir(parents=True)
        self.runs = {}
        for project, name, running in (("alpha", "r1", True), ("alpha", "r2", False), ("beta", "r1", True),
                                       ("beta", "r3", True)):
            run = self.root / project / ".agent-runs" / name
            run.mkdir(parents=True)
            sessions.init(run, "claude", str(self.root / project), "assist")
            (run / "home").mkdir(exist_ok=True)
            (run / "live").mkdir(exist_ok=True)
            if not running:
                (run / "live/session_finished.txt").write_text("done\n")
            (registry / f"{project}-{name}").symlink_to(run)
            self.runs[f"{project}/{name}"] = run
        overseer = self.root / "shared/overseer/.agent-runs/o1"
        overseer.mkdir(parents=True)
        sessions.init(overseer, "claude", str(self.root / "shared/overseer"), "assist")
        (overseer / "home").mkdir(exist_ok=True)
        (overseer / "overseer.json").write_text("{}")
        (registry / "o1").symlink_to(overseer)

    def tearDown(self):
        self.temp.cleanup()

    def send(self, *args):
        return subprocess.run([str(ROOT / "runtime/agentrun/agentrun"), "send", *args], env=self.env,
                              capture_output=True, text=True, timeout=60)

    def texts(self, key):
        return [m["text"] for m in map(inbox.read, inbox.pending(self.runs[key] / "live"))]

    def test_targets(self):
        listing = self.send("--list")
        self.assertEqual([line.split("\t")[0] for line in listing.stdout.splitlines()],
                         ["alpha/r1", "beta/r1", "beta/r3"])  # finished runs and overseers are left out
        result = self.send("r3", "結果を report.md にまとめてください")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("送りました: beta/r3", result.stdout)
        self.assertEqual(self.texts("beta/r3"), ["結果を report.md にまとめてください"])
        message = inbox.read(inbox.pending(self.runs["beta/r3"] / "live")[0])
        self.assertEqual((message["kind"], message["from"]), ("user", "user"))
        result = self.send("r1", "x")
        self.assertEqual(result.returncode, 1)
        self.assertIn("PROJECT/RUN", result.stderr)
        self.assertIn("alpha/r1, beta/r1", result.stderr)
        result = self.send("r2", "x")
        self.assertEqual(result.returncode, 1)
        self.assertIn("ありません", result.stderr)
        self.assertEqual(self.send("alpha/r1", "beta/r1", "両方へ").returncode, 0)
        self.assertEqual(self.texts("alpha/r1"), ["両方へ"])
        self.assertEqual(self.texts("beta/r1"), ["両方へ"])

    def test_all_project_file_and_status(self):
        self.assertEqual(self.send("--all", "進み具合を 1 行で").returncode, 0)
        for key in ("alpha/r1", "beta/r1", "beta/r3"):
            self.assertEqual(self.texts(key), ["進み具合を 1 行で"])
        self.assertEqual(self.texts("alpha/r2"), [])
        self.assertEqual(self.send("--project", "alpha", "alpha だけ").returncode, 0)
        self.assertEqual(self.texts("alpha/r1"), ["進み具合を 1 行で", "alpha だけ"])
        note = self.root / "note.txt"
        note.write_text("ファイルから\n2 行目\n")
        self.assertEqual(self.send("beta/r3", "--file", str(note)).returncode, 0)
        self.assertIn("ファイルから\n2 行目", self.texts("beta/r3"))
        inbox.take(self.runs["beta/r3"] / "live", "terminal")
        status = self.send("--status", "beta/r3")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("beta/r3", status.stdout)
        self.assertIn("届いた", status.stdout)
        self.assertIn("（入力欄）", status.stdout)
        self.assertIn("ユーザーからの伝言", status.stdout)
        self.assertEqual(self.send("--status").returncode, 0)

    def test_wait_prints_the_reply(self):
        import sessions
        from datetime import datetime, timezone

        run = self.runs["beta/r3"]
        transcript = sessions.state_dir(run, sessions.manifest(run)) / ".claude/projects/-workspace/s1.jsonl"
        transcript.parent.mkdir(parents=True)

        def agent():
            for _ in range(400):
                if inbox.take(run / "live", "terminal"):
                    break
                threading.Event().wait(0.05)
            stamp = datetime.now(timezone.utc).isoformat()
            records = [{"sessionId": "s1", "type": "assistant", "uuid": f"a{i}", "timestamp": stamp, "cwd": "/workspace",
                        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}
                       for i, text in enumerate(("テストは通りました。", "."))]
            transcript.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records))
            threading.Event().wait(0.1)
            inbox.mark_stopped(run / "live")

        worker = threading.Thread(target=agent)
        worker.start()
        result = self.send("r3", "--wait", "30", "テストの結果は？")
        worker.join()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("== beta/r3 ==\nテストは通りました。", result.stdout)
        result = self.send("alpha/r1", "--wait", "1", "返事のない問い")
        self.assertEqual(result.returncode, 1)
        self.assertIn("時間内に返答がありませんでした", result.stdout)
        self.assertNotEqual(self.send("r3", "--wait", "0", "x").returncode, 0)

    def test_usage_errors(self):
        self.assertEqual(self.send().returncode, 2)
        self.assertEqual(self.send("r3").returncode, 2)  # no text
        self.assertEqual(self.send("--all", "--project", "alpha").returncode, 2)


if __name__ == "__main__":
    unittest.main()
