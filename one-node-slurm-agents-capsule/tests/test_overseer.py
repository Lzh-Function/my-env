"""The overseer session: the shared folder, the project list and the reader service."""

import contextlib
import io
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime/agentrun"))
import overseer
import sessions
from obsidian_note import zone
from support import write_jsonl

LAUNCHER = ROOT / "runtime/agentrun/agentrun"
CLIENT = ROOT / "runtime/agentrun/overseer-client"
SERVICE = ROOT / "runtime/agentrun/overseer.py"
ID = "12345678-1234-1234-1234-123456789abc"
CAPSULE = ("You are running inside an HPC agent capsule.\n\nThis is an interactive session. "
           "Wait for the user's first instruction. Do not read files.")


def iso(moment):
    return moment.astimezone().isoformat()


class OverseerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="overseer tests ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.shared = self.root / "shared area"
        self.env = {key: value for key, value in os.environ.items()
                    if key not in ("AGENTRUN_SHARED_DIR", "AGENTRUN_SHARED_FILE", "AGENTRUN_SECRETS_FILE",
                                   "AGENTRUN_EXTENSIONS_FILE", "AGENTRUN_HISTORY_DIR")}
        self.env.update(HOME=str(self.home), AGENTRUN_TIMEZONE="Asia/Tokyo")
        environment = patch.dict(os.environ, self.env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.now = datetime.now(zone()).replace(second=0, microsecond=0)

    # -- fixtures ---------------------------------------------------------------

    def project(self, name):
        repo = self.root / name
        (repo / ".agent-runs").mkdir(parents=True, exist_ok=True)
        return repo

    def make_run(self, repo, name, agent, prompt=CAPSULE, log=(), report=None, title=None):
        run = repo / ".agent-runs" / name
        run.mkdir(parents=True)
        sessions.init(run, agent, str(repo), "assist")
        (run / "home").mkdir(exist_ok=True)
        (run / "live").mkdir(exist_ok=True)
        (run / "artifacts").mkdir(exist_ok=True)
        (run / "prompt.txt").write_text(prompt)
        if log:
            (run / "live/session_log.md").write_text("".join(f"- {time} {text}\n" for time, text in log))
        if report is not None:
            (run / "artifacts/report.md").write_text(report)
        if title:
            (run / "artifacts/run_title.txt").write_text(title + "\n")
        return run

    def store(self, run):
        return sessions.state_dir(run, sessions.manifest(run))

    def claude_conversation(self, run, turns, subagent=None):
        base = {"sessionId": ID, "version": "2.fixture", "cwd": "/workspace"}
        project = self.store(run) / ".claude/projects/-workspace"
        records = []
        for index, (moment, role, text) in enumerate(turns):
            records.append({**base, "type": role, "uuid": f"u{index}", "timestamp": iso(moment),
                            "message": {"role": role, "content": [{"type": "text", "text": text}]}})
        records.append({**base, "type": "assistant", "uuid": "tool", "timestamp": iso(turns[-1][0]),
                        "message": {"role": "assistant", "content": [
                            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -q"}}]}})
        write_jsonl(project / f"{ID}.jsonl", records)
        if subagent:
            write_jsonl(project / ID / "subagents/agent-child.jsonl", [
                {**base, "type": "assistant", "agentId": "child", "isSidechain": True, "timestamp": iso(turns[0][0]),
                 "message": {"role": "assistant", "content": [{"type": "text", "text": subagent}]}}])

    def codex_conversation(self, run, turns):
        records = [{"type": "session_meta", "payload": {"id": ID, "cli_version": "fixture", "source": "cli"}}]
        for moment, role, text in turns:
            records.append({"type": "response_item", "timestamp": iso(moment), "payload": {
                "type": "message", "role": role,
                "content": [{"type": "output_text" if role == "assistant" else "input_text", "text": text}]}})
        write_jsonl(self.store(run) / ".codex/sessions/2026/11/30/rollout.jsonl", records)

    def agy_conversation(self, run, turns):
        steps = []
        for index, (moment, role, text) in enumerate(turns):
            if role == "user":
                steps.append({"type": "USER_INPUT", "step_index": index, "created_at": iso(moment), "source": "USER_EXPLICIT",
                              "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>"})
            else:
                steps.append({"type": "PLANNER_RESPONSE", "step_index": index, "created_at": iso(moment), "content": text})
        logs = self.store(run) / ".gemini/antigravity-cli/brain" / ID / ".system_generated/logs"
        write_jsonl(logs / "transcript_full.jsonl", steps)

    def set_shared(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(overseer.shared_command(["set", str(self.shared)]), 0)

    def ask(self, command, **args):
        return overseer.answer(self.shared, overseer.workspace(self.shared) / ".agent-runs",
                               {"command": command, "args": args})

    def stamp(self, days=0, hours=0):
        return (self.now - timedelta(days=days, hours=hours)).strftime("%Y-%m-%d %H:%M")

    # -- the shared folder ------------------------------------------------------

    def test_without_the_shared_folder_launches_change_nothing(self):
        repo = self.project("alpha")
        run = self.make_run(repo, "20261130_100000_assist_claude", "claude")
        self.assertIsNone(overseer.shared_dir())
        self.assertEqual(overseer.register(run), 0)
        self.assertFalse((self.home / ".agentrun").exists())
        self.assertEqual(overseer.prepare(), 2)

    def test_shared_folder_setting_seeds_known_projects_and_launches_add_new_ones(self):
        known = self.project("known")
        self.make_run(known, "20261120_100000_assist_codex", "codex")
        # A project this parent archived before the setting existed.
        history = self.home / ".agentrun/history"
        history.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(history / "index.sqlite3")) as db, db:
            db.execute("CREATE TABLE conversations (archive_id TEXT, run_parent TEXT)")
            db.execute("INSERT INTO conversations VALUES ('a', ?)", (str(known / ".agent-runs"),))
        self.set_shared()
        self.assertEqual(json.loads((self.home / ".agentrun/shared.json").read_text()), {"dir": str(self.shared)})
        self.assertEqual(overseer.shared_dir(), self.shared)
        entries = [json.loads(p.read_text())["runs"] for p in (self.shared / "projects").glob("*.json")]
        self.assertEqual(entries, [str((known / ".agent-runs").resolve())])
        later = self.project("later")
        run = self.make_run(later, "20261130_100000_assist_claude", "claude")
        overseer.register(run)
        overseer.register(run)  # once per project
        self.assertEqual(len(list((self.shared / "projects").glob("*.json"))), 2)
        # The overseer's own runs are not a project it watches.
        workspace = Path(subprocess.run([sys.executable, str(SERVICE), "prepare"], text=True, capture_output=True,
                                        check=True).stdout.strip())
        self.assertEqual(workspace, self.shared / "overseer")
        own = self.make_run(workspace, "20261130_110000_assist_claude", "claude")
        overseer.register(own)
        self.assertEqual(len(list((self.shared / "projects").glob("*.json"))), 2)
        # The environment variable wins; unset removes only the setting.
        with patch.dict(os.environ, AGENTRUN_SHARED_DIR=str(self.root / "other")):
            self.assertEqual(overseer.shared_dir(), self.root / "other")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(overseer.shared_command(["unset"]), 0)
        self.assertIsNone(overseer.shared_dir())
        self.assertTrue((self.shared / "projects").is_dir())

    def test_a_broken_or_unwritable_shared_folder_only_warns_at_launch(self):
        run = self.make_run(self.project("alpha"), "20261130_100000_assist_claude", "claude")
        config = self.home / ".agentrun/shared.json"
        config.parent.mkdir(parents=True)
        for content in ("{bad", '{"dir": 5}'):
            config.write_text(content)
            self.assertIsNone(overseer.shared_dir())
            self.assertEqual(overseer.register(run), 0)
        self.set_shared()
        (self.shared / "projects").chmod(0o500)
        self.addCleanup((self.shared / "projects").chmod, 0o700)
        if os.access(self.shared / "projects", os.W_OK):
            self.skipTest("permissions are not enforced for this user")
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            self.assertEqual(overseer.register(run), 0)
        self.assertIn("書き込めない", errors.getvalue())
        self.assertNotIn("Traceback", errors.getvalue())

    # -- reading ----------------------------------------------------------------

    def three_projects(self):
        self.set_shared()
        alpha, beta, gamma = self.project("alpha"), self.project("beta"), self.project("gamma")
        early = self.now - timedelta(days=2)
        claude = self.make_run(alpha, "20261128_100000_assist_claude", "claude", title="Tokenizer fix",
                               log=[(self.stamp(days=2), "トークナイザのバグを直した"), (self.stamp(days=20), "古い作業")])
        self.claude_conversation(claude, [(early - timedelta(minutes=5), "user", CAPSULE),
                                          (early, "user", "トークナイザを直して"),
                                          (early + timedelta(minutes=3), "assistant", "直しました。テストも通りました。")],
                                 subagent="SUBAGENT TEXT")
        codex = self.make_run(beta, "20261129_090000_experiment_codex", "codex",
                              prompt="You are running inside an HPC agent capsule.\n\nUser goal:\ntrain the baseline\n\nRequired outputs: ...",
                              log=[(self.stamp(hours=5), "ベースラインの学習を回した")], report="# Report\n\nloss 0.12\n")
        self.codex_conversation(codex, [(self.now - timedelta(hours=6), "user", "train the baseline"),
                                        (self.now - timedelta(hours=5), "assistant", "学習が終わりました")])
        agy = self.make_run(gamma, "20261130_080000_assist_antigravity", "antigravity",
                            log=[(self.stamp(hours=1), "論文の図を作った")])
        self.agy_conversation(agy, [(self.now - timedelta(hours=2), "user", "図を作って"),
                                    (self.now - timedelta(hours=1), "assistant", "図を作りました")])
        for run in (claude, codex, agy):
            overseer.register(run)
        shutil.rmtree(codex / "home")  # a finished batch run
        (codex / "live/session_finished.txt").write_text("0\n")
        return claude, codex, agy

    def test_list_and_log_cover_every_project_in_a_period(self):
        claude, codex, agy = self.three_projects()
        listing = self.ask("list")["text"]
        self.assertIn("3 sessions in 3 projects", listing)
        self.assertIn("alpha/20261128_100000_assist_claude  running  interactive claude", listing)
        self.assertIn("beta/20261129_090000_experiment_codex  ended  batch codex", listing)
        self.assertIn("goal: train the baseline", listing)
        self.assertIn("title: Tokenizer fix", listing)
        self.assertIn("report: yes", listing)
        self.assertIn("last: " + self.stamp(hours=1) + " 論文の図を作った", listing)
        self.assertIn("gamma", self.ask("list", project="gam")["text"])
        self.assertNotIn("alpha", self.ask("list", project="gam")["text"])
        log = self.ask("log", since="week" if self.now.weekday() >= 2 else "3d")["text"]
        for line in ("トークナイザのバグを直した", "ベースラインの学習を回した", "論文の図を作った"):
            self.assertIn(line, log)
        self.assertNotIn("古い作業", log)
        self.assertIn("古い作業", self.ask("log", runs=["alpha/20261128_100000_assist_claude"], since="30d")["text"])
        only = self.ask("log", runs=["20261130_080000_assist_antigravity"], since="12h")["text"]
        self.assertIn("論文の図を作った", only)
        self.assertNotIn("トークナイザ", only)
        self.assertIn("No session log lines", self.ask("log", since="2020-01-01", until="2020-01-02")["text"])
        self.assertIn("unknown time", self.ask("log", since="last tuesday")["error"])

    def test_read_shows_the_conversation_of_each_agent_without_subagents_or_start_prompts(self):
        self.three_projects()
        text = self.ask("read", run="20261128_100000_assist_claude")["text"]
        self.assertIn("User:\nトークナイザを直して", text)
        self.assertIn("Assistant:\n直しました。テストも通りました。", text)
        self.assertNotIn("HPC agent capsule", text)
        self.assertNotIn("SUBAGENT TEXT", text)
        self.assertNotIn("pytest -q", text)
        self.assertIn("tool: Bash", self.ask("read", run="20261128_100000_assist_claude", tools=True)["text"])
        self.assertIn("Showing 1 of 2", self.ask("read", run="20261128_100000_assist_claude", last=1)["text"])
        self.assertIn("学習が終わりました", self.ask("read", run="beta/20261129_090000_experiment_codex")["text"])
        agy = self.ask("read", run="20261130_080000_assist_antigravity", since="12h")["text"]
        self.assertIn("User:\n図を作って", agy)
        self.assertIn("図を作りました", agy)
        self.assertIn("Showing 0 of 0", self.ask("read", run="20261130_080000_assist_antigravity",
                                                 since="2020-01-01", until="2020-01-02")["text"])
        self.assertIn("no run named", self.ask("read", run="nothing")["error"])

    def test_a_new_turn_is_read_at_once_and_reports_come_from_batch_runs(self):
        claude, codex, _ = self.three_projects()
        self.assertNotIn("さらに直した", self.ask("read", run=claude.name)["text"])
        path = next(self.store(claude).glob(".claude/projects/*/*.jsonl"))
        with path.open("a") as stream:
            stream.write(json.dumps({"sessionId": ID, "type": "assistant", "uuid": "new", "timestamp": iso(self.now),
                                     "message": {"role": "assistant", "content": [{"type": "text", "text": "さらに直した"}]}}) + "\n")
        self.assertIn("さらに直した", self.ask("read", run=claude.name)["text"])
        self.assertIn("loss 0.12", self.ask("report", run=codex.name)["text"])
        self.assertIn("has no report", self.ask("report", run=claude.name)["text"])

    def test_files_planted_as_symlinks_are_never_read(self):
        claude, codex, _ = self.three_projects()
        secret = self.root / "secret.txt"
        secret.write_text("- 2026-11-30 10:00 TOP SECRET\n")
        (codex / "artifacts/report.md").unlink()
        (codex / "artifacts/report.md").symlink_to(secret)
        (claude / "live/session_log.md").unlink()
        (claude / "live/session_log.md").symlink_to(secret)
        store = self.store(claude) / ".claude/projects/-workspace"
        (store / "planted.jsonl").symlink_to(secret)
        for reply in (self.ask("report", run=codex.name), self.ask("log", since="30d"), self.ask("read", run=claude.name),
                      self.ask("list")):
            self.assertNotIn("TOP SECRET", json.dumps(reply, ensure_ascii=False))

    def test_an_unreadable_project_is_left_out_and_the_cache_stays_bounded(self):
        claude, _, _ = self.three_projects()
        locked = self.root / "beta/.agent-runs"
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        if os.access(locked, os.R_OK):
            self.skipTest("permissions are not enforced for this user")
        listing = self.ask("list", since="30d")["text"]
        self.assertIn("alpha/20261128_100000_assist_claude", listing)
        self.assertNotIn("beta/", listing)
        with patch.object(overseer, "CACHE_CHARS", 1):
            self.ask("read", run="alpha/20261128_100000_assist_claude")
            self.ask("read", run="gamma/20261130_080000_assist_antigravity")
            self.assertEqual(len(overseer._CACHE), 1)

    def test_same_run_name_in_two_projects_needs_the_project(self):
        self.set_shared()
        for name in ("alpha", "beta"):
            run = self.make_run(self.project(name), "20261130_100000_assist_claude", "claude")
            overseer.register(run)
        self.assertIn("alpha/20261130_100000_assist_claude", self.ask("read", run="20261130_100000_assist_claude")["error"])
        self.assertIn("beta/20261130_100000_assist_claude", self.ask("read", run="beta/20261130_100000_assist_claude")["text"])

    def test_time_words(self):
        monday = overseer.parse_when("week")
        self.assertEqual((monday.weekday(), monday.hour, monday.minute), (0, 0, 0))
        self.assertEqual(overseer.parse_when("2026-11-23", end=True) - overseer.parse_when("2026-11-23"), timedelta(days=1))
        self.assertEqual(overseer.parse_when("2026-11-23 14:00").hour, 14)
        self.assertLess(abs((overseer.now() - overseer.parse_when("12h")) - timedelta(hours=12)), timedelta(seconds=5))
        self.assertEqual(overseer.parse_when("last-week", end=True), monday)

    # -- the service and its command ----------------------------------------------

    # -- messages ---------------------------------------------------------------

    def own_session(self, said, name="20261201_090000_assist_claude"):
        """The overseer's own run, whose last user turn is `said`."""
        repo = overseer.workspace(self.shared)
        own = self.make_run(repo, name, "claude")
        self.claude_conversation(own, [(self.now - timedelta(minutes=10), "user", "今週の進捗は？"),
                                       (self.now - timedelta(minutes=9), "assistant", "まとめました。"),
                                       (self.now - timedelta(minutes=1), "user", said)])
        return own

    def send(self, own, **args):
        return overseer.answer(self.shared, overseer.workspace(self.shared) / ".agent-runs",
                               {"command": "send", "args": args}, own)

    def test_send_needs_the_users_words_and_reaches_running_sessions_only(self):
        import inbox

        claude, codex, agy = self.three_projects()
        own = self.own_session("alpha のセッションに、学習を止めて結果を report.md にまとめるよう伝えて")
        text = "学習を止めて、今ある結果を report.md にまとめてください。"
        refused = self.send(own, runs=[claude.name], text=text, quote="ベースラインを消すよう伝えて")
        self.assertIn("not in the user's last message", refused["error"])
        self.assertIn("at least 8", self.send(own, runs=[claude.name], text=text, quote="伝えて")["error"])
        self.assertEqual(inbox.pending(claude / "live"), [])
        self.assertIn("has ended", self.send(own, runs=[codex.name], text=text, quote="学習を止めて結果を")["error"])
        # Whitespace differences do not matter; the words do.
        reply = self.send(own, runs=["alpha/" + claude.name], text=text, quote="学習を止めて  結果を report.md に")
        self.assertIn("sent: alpha/" + claude.name, reply["text"])
        message = inbox.read(inbox.pending(claude / "live")[0])
        self.assertEqual((message["kind"], message["text"], message["from"]), ("overseer", text, own.name))
        self.assertEqual(message["request"], "学習を止めて 結果を report.md に")
        # --all reaches the running sessions of every project (not the ended batch run, not itself).
        reply = self.send(own, all=True, text="進み具合を 1 行で", quote="学習を止めて結果を")
        self.assertIn("sent: gamma/" + agy.name, reply["text"])
        self.assertNotIn("beta", reply["text"])
        self.assertEqual(len(inbox.pending(claude / "live")), 2)
        # Without its own session the service sends nothing.
        self.assertIn("agentrun send", overseer.answer(self.shared, None, {"command": "send", "args": {
            "runs": [claude.name], "text": text, "quote": "学習を止めて結果を"}})["error"])
        # A short request is quoted whole.
        short = self.own_session("止めて", "20261201_100000_assist_claude")
        self.assertIn("sent:", self.send(short, runs=[claude.name], text="止めて", quote="止めて")["text"])

    def test_sent_shows_delivery_and_the_reply(self):
        import inbox

        claude, _, agy = self.three_projects()
        own = self.own_session("全部のセッションに進み具合を聞いて")
        self.send(own, runs=[claude.name, agy.name], text="進み具合を 1 行で答えてください。", quote="進み具合を聞いて")
        sent = lambda **args: overseer.answer(self.shared, None, {"command": "sent", "args": args}, own)["text"]
        text = sent()
        self.assertEqual(text.count("waiting"), 2)
        # The claude session gets it at its next stop and answers; agy has not stopped since.
        inbox.take(claude / "live", "hook-stop")
        inbox.take(agy / "live", "terminal")
        path = next(self.store(claude).glob(".claude/projects/*/*.jsonl"))
        later = datetime.now(zone()) + timedelta(seconds=1)
        with path.open("a") as stream:
            for text_, uuid in (("トークナイザの修正が終わり、テスト待ちです。", "r1"), (".", "r2")):
                stream.write(json.dumps({"sessionId": ID, "type": "assistant", "uuid": uuid, "timestamp": iso(later),
                                         "message": {"role": "assistant", "content": [{"type": "text", "text": text_}]}}) + "\n")
        time.sleep(0.05)
        inbox.mark_stopped(claude / "live")
        started = time.monotonic()
        text = sent(wait=1)
        self.assertGreaterEqual(time.monotonic() - started, 0.9)  # agy's reply is still open
        self.assertIn("delivered", text)
        self.assertIn("(via stop hook); replied", text)
        self.assertIn("トークナイザの修正が終わり、テスト待ちです。", text)
        self.assertIn("(typed into the idle session); the agent has not finished its reply yet", text)
        # A session that ended before delivery says so.
        inbox.put(agy / "live", "user", "x")
        self.send(own, runs=[agy.name], text="もう一度", quote="進み具合を聞いて")
        shutil.rmtree(agy / "home")
        self.assertIn("not delivered: the session ended", sent(last=1))

    def test_sent_reports_recent_relay_gate_and_hook_context_delivery(self):
        import inbox

        claude, _, _ = self.three_projects()
        own = self.own_session("全部のセッションに進み具合を聞いて")
        self.send(own, runs=[claude.name], text="進み具合を教えて", quote="進み具合を聞いて")
        sent = lambda: overseer.answer(self.shared, None, {"command": "sent", "args": {}}, own)["text"]
        self.assertIn("waiting (no recent terminal relay status)", sent())
        mark = claude / "live" / inbox.RELAY_STATUS
        inbox.write_json(mark, {"at": time.time(), "reason": "input_pending"})
        self.assertIn("waiting (the input box is nonempty or cannot be confirmed empty)", sent())
        inbox.write_json(mark, {"at": time.time() - 100, "reason": "keyboard_active"})
        self.assertIn("waiting (no recent terminal relay status)", sent())
        inbox.take(claude / "live", "hook-midturn")
        self.assertIn("(via tool hook (additional context))", sent())

    def test_wait_reply_returns_the_whole_reply_after_the_agent_stopped(self):
        import inbox

        claude, _, _ = self.three_projects()
        message = inbox.put(claude / "live", "group", "x" * 5000)  # a group turn may be long
        with self.assertRaises(TimeoutError):
            overseer.wait_reply(claude, message["id"], 0.2, poll=0.05)
        inbox.take(claude / "live", "terminal")
        path = next(self.store(claude).glob(".claude/projects/*/*.jsonl"))
        later = datetime.now(zone()) + timedelta(seconds=1)
        long_reply = "長い返答。" * 600
        with path.open("a") as stream:
            for text_, uuid in ((long_reply, "r1"), (".", "r2")):
                stream.write(json.dumps({"sessionId": ID, "type": "assistant", "uuid": uuid, "timestamp": iso(later),
                                         "message": {"role": "assistant", "content": [{"type": "text", "text": text_}]}}) + "\n")
        time.sleep(0.05)
        inbox.mark_stopped(claude / "live")
        calls = []
        self.assertEqual(overseer.wait_reply(claude, message["id"], 5, poll=0.05, on_wait=lambda: calls.append(1)),
                         long_reply)
        self.assertEqual(len(overseer.wait_reply(claude, message["id"], 5, limit=100)), 101)
        with self.assertRaises(ValueError):
            overseer.wait_reply(claude, "20990101T000000000000-abcdef", 1)
        other = inbox.put(claude / "live", "group", "y")
        shutil.rmtree(claude / "home")
        with self.assertRaisesRegex(ValueError, "ended before it replied"):
            overseer.wait_reply(claude, other["id"], 1, poll=0.05)

    def test_a_turn_that_ended_on_an_error_ends_the_wait_and_codex_limits_are_read(self):
        import inbox

        claude, codex, _ = self.three_projects()
        # Claude's StopFailure hook (session_log.py) marks the failure, then the stop.
        message = inbox.put(claude / "live", "group", "質問")
        inbox.take(claude / "live", "terminal")
        time.sleep(0.02)
        inbox.mark_failed(claude / "live", "rate_limit")
        inbox.mark_stopped(claude / "live")
        started = time.monotonic()
        with self.assertRaises(overseer.TurnFailed) as caught:
            overseer.wait_reply(claude, message["id"], 30, poll=0.05)
        self.assertEqual(caught.exception.error, "rate_limit")
        self.assertLess(time.monotonic() - started, 5)
        # A failure before the next message reached the session is not that message's.
        later = inbox.put(claude / "live", "group", "次の質問")
        inbox.take(claude / "live", "terminal")
        with self.assertRaises(TimeoutError):
            overseer.wait_reply(claude, later["id"], 0.2, poll=0.05)
        self.assertEqual(inbox.failed_at(codex / "live"), (0.0, ""))
        # What a forged mark holds is cut to a short word.
        inbox.mark_failed(codex / "live", "\x1b[2Jrate limit; rm -rf /" * 5)
        self.assertRegex(inbox.failed_at(codex / "live")[1], r"^[A-Za-z0-9_-]{1,40}$")
        # Codex's record carries its plan's limits in its token_count events.
        rollout = self.store(codex) / ".codex/sessions/2026/11/30/rollout.jsonl"
        self.assertIsNone(overseer.rate_limits(codex))
        with rollout.open("a") as stream:
            stream.write(json.dumps({"timestamp": "2026-12-03T01:00:00.000Z", "type": "event_msg", "payload": {
                "type": "token_count", "info": None, "rate_limits": {
                    "primary": {"used_percent": 12.5, "window_minutes": 300, "resets_in_seconds": 600},
                    "secondary": {"used_percent": 71.0, "window_minutes": 10080, "resets_at": 1765000000}}}}) + "\n")
            stream.write(json.dumps({"timestamp": "2026-12-03T01:00:01.000Z", "type": "response_item",
                                     "payload": {"type": "message", "role": "assistant", "content": []}}) + "\n")
        limits = overseer.rate_limits(codex)
        self.assertEqual(limits["secondary"]["used_percent"], 71.0)
        self.assertEqual(limits["secondary"]["resets_at"], 1765000000.0)
        self.assertEqual(limits["primary"]["resets_at"], limits["at"] + 600)
        self.assertIsNone(overseer.rate_limits(claude))  # only Codex reports them
        self.assertGreater(overseer.activity(claude), 0)
        self.assertEqual(overseer.activity(self.root / "nowhere"), 0.0)

    def test_a_failure_after_the_turn_stopped_keeps_its_reply(self):
        import inbox

        claude, _, _ = self.three_projects()
        message = inbox.put(claude / "live", "group", "質問")
        inbox.take(claude / "live", "terminal")
        path = next(self.store(claude).glob(".claude/projects/*/*.jsonl"))
        later = datetime.now(zone()) + timedelta(seconds=1)
        with path.open("a") as stream:
            stream.write(json.dumps({"sessionId": ID, "type": "assistant", "uuid": "r1", "timestamp": iso(later),
                                     "message": {"role": "assistant", "content": [{"type": "text", "text": "答えです"}]}}) + "\n")
        time.sleep(0.02)
        inbox.mark_stopped(claude / "live")  # the reply ended the turn
        time.sleep(0.02)
        inbox.mark_failed(claude / "live", "rate_limit")  # then the Stop hook's extra step hit the limit
        inbox.mark_stopped(claude / "live")
        self.assertEqual(overseer.wait_reply(claude, message["id"], 5, poll=0.05), "答えです")

    def test_marks_the_container_writes_cannot_hang_or_crash_a_reader(self):
        import inbox

        live = self.root / "live"
        live.mkdir()
        (live / inbox.FAILED).write_text('{"at": 1' + "0" * 400 + ', "error": "x"}')
        self.assertEqual(inbox.failed_at(live), (0.0, ""))
        (live / inbox.FAILED).write_text('{"at": NaN, "error": "x"}')
        self.assertEqual(inbox.failed_at(live), (0.0, ""))
        (live / inbox.FAILED).unlink()
        os.mkfifo(live / inbox.FAILED)  # open() on a FIFO with no writer would block
        os.symlink("/dev/zero", live / inbox.UNCONFIRMED)
        (live / inbox.STOPPED).write_text("1e999")
        started = time.monotonic()
        self.assertEqual(inbox.failed_at(live), (0.0, ""))
        self.assertEqual(inbox.unconfirmed(live), [])
        self.assertEqual(inbox.stopped_at(live), 0.0)
        self.assertLess(time.monotonic() - started, 5)
        (live / inbox.STOPPED).write_text("1765000000.5")
        self.assertEqual(inbox.stopped_at(live), 1765000000.5)

    def test_odd_codex_figures_are_left_out(self):
        record = {"timestamp": "2026-12-03T01:00:00Z", "payload": {"rate_limits": {
            "primary": {"used_percent": 5, "resets_at": 1e300, "window_minutes": True},
            "secondary": {"used_percent": float("nan")}}}}
        limits = overseer.limits_of(record)
        self.assertEqual(limits["primary"], {"used_percent": 5.0, "window_minutes": None, "resets_at": None})
        self.assertNotIn("secondary", limits)
        self.assertIsNone(overseer.limits_of({"timestamp": "x", "payload": {"rate_limits": {"primary": {"used_percent": "9"}}}}))

    def test_messages_lose_invisible_characters(self):
        import inbox

        text = "前\u200eに\u202e逆\u2066さ\u2069ま\ufeff\U000E0041\u2060\x1b[2J後"
        self.assertEqual(inbox.clean(text), "前に逆さま[2J後")
        # The zero-width space and joiners stay (emoji sequences need them).
        self.assertEqual(inbox.clean("\U0001F468\u200d\U0001F4BB と\u200bけい"), "\U0001F468\u200d\U0001F4BB と\u200bけい")
        self.assertEqual(inbox.clean(" 改行\nと\tタブ "), "改行\nと\tタブ")

    def test_a_starting_service_removes_the_folders_of_services_that_died(self):
        import socket

        base = Path(tempfile.mkdtemp(prefix="sweep", dir="/tmp"))
        self.addCleanup(shutil.rmtree, base, True)
        own, live_, dead, young, old, other = (base / f"agentrun-overseer.{name}" for name in
                                               ("own", "live", "dead", "young", "old", "x"))
        for folder in (own, live_, dead, young, old):
            folder.mkdir()
        (base / "unrelated").mkdir()
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(live_ / overseer.SOCKET_NAME))
        server.listen(1)
        self.addCleanup(server.close)
        gone = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        gone.bind(str(dead / overseer.SOCKET_NAME))
        gone.close()  # the socket file stays; nobody listens
        long_ago = time.time() - overseer.STALE_AFTER - 10
        os.utime(old, (long_ago, long_ago))
        removed = overseer.sweep_stale(own)
        self.assertEqual(sorted(removed), sorted([dead, old]))
        for folder in (own, live_, young, base / "unrelated"):
            self.assertTrue(folder.exists(), folder)

    def test_a_group_chat_member_does_not_send(self):
        import inbox

        claude, _, _ = self.three_projects()
        own = self.own_session("alpha のセッションに、学習を止めるよう伝えて")
        with patch.dict(os.environ, {"AGENTRUN_GROUP": "/shared/overseer/groups/1"}):
            self.assertEqual(overseer.write_marker(own), 0)
        self.assertEqual(overseer.marker(own)["group"], "/shared/overseer/groups/1")
        reply = self.send(own, runs=[claude.name], text="止めて", quote="学習を止めるよう伝えて")
        self.assertIn("group chat", reply["error"])
        self.assertEqual(inbox.pending(claude / "live"), [])
        # Group turns typed in by the relay are messages, not the user's words.
        path = next(self.store(claude).glob(".claude/projects/*/*.jsonl"))
        with path.open("a") as stream:
            stream.write(json.dumps({"sessionId": ID, "type": "user", "uuid": "g1", "timestamp": iso(self.now),
                                     "message": {"role": "user", "content": [{"type": "text", "text":
                                         "［グループチャット 2026-12-01 10:00］\n参加者：…"}]}}) + "\n")
        self.assertIn("Message:\n［グループチャット", self.ask("read", run=claude.name)["text"])

    def test_relay_typed_messages_show_as_messages_not_as_the_users_words(self):
        claude, _, _ = self.three_projects()
        path = next(self.store(claude).glob(".claude/projects/*/*.jsonl"))
        with path.open("a") as stream:
            stream.write(json.dumps({"sessionId": ID, "type": "user", "uuid": "m1", "timestamp": iso(self.now),
                                     "message": {"role": "user", "content": [{"type": "text", "text":
                                         "［ユーザーからの伝言 2026-12-01 10:00］\n止めてください"}]}}) + "\n")
        text = self.ask("read", run=claude.name)["text"]
        self.assertIn("Message:\n［ユーザーからの伝言 2026-12-01 10:00］", text)
        from history_index import spoken
        self.assertFalse(spoken("［ユーザーからの伝言 2026-12-01 10:00］\n止めてください"))
        self.assertTrue(spoken("止めてください"))

    def test_the_command_reaches_the_service_over_its_socket_and_the_service_ends_with_its_launcher(self):
        self.three_projects()
        folder = Path(tempfile.mkdtemp(prefix="agentrun-overseer.", dir="/tmp"))
        socket_path = folder / "sessions.sock"
        # The launch script starts the service in the background; it ends when that script ends.
        launcher = subprocess.Popen(["bash", "-c", f'{shlex.quote(sys.executable)} {shlex.quote(str(SERVICE))} serve '
                                     f'{shlex.quote(str(socket_path))} --shared {shlex.quote(str(self.shared))} 2>/dev/null & '
                                     'echo $!; read -r _'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        service = int(launcher.stdout.readline())
        try:
            for _ in range(100):
                if socket_path.exists():
                    break
                time.sleep(0.1)
            env = dict(os.environ, AGENTRUN_OVERSEER_SOCKET=str(socket_path))
            result = subprocess.run([sys.executable, str(CLIENT), "log", "--since", "30d"], env=env,
                                    text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("ベースラインの学習を回した", result.stdout)
            result = subprocess.run([sys.executable, str(CLIENT), "read", "missing"], env=env,
                                    text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 1)
            self.assertIn("no run named", result.stderr)
        finally:
            launcher.stdin.close()
            launcher.wait(timeout=10)
            launcher.stdout.close()
        for _ in range(50):
            if not folder.exists():
                break
            time.sleep(0.2)
        self.assertFalse(folder.exists())
        with self.assertRaises(ProcessLookupError):
            for _ in range(50):
                os.kill(service, 0)
                time.sleep(0.2)
            raise AssertionError("the service is still running")
        result = subprocess.run([sys.executable, str(CLIENT), "list"], env=dict(os.environ, AGENTRUN_OVERSEER_SOCKET=str(socket_path)),
                                text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 3)
        self.assertIn("not reachable", result.stderr)
        # Stopped by a signal (the end of the Slurm step), it still removes its socket folder.
        folder = Path(tempfile.mkdtemp(prefix="agentrun-overseer.", dir="/tmp"))
        service = subprocess.Popen([sys.executable, str(SERVICE), "serve", str(folder / "sessions.sock"),
                                    "--shared", str(self.shared)], stderr=subprocess.DEVNULL)
        for _ in range(100):
            if (folder / "sessions.sock").exists():
                break
            time.sleep(0.1)
        service.terminate()
        self.assertEqual(service.wait(timeout=10), 143)
        self.assertFalse(folder.exists())

    # -- launching --------------------------------------------------------------

    def source(self, script, *args, cwd=None):
        return subprocess.run(["bash", "-c", 'source "$1"; shift; ' + script, "bash", str(LAUNCHER), *map(str, args)],
                              cwd=cwd or self.root, env=os.environ.copy(), text=True, capture_output=True, timeout=20)

    def test_overseer_runs_start_the_service_and_mount_only_its_socket_and_command(self):
        self.set_shared()
        workspace = Path(self.source("overseer_tool prepare").stdout.strip())
        for agent in ("claude", "codex", "antigravity"):
            with self.subTest(agent=agent):
                run = workspace / ".agent-runs" / f"over_{agent}"
                result = self.source('parse_run_args --no-secrets; OVERSEER=1; write_plan assist "$1" "$PWD" "" 0 00:10:00 "" "$2" "" interactive',
                                     agent, run, cwd=workspace)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                script = (run / "apptainer_exec.sh").read_text()
                serve = next(shlex.split(line) for line in script.splitlines() if "overseer.py serve" in line)
                self.assertEqual(serve[2:7], ["serve", "$OVERSEER_DIR/sessions.sock", "--shared", str(self.shared), "--skip"])
                words = shlex.split(script.splitlines()[-1].replace('"$OVERSEER_DIR"', "OVERSEER_DIR"))
                self.assertIn("OVERSEER_DIR:/opt/agentrun-overseer:ro", words)
                self.assertIn(f"{ROOT}/runtime/agentrun/overseer-client:/usr/local/bin/agentrun-sessions:ro", words)
                # Only its own workspace from the shared folder: not the project list, not other projects.
                sources = [word.split(":")[0] for word in words if word.startswith("/")]
                self.assertEqual([p for p in sources if p.startswith(str(self.shared)) and not p.startswith(str(workspace))], [])
                rules = (run / "container_config/rules.md").read_text()
                self.assertIn("# OVERSEER\n\n## Overseer session", rules)
                self.assertIn("overseer: true", (run / "capsule.yaml").read_text())
                self.assertEqual(json.loads((run / "overseer.json").read_text())["shared"], str(self.shared))
                if agent == "claude":
                    # Claude's own cross-session messaging is closed to overseers (v1.0.3).
                    for path in (run / "container_config/settings.json", run / "home/.claude/settings.json"):
                        settings = json.loads(path.read_text())
                        self.assertIn("SendMessage", settings["permissions"]["deny"])
                        self.assertIn("ListAgents", settings["permissions"]["deny"])
                        self.assertIn("Bash(sudo *)", settings["permissions"]["deny"])  # the usual rules stay
                        self.assertIs(settings["isolatePeerMachines"], True)
        self.assertEqual(list((self.shared / "projects").glob("*.json")), [])
        # Ordinary runs: no service, no rules copy, and their project joins the list.
        repo = self.project("plain")
        run = repo / ".agent-runs/plain_run"
        result = self.source('parse_run_args --no-secrets; write_plan assist claude "$PWD" "" 0 00:10:00 task "$1" "" batch', run, cwd=repo)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("overseer.py", (run / "apptainer_exec.sh").read_text())
        self.assertNotIn("agentrun-overseer", (run / "apptainer_exec.sh").read_text())
        self.assertFalse((run / "container_config/rules.md").exists())
        self.assertIn("overseer: false", (run / "capsule.yaml").read_text())
        self.assertEqual(len(list((self.shared / "projects").glob("*.json"))), 1)
        # Ordinary Claude sessions keep it (subagents and agent teams use SendMessage too).
        settings = json.loads((run / "container_config/settings.json").read_text())
        self.assertNotIn("SendMessage", settings["permissions"]["deny"])
        self.assertNotIn("isolatePeerMachines", settings)

    def test_the_launch_script_stops_the_service_and_removes_its_socket_folder_when_it_ends(self):
        self.set_shared()
        workspace = Path(self.source("overseer_tool prepare").stdout.strip())
        run = workspace / ".agent-runs/over_claude"
        result = self.source('parse_run_args --no-secrets; OVERSEER=1; write_plan assist claude "$PWD" "" 0 00:10:00 "" "$1" "" interactive',
                             run, cwd=workspace)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = (run / "apptainer_exec.sh").read_text().splitlines()
        start = next(i for i, line in enumerate(lines) if line.startswith("OVERSEER_DIR="))
        end = next(i for i, line in enumerate(lines) if line.startswith("[ -S"))
        # The session itself is replaced by a check that the service answers, and a failure exit.
        script = "\n".join(["set -euo pipefail", *lines[start:end + 1],
                            'echo "$OVERSEER_DIR"', f'AGENTRUN_OVERSEER_SOCKET="$OVERSEER_DIR/sessions.sock" {shlex.quote(sys.executable)} '
                            f'{shlex.quote(str(CLIENT))} list --all', "exit 3"])
        result = subprocess.run(["bash", "-c", script], text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("No sessions", result.stdout)
        folder = Path(result.stdout.splitlines()[0])
        self.assertTrue(folder.name.startswith("agentrun-overseer."))
        self.assertFalse(folder.exists())

    def test_overseer_command_needs_the_shared_folder_and_refuses_batch_options(self):
        result = subprocess.run([str(LAUNCHER), "overseer"], cwd=self.root, env=os.environ.copy(), text=True,
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 2)
        self.assertIn("agentrun shared set DIR", result.stderr)
        result = subprocess.run([str(LAUNCHER), "overseer", "--submit"], cwd=self.root, env=os.environ.copy(), text=True,
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 2)
        self.assertIn("対話でだけ", result.stderr)
        result = subprocess.run([str(LAUNCHER), "shared", "set", str(self.shared)], cwd=self.root, env=os.environ.copy(),
                                text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("共有フォルダを設定しました", result.stdout)
        result = subprocess.run([str(LAUNCHER), "shared"], cwd=self.root, env=os.environ.copy(), text=True,
                                capture_output=True, timeout=20)
        self.assertIn(f"共有フォルダ: {self.shared}", result.stdout)


if __name__ == "__main__":
    unittest.main()
