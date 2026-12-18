"""Durable parent handoff, hook snapshots and both public transports."""

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime/agentrun"))

import inbox
import parent_wait
import plan_store
import shared_lease
import test_delegate_service as fixtures
from test_orchestrate import Configured


class Handoff(Configured):
    def plan(self, name="demo", **fields):
        return self.s.call("plan", {"plan_id": name, **fields})

    def index(self):
        return plan_store.digest(self.runs, self.s.store)

    def test_notes_do_not_scan_or_lock_workspace_or_start_work(self):
        cmd = {"tool_name": "Bash", "tool_input": {"command": "agent-delegate plan demo --goal '設計の改訂'"}}
        with shared_lease.gate(self.runs, True), patch("orchestrate.evidence", side_effect=AssertionError):
            shared_lease.parent_hook(cmd, True, self.runs)
            state = self.plan(goal="設計の改訂", acceptance="改訂版を検証", decisions="第2章を優先")
            shared_lease.parent_hook(cmd, False, self.runs)
            self.assertEqual(self.index()["open_plans"], 1)
            self.assertEqual(state["tasks"], [])
            self.assertEqual(self.index()["run_tasks"], 0)
            self.assertEqual(self.index()["latest_plan_id"], "demo")
            self.assertEqual(self.plan(next_steps="独立監査", if_revision=1)["revision"], 2)
            with self.assertRaisesRegex(ValueError, "changed"):
                self.plan(next_steps="old", if_revision=1)
            self.assertEqual(self.plan()["goal"], state["goal"])
            self.assertEqual(self.plan()["next_steps"], "独立監査")
        self.assertEqual(shared_lease.parent_state(self.runs), {"ready": True})
        self.assertFalse((self.s.store / "orchestration/tasks.json").exists())
        for base in self.runs, self.s.store:
            raw = (base / plan_store.INDEX).read_text()
            self.assertNotIn("設計", raw)
            self.assertNotIn("独立監査", raw)
            self.assertLess(len(raw), 4096)
        with patch("safe_files.write", side_effect=AssertionError("writes on prompt")):
            self.assertEqual(self.index()["latest_plan_id"], "demo")

    def test_real_dag_follows_approvals_and_live_optional_review(self):
        self.plan(goal="改訂", decisions="テストを先に実施", next_steps="実装を委任")
        read = self.submit("read")["task_id"]
        edit = self.submit("edit", task="mode=write finding", capability="implementation",
                           depends_on=[read], required=False)["task_id"]
        self.wait(read, "verified")
        state = self.plan()
        self.assertEqual(state["tasks"][1]["depends_on"], [read])
        self.assertEqual(state["tasks"][1]["status"], "waiting")
        with patch("plan_store.PAGE", 1):
            first = self.plan()
            second = self.plan(offset=first["next_offset"])
            self.assertEqual(first["tasks"] + second["tasks"], state["tasks"])
            self.assertIsNone(second["next_offset"])
        self.assertEqual(self.index()["attention_ids"], [read])
        self.assertGreater(self.index()["last_dispatch_at"], 0)
        self.assertEqual(self.index()["run_tasks"], 2)
        with self.assertRaisesRegex(ValueError, "running"):
            self.plan(abandon="keep work in background")
        self.control(read, "confirm", "調査結果を確認")
        self.wait(edit, "changes_requested")
        self.assertEqual(self.index()["pending_reviews"], 1)
        self.assertEqual(self.index()["attention_ids"], [edit])
        current = self.plan()
        self.assertEqual(current["tasks"][0]["conclusion"], "調査結果を確認")
        self.assertEqual(current["tasks"][1]["next_action"], "repair")
        self.assertTrue(current["tasks"][1]["requires_acceptance"])
        self.assertNotIn("findings", str(current))
        with self.assertRaisesRegex(ValueError, "acceptance"):
            self.plan(close=True)
        self.control(edit, "repair", "fixed mode=write")
        self.wait(edit, "verified")
        self.assertEqual(self.index()["pending_reviews"], 0)
        self.assertEqual(self.index()["awaiting_acceptance"], 1)
        with self.assertRaisesRegex(ValueError, "acceptance"):
            self.plan(close=True)
        self.control(edit, "confirm")
        self.assertEqual(self.index()["accepted"], 2)
        self.assertEqual(self.plan()["status"], "open")
        closed = self.plan(close=True, next_steps="統合済み")
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(self.plan(close=True, next_steps="統合済み"), closed)
        self.assertEqual(self.index()["completed_plans"], 1)
        self.assertFalse(self.s.call("plan", {})["plans"])
        self.assertEqual(self.s.call("plan", {"all": True})["plans"][0]["status"], "closed")
        with self.assertRaisesRegex(ValueError, "reopen"):
            self.submit("follow")
        self.assertEqual(self.plan(reopen=True)["total_tasks"], 2)
        self.assertEqual(self.index()["active_tasks"], 0)

    def test_resume_restores_parent_context_without_replaying_or_claiming_results(self):
        self.plan(goal="goal", decisions="agreed", acceptance="review", next_steps="read result")
        key = self.submit("lookup")["task_id"]
        self.s.call("task_wait", {"task_ids": [key], "timeout": 20})

        def status():
            return self.s.call("task_status", {"task_id": key})

        self.assertEqual(status()["notice_state"], "posted")
        self.assertEqual(self.plan()["tasks"][0]["status"], "verified")
        self.assertEqual(status()["notice_state"], "posted")
        self.s.close()
        self.runs = self.root / "runs2"
        (self.runs / "live").mkdir(parents=True)
        (self.runs / "session.json").write_text(json.dumps({"agent": "claude", "run_id": "r2"}))
        self.assertEqual(self.index()["attention_ids"], [key])
        self.assertEqual(self.index()["run_tasks"], 0)
        self.assertEqual(self.index()["last_dispatch_at"], 0)
        self.s = self.service(orchestrator=True, routing=str(self.path))
        self.assertEqual(self.index()["attention_ids"], [key])
        handoff = self.plan()
        self.assertEqual([handoff[k] for k in plan_store.FIELDS], ["goal", "agreed", "review", "read result"])
        self.assertEqual(handoff["tasks"][0]["status"], "verified")
        self.assertEqual(status()["attempt"], 1)
        self.assertFalse(self.s.coordinator.pool.active)

    def test_interrupt_rebuilds_a_stale_digest_without_approving_or_replaying_work(self):
        self.plan(goal="review")
        key = self.submit("read")["task_id"]
        self.wait(key, "verified")
        self.s.close()
        path = self.s.store / "orchestration/tasks.json"
        data = json.loads(path.read_text())
        data["tasks"][key]["status"] = "running"
        path.write_text(json.dumps(data))
        cache = self.s.store / plan_store.INDEX
        stale = dict(json.loads(cache.read_text()), attention_ids=[], active_tasks=1, awaiting_acceptance=0)
        cache.write_text(json.dumps(stale))
        # Before the first service RPC on resume, wait-any can only see the new run.
        # Opening a plan reconciles interrupted work and publishes the task for inspection.
        self.runs = self.root / "resumed"
        (self.runs / "live").mkdir(parents=True)
        (self.runs / "session.json").write_text(json.dumps({"agent": "claude", "run_id": "r_resume-1"}))
        self.assertEqual(self.index()["active_tasks"], 1)
        self.assertEqual(parent_wait.wait(self.runs / "live", 1)["next_action"], "idle")
        self.s = self.service(orchestrator=True, routing=str(self.path))
        result = self.plan()
        self.assertEqual(result["tasks"][0]["status"], "unknown")
        wait = parent_wait.wait(self.s.live, 1)
        self.assertEqual(wait["next_action"], "inspect")
        self.assertEqual([item["id"] for item in wait["attention"]], [key])
        self.assertEqual(self.index()["attention_ids"], [key])
        self.assertEqual(self.index()["blocked"], 1)
        self.assertEqual(self.index()["awaiting_acceptance"], 0)
        self.assertFalse(self.s.coordinator.pool.active)
        self.assertEqual(self.s.call("task_status", {"task_id": key})["attempt"], 1)
        with self.assertRaisesRegex(ValueError, "acceptance"):
            self.plan(close=True)
        self.assertEqual(self.plan(abandon="reconciled separately")["status"], "abandoned")

    def test_cli_hooks_recover_the_plan_after_resume_and_compaction(self):
        self.s.close()
        hooks = fixtures.ROOT / "common/hooks"
        for provider in ("claude", "codex", "antigravity"):
            with self.subTest(provider=provider):
                # Each CLI resumes its own session, with a fresh run and the same session store.
                config = {"orchestrator": True, "routing": str(self.path), "worker_agent": provider,
                          "store": str(self.root / ("store-" + provider))}
                self.runs = self.root / ("first-" + provider)
                (self.runs / "live").mkdir(parents=True)
                (self.runs / "session.json").write_text(json.dumps({"agent": provider, "run_id": "r"}))
                probe = {"tool_name": "Bash", "tool_input": {"command": shared_lease.PROBE}}
                shared_lease.parent_hook(probe, True, self.runs)
                shared_lease.parent_hook(probe, False, self.runs)
                self.s = self.service(**config)
                self.plan(goal="private goal", decisions="private decisions", next_steps="private instructions")
                key = self.submit("lookup")["task_id"]
                self.wait(key, "verified")
                self.s.close()
                self.runs = self.root / ("resume-" + provider)
                (self.runs / "live").mkdir(parents=True)
                (self.runs / "session.json").write_text(json.dumps({"agent": provider, "run_id": "r_resume-1"}))
                self.s = self.service(**config)
                self.s.close()  # reminders work with no service or model running
                agy = provider == "antigravity"
                event = "PreInvocation" if agy else "SessionStart"
                manifest = fixtures.ROOT / "agents" / provider / "hooks.manifest.json"
                self.assertTrue(any(entry.get("script") == "session_log.py"
                                    for hook in json.loads(manifest.read_text())["hooks"] if hook["event"] == event
                                    for entry in hook["entries"]))
                args = [sys.executable]
                if provider != "claude":
                    args.append(hooks / "worker_hook.py")
                if agy:
                    args += ["--antigravity", event]
                args.append(hooks / "session_log.py")
                env = dict(os.environ, AGENTRUN_DIR=str(self.runs), AGENTRUN_ROLE="orchestrator",
                           AGENTRUN_AGENT=provider, PYTHONPATH=str(fixtures.RUNTIME))
                if provider == "claude":
                    env["CLAUDE_PROJECT_DIR"] = "/workspace"
                for phase, steps in (("resume", 100), ("compact", 5), ("continued", 6)):
                    if phase == "continued" and not agy:
                        continue
                    payload = ({"hookEventName": event, "conversationId": "c", "initialNumSteps": steps,
                                "lastUserInput": "continue"} if agy else {"hook_event_name": event, "source": phase})
                    result = subprocess.run(args, env=env, input=json.dumps(payload), check=True, capture_output=True,
                                            text=True, timeout=10)
                    context = str(json.loads(result.stdout))
                    if phase == "continued":
                        self.assertNotIn("agent-delegate plan demo", context)
                        continue
                    self.assertIn("agent-delegate plan demo", context)
                    self.assertIn(key, context)
                    self.assertNotIn("private", context)

    def test_unrelated_pending_work_does_not_block_another_plan(self):
        self.plan(goal="Finish this plan")
        self.plan("other", goal="Later request")
        key = self.submit("other", plan_id="other")["task_id"]
        self.wait(key, "verified")
        self.assertEqual(self.plan(close=True)["status"], "closed")
        self.assertEqual(self.index()["open_plans"], 1)
        self.assertEqual(self.index()["latest_plan_id"], "other")
        self.assertEqual(self.index()["attention_ids"], [key])
        self.assertEqual(self.s.call("task_status", {"task_id": key})["status"], "verified")
        self.s.close()
        worker = self.service()
        with self.assertRaisesRegex(ValueError, "Unknown delegation action"):
            worker.call("plan", {"plan_id": "other"})

    def test_focus_survives_late_results_resume_and_archive_without_accepting_a_backlog(self):
        self.plan("old", goal="Previous assignment")
        self.plan(goal="Current assignment")
        first = self.submit("current")["task_id"]
        self.wait(first, "verified")
        old = self.submit("late", plan_id="old")["task_id"]
        self.wait(old, "verified")
        self.plan("old", decisions="Reviewed notes later")
        index = self.index()
        self.assertEqual(index["current_plan_id"], "demo")
        self.assertEqual(index["acceptance_ids"], [first])
        self.assertEqual(index["awaiting_acceptance"], 1)
        self.assertEqual(index["open_plans"], 2)
        rows = self.s.call("plan", {})["plans"]
        self.assertTrue(rows[0]["current"])
        self.assertNotIn("archive_hint", rows[0])
        self.assertIn("plan old --abandon", rows[1]["archive_hint"])
        focused = self.plan("old", focus=True)
        self.assertEqual(self.plan("old", focus=True), focused)
        self.assertEqual(self.s.call("policy", {})["current_plan_id"], "old")
        self.assertEqual(self.index()["acceptance_ids"], [old])
        self.plan(next_steps="No change of focus")
        self.s.close()
        self.s = self.service(orchestrator=True, routing=str(self.path))
        self.assertEqual(self.plan()["current_plan_id"], "old")
        self.assertEqual(self.index()["acceptance_ids"], [old])
        self.plan("old", abandon="Replaced after publication")
        self.assertIsNone(self.index()["current_plan_id"])
        self.assertFalse(self.index()["attention_ids"])
        self.assertEqual(self.plan("old")["tasks"][0]["status"], "verified")
        with self.assertRaisesRegex(ValueError, "reopen"):
            self.plan("old", focus=True)
        self.assertTrue(self.plan(reopen=True, focus=True)["current"])
        self.assertEqual(self.index()["attention_ids"], [first])
        self.assertFalse(self.plan("old", reopen=True)["current"])
        self.assertEqual(self.plan("old")["tasks"][0]["status"], "verified")

    def test_abandon_retires_unread_work_without_faking_retrieval_or_replaying_it(self):
        self.plan(goal="A superseded task")
        key = self.submit("old")["task_id"]
        self.s.call("task_wait", {"task_ids": [key], "timeout": 20})
        [notice] = inbox.take(self.s.live, "hook-midturn")
        inbox.track_receipts(self.s.live, [notice])
        self.assertEqual(parent_wait.wait(self.s.live, 1)["attention"][0]["plan_id"], "demo")
        archived = self.plan(abandon="No longer required")
        self.assertIsNone(archived["tasks"][0]["next_action"])
        self.assertIsNone(self.s.call("task_status", {"task_id": key})["next_action"])
        self.assertFalse(inbox.check_receipts(self.s.live, ""))
        self.assertEqual(parent_wait.wait(self.s.live, 1)["next_action"], "idle")
        progress = inbox.notification_progress(self.s.live)[notice["id"]]
        self.assertIn("retired", progress)
        self.assertNotIn("read", progress)
        self.assertNotIn("resolved", progress)
        self.s.close()
        self.s = self.service(orchestrator=True, routing=str(self.path))
        self.assertFalse(self.s.coordinator.notices.waiting)
        self.assertFalse(parent_wait.snapshot(self.s.live)[1])
        self.plan(reopen=True, focus=True)
        self.assertFalse(inbox.pending(self.s.live))
        self.assertEqual(self.s.call("task_status", {"task_id": key})["notice_state"], "retired")
        result = self.wait(key, "verified")
        self.assertEqual(len(result["attempts"]), 1)
        self.assertTrue(result["attempts"][0]["report"]["summary"])
        self.assertEqual(result["notice_state"], "retrieved")
        self.assertEqual(result["next_action"], "confirm")

    def test_legacy_multi_plan_cache_has_no_actionable_scope_until_rebuilt(self):
        self.plan("other", goal="A")
        self.plan(goal="B")
        path = self.runs / plan_store.INDEX
        old = json.loads(path.read_text())
        for field in ("current_plan_id", "acceptance_seq", "acceptance_ids"):
            del old[field]
        path.write_text(json.dumps(dict(old, awaiting_acceptance=5, attention_ids=["t-" + "a" * 20])))
        index = self.index()
        self.assertIsNone(index["current_plan_id"])
        self.assertFalse(index["attention_ids"])
        self.assertFalse(index["awaiting_acceptance"])

    def test_resume_defers_only_prior_verified_notices_until_that_plan_is_selected(self):
        self.plan("old", goal="Earlier work")
        key = self.submit("previous", plan_id="old")["task_id"]
        missing = self.submit("interrupted", plan_id="old")["task_id"]
        for ident in (key, missing):
            self.s.call("task_wait", {"task_ids": [ident], "timeout": 20})
        inbox.take(self.s.live, "hook-midturn")  # handed off but unread
        self.plan(goal="Next assignment")
        self.s.close()
        # An interrupted save left a verified result without an enqueue receipt.
        self.s.coordinator.notices.path(missing).unlink()
        fresh = self.root / "r2"
        (fresh / "live").mkdir(parents=True)
        (fresh / "session.json").write_text(json.dumps({"agent": self.worker_agent, "run_id": "r2"}))
        probe = {"tool_name": "Bash", "tool_input": {"command": shared_lease.PROBE}}
        shared_lease.parent_hook(probe, True, fresh)
        shared_lease.parent_hook(probe, False, fresh)
        self.s = self.service(orchestrator=True, routing=str(self.path), runs=str(fresh))
        self.s.coordinator.check_notices()
        self.assertFalse(inbox.pending(self.s.live))
        self.assertFalse(parent_wait.snapshot(self.s.live)[1])
        self.assertEqual(self.plan("old")["awaiting_acceptance"], 2)
        for ident in (key, missing):
            status = self.s.call("task_status", {"task_id": ident})
            self.assertEqual(status["notice_state"], "deferred")
            self.assertNotIn("notice_failed", status)
        # A newly finished background task remains visible, even on the old plan.
        other = self.submit("late", plan_id="old")["task_id"]
        self.s.call("task_wait", {"task_ids": [other], "timeout": 20})
        [first] = inbox.take(self.s.live, "hook-stop")
        self.assertEqual(first["delegation"], other)
        self.wait(other, "verified")
        self.plan("old", focus=True)
        with self.s.coordinator.pool.lock:
            self.s.coordinator.notices.next_check = 0
            self.s.coordinator.check_notices()
        restored = inbox.take(self.s.live, "hook-stop")
        self.assertEqual([(item["delegation"], item["result_reminder"]) for item in restored],
                         [(missing, False), (key, True)])
        for ident in (key, missing):
            self.assertEqual(self.wait(ident, "verified")["notice_state"], "retrieved")

    def test_legacy_tasks_and_cancelled_work_cannot_be_mistaken_for_success(self):
        key = self.submit("first")["task_id"]
        self.wait(key, "verified")
        self.assertEqual(self.plan()["status"], "open")
        self.control(key, "confirm")
        self.assertEqual(self.plan()["status"], "completed")
        # A legacy plan id stays usable until explicitly closed.
        second = self.submit("another")["task_id"]
        self.wait(second, "verified")
        self.control(second, "cancel")
        with self.assertRaisesRegex(ValueError, "acceptance"):
            self.plan(close=True)
        abandoned = self.plan(abandon="cancelled by user")
        self.assertEqual(self.plan(abandon="cancelled by user"), abandoned)
        self.assertEqual(abandoned["status"], "abandoned")
        self.assertEqual(abandoned["reason"], "cancelled by user")
        self.assertEqual(abandoned["tasks"][1]["status"], "cancelled")
        self.assertEqual(self.index()["completed_plans"], 0)
        self.assertEqual(self.index()["accepted"], 1)
        self.assertEqual(self.index()["total_tasks"], 2)
        self.assertEqual(self.index()["open_plans"], 0)
        self.assertNotIn("reason", self.plan(reopen=True))

    def test_concurrent_notes_and_paging_are_bounded(self):
        self.plan(goal="root")
        with ThreadPoolExecutor(4) as pool:
            updates = [pool.submit(self.plan, **{key: key}) for key in plan_store.FIELDS]
            for update in updates:
                update.result()
        state = self.plan()
        self.assertEqual(tuple(state[k] for k in plan_store.FIELDS), plan_store.FIELDS)
        for i in range(plan_store.PAGE):
            self.plan("id-" + str(i), goal="a" * 500)
        first = self.s.call("plan", {})
        self.assertEqual(first["next_offset"], plan_store.PAGE)
        self.assertLess(len(first["plans"][0]["goal"]), 500)
        more = self.s.call("plan", {"offset": first["next_offset"]})
        self.assertIsNone(more["next_offset"])
        self.assertEqual(len(more["plans"]), 1)
        self.assertEqual(more["total"], first["total"])

    def test_invalid_or_unsafe_notes_do_not_quarantine_the_session(self):
        for options in ({"plan_id": "../x"}, {"plan_id": 42}, {"goal": "no ID"}, {"plan_id": "new"},
                        {"goal": "a", "plan_id": "new", "offset": False}):
            with self.assertRaises(ValueError):
                self.s.call("plan", options)
        self.plan(goal="original")
        for fields in ({"goal": "文" * 2800}, {"next_steps": ""}, {"decisions": "a\0b"},
                       {"close": True, "abandon": "stop"}, {"close": 1}, {"reopen": "yes"},
                       {"goal": "test", "offset": 1}, {"offset": 4}, {"focus": 1},
                       {"focus": True, "close": True}, {"focus": True, "abandon": "later"}):
            with self.assertRaises(ValueError):
                self.plan(**fields)
        with patch("safe_files.write", side_effect=OSError("no space")), self.assertRaises(OSError):
            self.plan(goal="never committed")
        self.assertEqual(self.plan()["goal"], "original")
        self.assertFalse(self.s.call("policy", {})["quarantined"])
        self.s.close()
        path = self.s.store / plan_store.NOTES
        outside = self.root / "saved"
        path.rename(outside)
        for link in os.link, os.symlink:
            link(outside, path)
            self.s = self.service(orchestrator=True, routing=str(self.path))
            self.assertIn("warning", self.s.call("plan", {}))
            with self.assertRaisesRegex(ValueError, "unreadable"):
                self.plan(goal="do not overwrite")
            self.assertFalse(self.s.call("policy", {})["quarantined"])
            self.assertFalse(self.s.call("task_status", {})["tasks"])
            self.s.close()
            path.unlink()
        self.assertIn("original", outside.read_text())

    def test_forged_cache_never_becomes_instructions(self):
        self.plan(goal="secret")
        path = self.runs / plan_store.INDEX
        valid = json.loads(path.read_text())
        for fields in ({"latest_plan_id": "inject words"}, {"attention_ids": ["invalid"]},
                       {"attention_ids": ["t-" + "f"*20] * 7}, {"run_tasks": -1},
                       {"active_tasks": True}, {"last_dispatch_at": float("inf")},
                       {"current_plan_id": "other"}, {"acceptance_ids": ["invalid"]}, {"acceptance_seq": True}):
            path.write_text(json.dumps({**valid, **fields}))
            self.assertFalse(plan_store.digest(self.runs, self.root / "nonexistent"))
        path.write_text(json.dumps({**valid, "extra": "private text"}))
        self.assertNotIn("private", str(self.index()))
        self.assertNotIn("secret", str(self.index()))

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "The stdio server needs mcp==1.26.0")
    def test_real_cli_and_stdio_share_one_handoff(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        self.s.close()
        self.short_socket_dir = fixtures.Transport.short_socket_dir.__get__(self)
        fixtures.Transport.serve(self, orchestrator=True, routing=str(self.path))
        cli = fixtures.Transport.cli.__get__(self)
        created = json.loads(cli("plan", "demo", "--goal", "共通", "--next", "確認").stdout)
        params = StdioServerParameters(command=sys.executable, args=[str(fixtures.RUNTIME / "delegate_mcp.py")],
                                       env={"AGENTRUN_ROLE": "orchestrator",
                                            "AGENTRUN_DELEGATE_RUNTIME": str(self.socket_dir)})

        async def exercise():
            async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
                await session.initialize()
                self.assertIn("delegate_plan", {tool.name for tool in (await session.list_tools()).tools})
                reply = await session.call_tool("delegate_plan", {"plan_id": "demo"})
                self.assertEqual(json.loads(reply.content[0].text), created)
                reply = await session.call_tool("delegate_plan", {"plan_id": "demo", "decisions": "合意",
                                                                   "if_revision": 1})
                self.assertFalse(reply.isError, reply.content)
                self.assertTrue(json.loads(cli("plan", "another", "--goal", "別件", "--focus").stdout)["current"])
                reply = await session.call_tool("delegate_plan", {"plan_id": "demo", "focus": True})
                self.assertFalse(reply.isError, reply.content)
                self.assertEqual(json.loads(cli("plan").stdout)["current_plan_id"], "demo")
                return json.loads(reply.content[0].text)

        result = asyncio.run(exercise())
        self.assertEqual(result, json.loads(cli("plan", "demo").stdout))
        self.assertEqual((result["next_steps"], result["decisions"]), ("確認", "合意"))
        self.assertEqual(json.loads(cli("plan", "demo", "--close").stdout)["status"], "closed")
        for role in ("delegate", "reviewer"):
            cli("plan", "demo", env={"AGENTRUN_ROLE": role}, expected=3)
