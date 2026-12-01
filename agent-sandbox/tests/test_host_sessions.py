"""Conversations had with the CLIs directly on the host: listed, imported into a run, kept in step."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("AGENTRUN_BACKEND", "slurm")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime/agentrun"))
import host_sessions  # noqa: E402
import sessions  # noqa: E402

LAUNCHER = ROOT / "runtime/agentrun/agentrun"
CLAUDE_ID = "11111111-2222-3333-4444-555555555555"
CODEX_ID = "019a0000-aaaa-bbbb-cccc-000000000001"
AGY_ID = "22222222-3333-4444-5555-666666666666"


def lines(*records):
    return "".join(json.dumps(record) + "\n" for record in records)


class HostSessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="host sessions ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.repo = (self.root / "my repo").resolve()
        self.repo.mkdir(parents=True)
        env = patch.dict(os.environ, {"HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.runs = self.repo / ".agent-runs"
        # Claude Code: ~/.claude/projects/<the repository's path, dashed>/<id>.jsonl
        self.claude = self.home / ".claude/projects" / host_sessions.claude_folder(self.repo) / f"{CLAUDE_ID}.jsonl"
        self.claude.parent.mkdir(parents=True)
        self.claude.write_text(lines(
            {"sessionId": CLAUDE_ID, "cwd": str(self.repo), "type": "user",
             "message": {"role": "user", "content": "テストを直して"}},
            {"sessionId": CLAUDE_ID, "cwd": str(self.repo), "type": "assistant",
             "message": {"role": "assistant", "content": [{"type": "text", "text": f"{self.repo}/a.py を直しました"}]}}))
        # Codex: its index (state_5.sqlite) and the rollout
        self.codex = self.home / ".codex/sessions/2026/12/01" / f"rollout-2026-12-01T10-00-00-{CODEX_ID}.jsonl"
        self.codex.parent.mkdir(parents=True)
        self.codex.write_text(lines(
            {"type": "session_meta", "payload": {"id": CODEX_ID, "cwd": str(self.repo)}},
            {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                  "content": [{"type": "input_text", "text": "ビルドして"}]}}))
        database = sqlite3.connect(self.home / ".codex/state_5.sqlite")
        database.execute("create table threads (id text primary key, rollout_path text, created_at integer, "
                         "updated_at integer, cwd text, title text, archived integer default 0)")
        database.execute("insert into threads values (?, ?, 1, 2, ?, 'ビルドして', 0)", (CODEX_ID, str(self.codex), str(self.repo)))
        database.execute("insert into threads values ('other', '/nope', 1, 2, '/elsewhere', 'x', 0)")
        database.commit()
        database.close()
        # Antigravity: the summaries index, the steps database and the brain folder
        agy = self.home / ".gemini/antigravity-cli"
        (agy / "conversations").mkdir(parents=True)
        (agy / "conversations" / f"{AGY_ID}.db").write_bytes(b"SQLite format 3\x00steps")
        (agy / "brain" / AGY_ID / ".system_generated/logs").mkdir(parents=True)
        (agy / "brain" / AGY_ID / ".system_generated/logs/transcript.jsonl").write_text(lines(
            {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\n調べて\n</USER_REQUEST>"}))
        summaries = sqlite3.connect(agy / "conversation_summaries.db")
        summaries.execute("create table conversation_summaries (conversation_id text, title text, preview text, "
                          "workspace_uris text, nesting_depth integer)")
        summaries.execute("insert into conversation_summaries values (?, '調査', '', ?, 0)",
                          (AGY_ID, json.dumps(["file://" + str(self.repo).replace(" ", "%20")])))
        summaries.execute("insert into conversation_summaries values ('child', 'x', '', ?, 1)",
                          (json.dumps([f"file://{self.repo}"]),))
        summaries.commit()
        summaries.close()

    def store(self, run):
        return sessions.state_dir(run, sessions.manifest(run))

    def test_the_host_conversations_of_this_repository_are_listed(self):
        found = {(item["agent"], item["id"]) for item in host_sessions.conversations(self.repo)}
        self.assertEqual(found, {("claude", CLAUDE_ID), ("codex", CODEX_ID), ("antigravity", AGY_ID)})
        self.assertEqual(host_sessions.conversations(self.root / "elsewhere"), [])

    def test_a_claude_conversation_is_imported_with_the_workspace_path(self):
        run = host_sessions.import_conversation(self.repo, self.runs, "claude", CLAUDE_ID)
        data = sessions.manifest(run)
        self.assertEqual((data["native_id"], data["native_cli"], data["mode"]), (CLAUDE_ID, "claude", "assist"))
        copy = self.store(run) / ".claude/projects/-workspace" / f"{CLAUDE_ID}.jsonl"
        records = [json.loads(line) for line in copy.read_text().splitlines()]
        self.assertEqual({record["cwd"] for record in records}, {"/workspace"})
        self.assertIn(f"{self.repo}/a.py", copy.read_text())  # the words of the conversation stay as they were
        self.assertFalse((run / "home").exists())
        self.assertEqual(json.loads((run / "launch.json").read_text())["options"]["repo"], str(self.repo))
        # agentrun sees it as a resumable conversation of its own.
        session = sessions.discover(run, data)
        self.assertEqual(session["id"], CLAUDE_ID)
        self.assertIn("claude --resume " + CLAUDE_ID, sessions.command(run))
        # Importing again reuses the linked run.
        self.assertEqual(host_sessions.import_conversation(self.repo, self.runs, "claude", CLAUDE_ID), run)

    def test_work_in_agentrun_is_written_back_and_host_work_is_taken_in(self):
        run = host_sessions.import_conversation(self.repo, self.runs, "claude", CLAUDE_ID)
        copy = self.store(run) / ".claude/projects/-workspace" / f"{CLAUDE_ID}.jsonl"
        with copy.open("a") as stream:
            stream.write(json.dumps({"sessionId": CLAUDE_ID, "cwd": "/workspace", "type": "user",
                                     "message": {"role": "user", "content": "agentrun で続けた"}}) + "\n")
        self.assertEqual(host_sessions.sync_out(run), "written")
        host_records = [json.loads(line) for line in self.claude.read_text().splitlines()]
        self.assertEqual(host_records[-1]["message"]["content"], "agentrun で続けた")
        self.assertEqual({record["cwd"] for record in host_records}, {str(self.repo)})
        self.assertEqual(host_sessions.sync_out(run), "unchanged")
        # Then the person goes on with claude on the host; the next launch takes that in.
        with self.claude.open("a") as stream:
            stream.write(json.dumps({"sessionId": CLAUDE_ID, "cwd": str(self.repo), "type": "user",
                                     "message": {"role": "user", "content": "ホストで続けた"}}) + "\n")
        self.assertEqual(host_sessions.sync_in(run), "updated")
        self.assertEqual(json.loads(copy.read_text().splitlines()[-1])["message"]["content"], "ホストで続けた")
        self.assertEqual(json.loads(copy.read_text().splitlines()[-1])["cwd"], "/workspace")
        self.assertEqual(host_sessions.sync_in(run), "current")

    def test_both_sides_moving_on_never_overwrites_either(self):
        run = host_sessions.import_conversation(self.repo, self.runs, "claude", CLAUDE_ID)
        copy = self.store(run) / ".claude/projects/-workspace" / f"{CLAUDE_ID}.jsonl"
        with copy.open("a") as stream:
            stream.write('{"sessionId": "x", "cwd": "/workspace", "type": "user", "message": {"role": "user", "content": "A"}}\n')
        with self.claude.open("a") as stream:
            stream.write('{"sessionId": "x", "type": "user", "message": {"role": "user", "content": "B"}}\n')
        host_before, copy_before = self.claude.read_text(), copy.read_text()
        self.assertEqual(host_sessions.sync_out(run), "conflict")
        self.assertEqual((self.claude.read_text(), copy.read_text()), (host_before, copy_before))
        self.assertEqual(host_sessions.sync_in(run), "branched")
        self.assertEqual(host_sessions.sync_out(run), "branched")
        # Asking for the host conversation again takes it anew; the branch stays as it was.
        again = host_sessions.import_conversation(self.repo, self.runs, "claude", CLAUDE_ID)
        self.assertNotEqual(again, run)
        self.assertNotEqual(self.store(again), self.store(run))
        self.assertEqual(copy.read_text(), copy_before)
        self.assertEqual(host_sessions.sync_out(again), "unchanged")
        self.assertIn("B", (self.store(again) / ".claude/projects/-workspace" / f"{CLAUDE_ID}.jsonl").read_text())
        self.assertEqual(host_sessions.import_conversation(self.repo, self.runs, "claude", CLAUDE_ID), again)

    def test_codex_and_antigravity_conversations_are_imported_and_written_back(self):
        run = host_sessions.import_conversation(self.repo, self.runs, "codex", CODEX_ID)
        copy = self.store(run) / ".codex/sessions/2026/12/01" / self.codex.name
        meta = json.loads(copy.read_text().splitlines()[0])
        self.assertEqual(meta["payload"]["cwd"], "/workspace")
        self.assertEqual(sessions.discover(run, sessions.manifest(run))["id"], CODEX_ID)
        with copy.open("a") as stream:
            stream.write(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                                                         "content": [{"type": "output_text", "text": "done"}]}}) + "\n")
        self.assertEqual(host_sessions.sync_out(run), "written")
        self.assertEqual(json.loads(self.codex.read_text().splitlines()[0])["payload"]["cwd"], str(self.repo))
        self.assertIn('"done"', self.codex.read_text())

        run = host_sessions.import_conversation(self.repo, self.runs, "antigravity", AGY_ID)
        store = self.store(run) / ".gemini/antigravity-cli"
        self.assertEqual((store / "conversations" / f"{AGY_ID}.db").read_bytes(), b"SQLite format 3\x00steps")
        self.assertEqual(sessions.discover(run, sessions.manifest(run))["id"], AGY_ID)
        (store / "conversations" / f"{AGY_ID}.db").write_bytes(b"SQLite format 3\x00more steps")
        (store / "conversations" / f"{AGY_ID}.db-wal").write_bytes(b"wal")
        self.assertEqual(host_sessions.sync_out(run), "written")
        host = self.home / ".gemini/antigravity-cli/conversations"
        self.assertEqual((host / f"{AGY_ID}.db").read_bytes(), b"SQLite format 3\x00more steps")
        self.assertEqual((host / f"{AGY_ID}.db-wal").read_bytes(), b"wal")
        (store / "conversations" / f"{AGY_ID}.db-wal").unlink()  # agy checkpointed and removed its log
        self.assertEqual(host_sessions.sync_out(run), "written")
        self.assertFalse((host / f"{AGY_ID}.db-wal").exists())

    def test_the_launcher_lists_and_imports_host_conversations(self):
        env = dict(os.environ, HOME=str(self.home), AGENTRUN_BACKEND="slurm")
        listing = subprocess.run([str(LAUNCHER), "resume", "--list"], cwd=self.repo, env=env, capture_output=True, text=True)
        self.assertIn("ホストで直接使った会話", listing.stdout)
        for ident in (CLAUDE_ID, CODEX_ID, AGY_ID):
            self.assertIn(ident, listing.stdout)
        imported = subprocess.run([sys.executable, str(ROOT / "runtime/agentrun/host_sessions.py"), "import",
                                   str(self.repo), str(self.runs), CLAUDE_ID[:8]], env=env, capture_output=True, text=True)
        self.assertEqual(imported.returncode, 0, imported.stderr)
        run = Path(imported.stdout.strip())
        self.assertIn("_import-assist_claude", run.name)
        preview = subprocess.run([str(LAUNCHER), "resume", run.name, "--preview"], cwd=self.repo, env=env,
                                 capture_output=True, text=True)
        self.assertIn("テストを直して", preview.stdout)
        self.assertEqual(subprocess.run([sys.executable, str(ROOT / "runtime/agentrun/host_sessions.py"), "linked", str(run)],
                                        env=env).returncode, 0)
        missing = subprocess.run([sys.executable, str(ROOT / "runtime/agentrun/host_sessions.py"), "import",
                                  str(self.repo), str(self.runs), "nothing-like-this"], env=env, capture_output=True, text=True)
        self.assertEqual(missing.returncode, 2)


if __name__ == "__main__":
    unittest.main()
