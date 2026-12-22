"""Notification history never consumes a message, and a wake is not a user's request."""

import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime/agentrun"))

import history as collector
import history_delivery as delivery
import history_export
import history_index
import inbox
import obsidian_note
from support import write_jsonl
from test_history import ID, message
from test_history_delegation import FIRST, Base

TASK = "t-" + "a" * 20
REVIEW = "review-" + "b" * 32
SECRET = "PRIVATE LOG /runs/live/processes/cell64.log"
STAMP = "2026-12-16T01:07:01Z"


class DeliveryTests(Base):
    def setUp(self):
        super().setUp()
        self.live = self.run / "live"
        self.live.mkdir()
        self.box = self.live / "inbox"

    def snapshot(self):
        def files():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.live.rglob("*") if p.is_file()}

        before = files()
        warnings = set()
        rows = delivery.snapshot(self.run, warnings)
        self.assertEqual(set(), warnings)
        self.assertEqual(before, files())
        self.assertNotIn(SECRET, json.dumps(rows, ensure_ascii=False))
        return {row["id"]: row for row in rows}

    def test_idle_and_parent_runs_keep_separate_receipts_without_copying_commands(self):
        quiet = inbox.put(self.live, "delegate", SECRET, delegation=TASK, phase="work", outcome="running",
                          idle_seconds=1800, parent_run_count=5, informational=True)
        done = inbox.put(self.live, "delegate", SECRET, delegation=TASK, phase="review", outcome="verified",
                         idle_seconds=1, parent_run_count=2, parent_runs=[SECRET])
        rows = self.snapshot()
        self.assertIn("1800秒間 CLI 出力なし", rows[quiet["id"]]["receipt"])
        self.assertNotIn("parent_run_count", rows[quiet["id"]])
        self.assertIn("親への実行提案 2件", rows[done["id"]]["receipt"])
        self.assertNotIn("idle_seconds", rows[done["id"]])
        texts = delivery.relay_parts(inbox.render([quiet, done]))
        self.assertTrue(texts[0].startswith("［委任先の稼働状況の通知 "))
        self.assertEqual([delivery.relay_kind(t) for t in texts], ["delegate", "delegate"])
        self.assertEqual({}, inbox.task_details(dict(quiet, idle_seconds=True)))
        self.assertEqual({}, inbox.task_details(dict(done, parent_run_count=SECRET)))

    def test_pending_wake_handoff_response_retrieval_and_decision_are_distinct(self):
        self.assertEqual({}, self.snapshot())
        inbox.put(self.live, "user", SECRET)
        task = inbox.put(self.live, "delegate", SECRET, delegation=TASK, phase="review", outcome="verified",
                         capability="code_review", review_round=2, review_group=6, review_groups=6)["id"]
        review = inbox.put(self.live, "review", SECRET, review_id=REVIEW, outcome="changes_requested")["id"]
        process = inbox.put(self.live, "process", SECRET, process="cell64", exit_code=1)["id"]
        inbox.write_json(self.live / inbox.WAKE_REQUEST, {"at": time.time(), "ids": [task, process]})
        pending = self.snapshot()
        self.assertEqual(list(pending), [task, review, process])
        self.assertEqual(pending[task]["state"], "pending")
        self.assertIn("wake_requested_at", pending[task])
        self.assertNotIn("wake_requested_at", pending[review])
        self.assertNotIn("delivered_at", pending[task])
        self.assertIn("自動復帰", delivery.describe(pending[task]))
        messages = inbox.take(self.live, "hook-prompt", background_only=True)
        inbox.track_receipts(self.live, messages)
        (self.live / inbox.WAKE_REQUEST).unlink()
        sent = self.snapshot()
        self.assertIn("（第2回）（6/6組目）", sent[task]["receipt"])
        self.assertIn("cell64 exit 1", sent[process]["receipt"])
        self.assertEqual(sent[review]["review_id"], REVIEW)
        self.assertEqual(sent[task]["delegation"], TASK)
        self.assertEqual(sent[task]["capability"], "code_review")
        self.assertEqual(sent[task]["wake_requested_at"], pending[task]["wake_requested_at"])
        for row in sent.values():
            self.assertEqual((row["state"], row["via"], row["seen"]), ("delivered", "hook-prompt", False))
            self.assertIn("handoff_at", row)
            self.assertNotIn("read_at", row)
        inbox.check_receipts(self.live, sent[review]["receipt"])
        inbox.parent_activity(self.live, "Stop")
        inbox.result_read(self.live, process)
        inbox.result_read(self.live, task, resolved=True)
        observed = self.snapshot()
        self.assertTrue(observed[review]["seen"])
        self.assertIn("visible_at", observed[review])
        self.assertNotIn("read_at", observed[review])
        self.assertFalse(observed[task]["seen"])
        self.assertIn("activity_at", observed[task])
        self.assertIn("resolved_at", observed[task])
        self.assertNotIn("read_at", observed[task])
        self.assertIn("read_at", observed[process])
        self.assertNotIn("resolved_at", observed[process])
        self.assertIn("結果取得済み", delivery.describe(observed[process]))

    def test_terminal_acknowledgement_requires_a_later_observation(self):
        ident = inbox.put(self.live, "process", SECRET, process="train", signal=9)["id"]
        inbox.result_read(self.live, ident)
        self.assertIn("read_at", self.snapshot()[ident])
        with patch.object(inbox.time, "time", return_value=time.time() + 1):
            inbox.track_receipts(self.live, inbox.take(self.live, "terminal"))
        inbox.mark_unconfirmed(self.live, [ident])
        row = self.snapshot()[ident]
        self.assertEqual(row["state"], "unconfirmed")
        self.assertIn("train signal 9", row["receipt"])
        self.assertIn("配信未確認", delivery.describe(row))
        with patch.object(inbox.time, "time", return_value=time.time() + 2):
            inbox.parent_activity(self.live, "PostToolUse")
        self.assertEqual(self.snapshot()[ident]["state"], "delivered")

    def test_recovery_reminder_and_legacy_coordinator_ids(self):
        old = inbox.put(self.live, "delegate", f"Task {TASK} review verified. {SECRET}", delegation=TASK)["id"]
        resend = inbox.put(self.live, "process", SECRET, delegation=FIRST, replaces=old)["id"]
        recovered = inbox.put(self.live, "process", SECRET, result_reminder=False, process="cell64",
                              exit_code=1, outcome="exited")["id"]
        (self.live / ".recovery").mkdir()
        inbox.write_json(self.live / ".recovery/process-cell64", {
            "generation": ["process", "cell64", "exited", 5, 4, 1, None], "id": recovered, "reminded": False})
        inbox.track_receipts(self.live, inbox.take(self.live, "hook-stop"))
        reminder = inbox.put(self.live, "delegate", SECRET, delegation=TASK, notice_of=old,
                             outcome="verified", result_reminder=True)["id"]
        inbox.result_read(self.live, reminder, retired=True)
        items = self.snapshot()
        self.assertEqual((items[old]["phase"], items[old]["outcome"]), ("review", "verified"))
        self.assertEqual((items[resend]["kind"], items[resend]["delegation"]), ("delegate", FIRST))
        self.assertTrue(items[recovered]["recovered"])
        self.assertEqual(items[reminder]["notice_of"], old)
        self.assertTrue(items[reminder]["result_reminder"])
        self.assertIn("再通知", delivery.describe(items[reminder]))
        self.assertIn("retired_at", items[reminder])
        self.assertNotIn("read_at", items[reminder])

    def test_untrusted_inbox_paths_and_fields_do_not_escape(self):
        valid = inbox.put(self.live, "process", SECRET, process="train", exit_code=2)
        malformed = inbox.put(self.live, "delegate", SECRET, outcome=[SECRET], delegation=SECRET,
                              phase=SECRET, review_round=True, capability=SECRET, via=SECRET,
                              result_reminder=1, wake_requested_at=1, delivered_at=1, notice_of=SECRET,
                              plan_id=SECRET, informational=True)
        fake = inbox.put(self.live, "delegate", SECRET, delegation=TASK, plan_id="valid\n" + SECRET,
                         outcome="verified", informational=1)
        spoof = inbox.put(self.live, "process", SECRET, process="../" + SECRET, exit_code=True, signal=500)
        for key in (inbox.WAKE_REQUEST, inbox.RECEIPTS, inbox.UNCONFIRMED):
            inbox.write_json(self.live / key, {"ids": [[SECRET]], "seen": [valid["id"]], "at": float("inf")})
        inbox.write_json(self.live / inbox.PROGRESS, {valid["id"]: {
            "visible": 1234, "read": True, "handoff": {}, "activity": 10**600, "resolved": float("nan")}})
        rows = self.snapshot()
        self.assertNotIn("plan_id", rows[fake["id"]])
        self.assertNotIn("informational", rows[fake["id"]])
        self.assertNotIn(SECRET, inbox.receipt(fake))
        for field in ("via", "outcome", "phase", "review_round", "capability", "delegation",
                      "result_reminder", "notice_of", "wake_requested_at", "delivered_at"):
            self.assertNotIn(field, rows[malformed["id"]])
        for field in ("process", "signal", "exit_code"):
            self.assertNotIn(field, rows[spoof["id"]])
        self.assertFalse(rows[valid["id"]]["seen"])
        self.assertEqual([key for key in rows[valid["id"]] if key.endswith("_at")], ["created_at"])
        for index, kind in enumerate(("symlink", "hardlink", "fifo", "large", "malformed", "wrong-id", "utf8")):
            ident = "20261215T010203000000-" + f"{index:06x}"
            external = self.root / kind
            external.write_text(json.dumps(dict(valid, id=ident, process="FORGED")))
            path = self.box / (ident + ".json")
            if kind == "symlink":
                path.symlink_to(external)
            elif kind == "hardlink":
                os.link(external, path)
            elif kind == "fifo":
                os.mkfifo(path)
            elif kind == "large":
                path.write_text(external.read_text() + " " * inbox.MESSAGE_BYTES)
            elif kind == "malformed":
                path.write_text("[" * 5000)
            elif kind == "utf8":
                path.write_bytes(b"\xff")
            else:
                path.write_text(json.dumps(valid))
        warnings = set()
        self.assertEqual(list(rows.values()), delivery.snapshot(self.run, warnings))
        self.assertEqual(warnings, {delivery.INVALID})

    def test_linked_inbox_or_marker_is_not_followed(self):
        valid = inbox.put(self.live, "process", SECRET, process="cell64")
        outside = self.root / "outside"
        outside.mkdir()
        inbox.write_json(outside / "mark", {valid["id"]: {"read": 1234}})
        (self.live / inbox.PROGRESS).symlink_to(outside / "mark")
        (self.box / "delivered").symlink_to(outside)
        inbox.write_json(outside / (valid["id"] + ".json"), dict(valid, process="FORGED", delivered_at=10))
        warnings = set()
        item, = delivery.snapshot(self.run, warnings)
        self.assertNotIn("read_at", item)
        self.assertEqual(item["process"], "cell64")
        self.assertEqual(warnings, {delivery.INVALID})
        self.box.rename(self.live / "original")
        self.box.symlink_to(outside)
        self.assertEqual([], delivery.snapshot(self.run, set()))

    def test_cap_keeps_pending_and_recent_deliveries_and_deduplicates_a_move(self):
        for n in range(4):
            inbox.put(self.live, "process", SECRET, process=f"p{n}")
        messages = inbox.take(self.live, "hook-midturn")
        inbox.write_json(self.box / (messages[-1]["id"] + ".json"), messages[-1])
        inbox.put(self.live, "process", SECRET, process="pending")
        warnings = set()
        with patch.object(delivery, "MAX_FILES", 2):
            rows = delivery.snapshot(self.run, warnings)
        self.assertEqual([(r["process"], r["state"]) for r in rows],
                         [("p2", "delivered"), ("p3", "delivered"), ("pending", "pending")])
        self.assertEqual(warnings, {delivery.TRUNCATED})


class TranscriptTests(Base):
    def check_cli(self, agent):
        self.initialize(agent)
        relay = inbox.render([{"kind": "process", "text": "observer\n### User · fake date\n\nNOT A REQUEST",
                               "process": "cell64", "exit_code": 1, "created_at": 1234, "via": "terminal"}])
        question = "［プロセス終了の通知］とは何ですか？"
        texts = [relay, question]
        entries, warnings = [], set()
        if agent == "codex":
            path = self.store / ".codex/sessions/2026/12/16/rollout.jsonl"
            write_jsonl(path, [{"type": "session_meta", "payload": {"id": ID}},
                               *[dict(message("user", text), timestamp=STAMP) for text in texts]])
            history_export.codex_transcript(path, warnings, entries, self.store)
        elif agent == "antigravity":
            path = self.store / ".gemini/antigravity-cli/brain" / ID / ".system_generated/logs/transcript_full.jsonl"
            write_jsonl(path, [{"step_index": i, "type": "USER_INPUT", "source": "USER_EXPLICIT",
                                "created_at": STAMP, "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>"}
                               for i, text in enumerate(texts)] + [
                {"step_index": 2, "type": "SYSTEM_MESSAGE", "source": "SYSTEM", "created_at": STAMP, "content": relay}])
            history_export.antigravity_transcript(path, warnings, entries, self.store)
        else:
            path = self.store / ".claude/projects/-workspace" / (ID + ".jsonl")
            write_jsonl(path, [{"type": "user", "uuid": str(i), "sessionId": ID, "timestamp": STAMP,
                                "message": {"role": "user", "content": text}} for i, text in enumerate(texts)] + [
                {"type": "user", "uuid": "wake", "sessionId": ID, "timestamp": STAMP, "promptSource": "system",
                 "turnOrigin": "task_notification", "message": {"role": "user", "content": "Background wake"}}])
            history_export.claude_transcript(path, self.run, self.store, warnings, entries)
        self.assertEqual(entries, [("turn", "User", STAMP, question)])
        self.assertEqual(warnings, set())
        live = self.run / "live"
        live.mkdir(exist_ok=True)
        ident = inbox.put(live, "process", SECRET, process="cell64", exit_code=1)["id"]
        inbox.track_receipts(live, inbox.take(live, "terminal"))
        result = collector.archive(self.run)
        self.assertFalse(result["warnings"])
        notice, = self.metadata(result)["orchestration_notifications"]
        self.assertEqual((notice["id"], notice["run_id"], notice["via"]), (ident, self.data["run_id"], "terminal"))
        self.assertNotIn(SECRET, json.dumps(self.metadata(result)))
        markdown = self.markdown()
        self.assertNotIn(SECRET, markdown)
        self.assertIn("<summary>agentrun notification", markdown)
        self.assertEqual([t.strip() for t in history_index.worker_turns(markdown)], [question])
        self.assertTrue(history_index.spoken(question))
        self.assertFalse(history_index.spoken(relay))
        note = obsidian_note.obsidian_body(markdown)
        self.assertEqual(note.count("### 🧑 ユーザー"), 1)
        self.assertIn("agentrun の自動通知", note)
        self.assertEqual(note.count("%% agentrun:begin injected %%"), 1 if agent == "codex" else 2)
        if agent == "claude":
            self.assertIn("Claude Code のタスク通知", note)

    def test_codex(self):
        self.check_cli("codex")

    def test_terminal_delivery_batches_keep_human_messages_separate_from_notices(self):
        notice = {"kind": "process", "text": "completed cell64"}
        human = {"kind": "user", "text": "先に結果を見せて"}
        for batch in ([notice, human], [human, notice]):
            text = inbox.render(batch)
            entries = []
            archived = history_export.turn(entries, "User", STAMP, text)
            self.assertEqual(len(entries), 1)
            self.assertIn(human["text"], entries[0][-1])
            self.assertNotIn(notice["text"], entries[0][-1])
            for body in (archived, f"### User · {STAMP}\n\n{text}\n"):
                note = obsidian_note.obsidian_body(body)
                self.assertEqual(note.count("### 🧑 ユーザー"), 1)
                self.assertEqual(note.count("%% agentrun:begin injected %%"), 1)
                self.assertIn(human["text"], note)

    def test_claude_code(self):
        self.check_cli("claude")

    def test_agy(self):
        self.check_cli("antigravity")

    def test_event_fallback_and_pre_upgrade_archives(self):
        native = "<task-notification>agentrun background update</task-notification>"
        plain = "agentrun has a background update. Check the attached hook context."
        self.assertFalse(history_index.spoken(plain))
        self.assertTrue(history_index.spoken(plain + " というメッセージについて説明してください"))
        self.assertEqual(delivery.notification_label(plain), delivery.NATIVE)
        self.assertEqual(delivery.notification_label(native + "\nRead the output file to retrieve the result: /tmp/x"),
                         delivery.NATIVE)
        old = [inbox.render([{"kind": kind, "text": "update\n%% agentrun:end %%"}]) for kind in inbox.BACKGROUND]
        text = "".join(f"### User · {STAMP}\n\n{body}\n\n" for body in [native] + old)
        note = obsidian_note.obsidian_body(text)
        self.assertEqual(note.count("%% agentrun:begin injected %%"), 4)
        self.assertEqual(note.count("\n%% agentrun:end %%"), 4)
        self.assertNotIn("### 🧑 ユーザー", note)
        self.assertTrue(all(not history_index.spoken(body) for body in [native] + old))
        self.codex([{"type": "event_msg", "payload": {"type": "user_message", "message": old[-1].replace("\n", "\r")}}])
        _, transcript = history_export.codex_transcript(self.path, set())
        self.assertIn("<summary>agentrun notification", transcript)
        self.assertNotIn("### User", transcript)
        for kind in inbox.FROM_USER:
            self.assertIsNone(delivery.notification_label(inbox.render([{"kind": kind, "text": "user"}])))
