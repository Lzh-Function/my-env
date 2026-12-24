"""Verification of external-only research through all interactive parent hooks."""
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_parent_context as harness

# isort: split

import background_watch
import inbox
import orchestrate
import parent_context
import parent_wait
import plan_store
import shared_lease
import task_notice

FILE, WEB, DATA, DEP, WRITER = ("t-" + c * 20 for c in "abcde")


class Notices(unittest.TestCase):
    def setUp(self):
        self.h = harness.Context()
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        self.root, self.live = self.h.root, self.h.live
        service = SimpleNamespace(store=self.root / "store", runs=self.root, live=self.live, run_id="one")
        service.store.mkdir()
        self.tasks = {}
        self.plans = plan_store.Plans(service, self.tasks, parent_wait.ACTIVE, lambda _: True, lambda _: None)
        self.notices = task_notice.Notices(service, orchestrate.recovery, "demo")

    def task(self, key, seq=1, plan="demo", status="verified"):
        route = {"capability": "literature" if key == WEB else "investigation"}
        task = self.tasks[key] = dict(task_id=key, plan_id=plan, run_id="one", notice_seq=seq, phase="work",
                                      status=status, round=0, route=route, current=route, updated_at=seq,
                                      created_at=seq, web_research=key == WEB, data_only=key == DATA,
                                      data_paths=["/private/example.tsv"], task="private research brief")
        return task

    def test_all_cli_defer_only_workspace_decisions_and_remember_each_group(self):
        for agent in ("claude", "codex", "antigravity"):
            with self.subTest(agent=agent):
                self.h.agent(agent)
                self.task(FILE, 2, agent)
                self.task(WEB, 3, agent)
                self.task(DATA, 4, agent)
                self.plans.publish()
                with shared_lease.gate(self.root, True):
                    overview = parent_context._overview(self.root)
                    self.assertIn("deferred", overview)
                    self.assertIn(DATA, overview)
                    self.assertNotIn(FILE, overview)
                    first = self.h.hook(agent)["reason"]
                    self.assertIn(WEB, first)
                    self.assertIn(DATA, first)
                    self.assertNotIn(FILE, first)
                    self.assertIn("No workspace lease needed", first)
                    self.assertFalse(self.h.hook(agent))
                    self.tasks[DATA]["status"] = "stale"
                    self.plans.publish()
                    self.assertFalse(self.h.hook(agent))
                second = self.h.hook(agent)["reason"]
                self.assertIn(FILE, second)
                self.assertIn("Inspect agent-delegate plan", second)
                self.assertNotIn(WEB, second)
                self.assertFalse(self.h.hook(agent))
                self.task(WEB, 7, agent)
                self.plans.publish()
                third = self.h.hook(agent)["reason"]
                self.assertIn(WEB, third)
                self.assertNotIn(FILE, third)
                self.assertFalse(self.h.hook(agent))
                self.assertNotIn("private", (self.root / plan_store.INDEX).read_text())

    def test_restore_advertises_public_lookup_only_if_enabled(self):
        rule = next(r for r in self.h.policy["rules"] if r["when"]["capability"] == "literature")
        for agent in ("claude", "codex", "antigravity"):
            self.h.agent(agent)
            event = "PreInvocation" if agent == "antigravity" else "SessionStart"
            for enabled, route in ((True, True), (False, True), (True, False)):
                self.h.policy["execution"]["web_research"] = enabled
                rule["enabled"] = route
                self.h.save()
                reply = str(self.h.hook(agent, event, lastUserInput="resume", source="compact"))
                self.assertIn("reference_paths", reply)
                self.assertEqual(enabled and route, "capability=literature" in reply)
                self.assertEqual(enabled and route, "Keep sensitive data" in reply)

    def test_listener_down_announces_research_before_the_fallback_wait(self):
        self.h.agent("codex")
        self.task(DATA)
        self.task(WRITER, 2, status="running")
        self.plans.publish()
        parent_wait.publish(self.live, WRITER, "running")
        with shared_lease.gate(self.root, True):
            first = self.h.hook("codex")["reason"]
            self.assertIn(DATA, first)
            self.assertNotIn("wait-any", first)
            self.assertIn("wait-any", self.h.hook("codex")["reason"])
            self.assertFalse(self.h.hook("codex"))

    def test_receipt_after_early_read_and_normal_advice_are_evidence_specific(self):
        for key, label, check in ((WEB, "委任文献調査", "cited"), (DATA, "委任データ調査", "mounted"),
                                  (FILE, "委任調査", "Verify files")):
            with self.subTest(key=key):
                task = self.task(key)
                self.notices.send(task)
                original = inbox.read(inbox.pending(self.live)[0])
                self.notices.retrieved(task)
                delivered, = inbox.take(self.live, "hook-stop")
                self.assertTrue(delivered["informational"])
                self.assertIn("Report already retrieved", delivered["text"])
                for msg in original, delivered:
                    self.assertIn(label, inbox.receipt(msg))
                    self.assertIn(check, msg["text"])
                    self.assertEqual(key == FILE, "workspace_busy" in msg["text"])
                    self.assertNotIn("private", str(msg))
                self.assertFalse(parent_wait.snapshot(self.live)[1])

    def test_retrieved_reminder_is_retired_even_when_another_hook_holds_the_lock(self):
        for key in WEB, DATA, FILE:
            with self.subTest(key=key):
                task = self.task(key)
                self.notices.send(task)
                first, = inbox.take(self.live, "hook-prompt")
                inbox.track_receipts(self.live, [first])
                self.notices.send(task, reminder=True)
                reminder, = inbox.pending(self.live)
                with inbox.receipt_lock(self.live) as held:
                    self.assertTrue(held)
                    self.notices.retrieved(task)
                    # Simulate a competing delivery before the slow hook has released its lock.
                    self.assertFalse(inbox.take(self.live, "hook-stop"))
                self.assertFalse(inbox.check_receipts(self.live, ""))
                progress = inbox.notification_progress(self.live)
                self.assertIn("read", progress[first["id"]])
                self.assertIn("retired", progress[reminder.stem])
                self.assertNotIn("handoff", progress[reminder.stem])
                self.assertNotIn("visible", progress[first["id"]])
                self.assertEqual(self.notices.state(task), "retrieved")
                self.assertFalse(list((self.live / inbox.DEFERRED).iterdir()))
                # Reusing the task ID for a new attempt must still surface the new report.
                self.notices.send(self.task(key, seq=2))
                fresh, = inbox.take(self.live, "hook-midturn")
                self.assertFalse(fresh["informational"])
                self.assertNotEqual(fresh["id"], first["id"])
                self.notices.retrieved(self.tasks[key])

    def test_busy_receipts_still_keep_one_public_line_for_an_early_confirmation(self):
        task = self.task(WEB)
        self.notices.send(task)
        with inbox.receipt_lock(self.live):
            inbox.result_read(self.live, self.notices.current(WEB), resolved=True)
        message, = inbox.take(self.live, "terminal")
        self.assertTrue(message["informational"])
        self.assertIn("Already confirmed", message["text"])
        self.assertNotIn("read", inbox.notification_progress(self.live)[message["id"]])
        inbox.track_receipts(self.live, [message])
        self.assertFalse(inbox.check_receipts(self.live, ""))
        self.assertFalse(inbox.take(self.live, "hook-stop"))

    def test_concurrent_hooks_preserve_unread_work_for_all_parents(self):
        for agent in ("claude", "codex", "antigravity"):
            with self.subTest(agent=agent):
                self.h.agent(agent)
                event = "PreInvocation" if agent == "antigravity" else "UserPromptSubmit"
                task = self.task(WEB)
                self.notices.send(task)
                initial = self.notices.current(WEB)
                with inbox.receipt_lock(self.live):
                    self.assertIn(WEB, str(self.h.hook(agent, event)))
                    self.assertIn(initial, inbox.receipt_ids(self.live)["pending"])
                    self.notices.send(task, reminder=True)
                    self.notices.retrieved(task)
                    self.notices.send(self.task(DATA))
                answer = self.h.hook(agent)["reason"]
                self.assertIn(DATA, answer)
                self.assertNotIn(WEB, answer)
                self.assertNotIn("結果未取得", answer)
                self.assertIn("handoff", inbox.notification_progress(self.live)[initial])
                self.notices.retrieved(self.tasks[DATA])
                self.assertFalse(self.h.hook(agent))

    def test_wait_any_names_external_prerequisite_while_busy_and_stays_quiet_after_read(self):
        self.h.agent("claude")
        self.task(WEB)
        self.task(DEP, 2, status="waiting")
        self.task(WRITER, 3, status="running")
        self.plans.publish()
        parent_wait.publish(self.live, WRITER, "running")
        parent_wait.publish(self.live, DEP, "waiting", depends_on=[WEB, WRITER])
        with shared_lease.gate(self.root, True), inbox.listener(self.live, inbox.WATCH_LOCK), \
                inbox.listener(self.live, inbox.RELAY_LOCK):
            self.assertFalse(parent_wait.snapshot(self.live)[1])
            parent_wait.publish(self.live, DEP, "waiting", depends_on=[WEB])
            answer = parent_wait.wait(self.live, 1)
            self.assertEqual(answer["attention"], [{"kind": "task", "id": DEP, "status": "waiting"}])
            self.h.watch.check()
            inbox.write_json(self.live / inbox.RELAY_STATUS, {"reason": "ready", "at": time.time()})
            first = self.h.hook("claude")["reason"]
            self.assertIn(WEB, first)
            self.assertNotIn(DEP, first)
            self.assertFalse(self.h.hook("claude"))
            self.h.watch.check()
            self.assertFalse(inbox.pending(self.live))
            self.tasks[WEB]["status"] = "completed"
            self.plans.publish()
            self.assertFalse(parent_wait.snapshot(self.live)[1])

    def test_missing_notice_and_fallback_watch_keep_safe_labels(self):
        for key, mode in ((WEB, "literature"), (DATA, "data_only")):
            with self.subTest(key=key), patch.object(inbox, "put", side_effect=inbox.InboxError("full")):
                self.notices.send(self.task(key))
            item, = parent_wait.work(self.live)
            self.assertEqual(item["research"], mode)
            self.assertIn(mode, parent_wait.stop_action(self.live)[0])
            recovered = background_watch.send(self.live, item, False)
            self.assertIn("No workspace lease needed", recovered["text"])
            self.assertIn("調査通知", inbox.receipt(recovered))
            self.assertNotIn("private", str(recovered))
            parent_wait.retrieved(self.live, key)
            inbox.take(self.live, "hook-stop")
        parent_wait.publish(self.live, DATA, "verified", research="unsafe field")
        self.assertNotIn("research", next(parent_wait.work(self.live)))

    def test_invalid_groups_legacy_marks_and_quarantine(self):
        self.h.agent("codex")
        self.task(WEB, 3)
        self.task(FILE, 4)
        self.plans.publish()
        path = self.root / plan_store.INDEX
        data = json.loads(path.read_text())
        for change in (dict(independent_count=True), dict(independent_ids=[FILE]),
                       dict(independent_ids=["a private URL"]), dict(independent_seq=5),
                       dict(workspace_ids=[]), dict(workspace_seq=0)):
            inbox.write_json(path, data | change)
            self.assertEqual(plan_store.digest(self.root), {})
        inbox.write_json(path, data)
        quarantine = self.root / "orchestration/quarantine"
        quarantine.touch()
        self.assertFalse(self.h.hook("codex"))
        self.assertNotIn(WEB, parent_context._overview(self.root))
        quarantine.unlink()
        inbox.write_json(self.live / parent_context.REQUEST, {"acceptance": {"demo": 4}})
        answer = self.h.hook("codex")["reason"]
        self.assertIn(WEB, answer)
        self.assertNotIn(FILE, answer)
        self.assertFalse(self.h.hook("codex"))
