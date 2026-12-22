"""Role continuity, passive Stop and request boundaries through the actual managed hook adapters."""

import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime/agentrun"))

import delegate_config
import inbox
import parent_context
import parent_policy
import parent_wait
import plan_store
import shared_lease
import test_parent_wait as harness
from routing import Policy


class Context(unittest.TestCase):
    hook = harness.Parent.hook
    process = harness.Parent.process

    def setUp(self):
        harness.Parent.setUp(self)
        self.skills = self.root / "skills"
        self.path = self.skills / "delegate/routing.json"
        self.path.parent.mkdir(parents=True)
        self.policy = json.loads((harness.ROOT / "common/skills/delegate/routing.json").read_text())
        self.save()
        self.env[delegate_config.SKILLS_OVERRIDE] = str(self.skills)
        self.env["AGENTRUN_TERMINAL_RELAY"] = "1"
        self.env["AGENTRUN_WORKSPACE"] = "/workspace"

    def save(self):
        self.path.write_text(json.dumps(self.policy))

    def agent(self, agent):
        self.env["AGENTRUN_AGENT"] = agent
        inbox.write_json(self.root / "session.json", {"agent": agent, "run_id": "one"})

    def test_verified_route_never_asks_for_a_log_or_a_model_heartbeat(self):
        self.process()
        parent_wait.publish(self.live, harness.TASK, "reviewing")
        with inbox.listener(self.live, inbox.WATCH_LOCK), inbox.listener(self.live, inbox.RELAY_LOCK):
            self.watch.check()
            inbox.write_json(self.live / inbox.RELAY_STATUS, {"reason": "turn_pending", "at": time.time()})
            for agent in ("codex", "antigravity", "claude"):
                with self.subTest(agent=agent):
                    self.agent(agent)
                    self.assertFalse(self.hook(agent, stop_hook_active=False, continuationActive=False))
                    self.assertFalse((self.live / parent_wait.REQUEST).exists())
                    self.assertFalse((self.root / "orchestration/parent.json").exists())
            self.assertEqual((self.live / "session_log.md").read_text().count("通知待機中"), 3)
            # Same work, listener still holds its lock but missed its heartbeat.
            inbox.write_json(self.live / inbox.RELAY_STATUS, {"reason": "ready", "at": time.time() - 120})
            self.assertIn("wait-any", self.hook("claude")["reason"])
            self.assertFalse(self.hook("claude"))
            # The last fallback request cannot mask a result.
            self.process(ended_epoch=5000, exit_code=11)
            self.assertIn("sweep-ref6", self.hook("claude")["reason"])

    def test_session_start_does_not_claim_or_reset_a_request_when_compacting(self):
        for agent in ("claude", "codex"):
            with self.subTest(agent=agent):
                self.agent(agent)
                msg = inbox.put(self.live, "process", "Private details", process="train", exit_code=1)
                parent_policy.allow(self.root, "direct work granted", policy=Policy(self.path))
                for source in ("startup", "resume", "compact"):
                    answer = self.hook(agent, "SessionStart", source=source)
                    context = answer["hookSpecificOutput"]["additionalContext"]
                    self.assertIn("Orchestrator", context)
                    self.assertNotIn("Private details", context)
                    self.assertTrue(parent_policy.status(self.root, policy=Policy(self.path))["direct"])
                    self.assertEqual(len(inbox.pending(self.live)), 1)
                answer = self.hook(agent, "UserPromptSubmit", prompt="new confidential instruction")
                self.assertIn("Orchestrator", str(answer))
                self.assertIn("Private details", str(answer))
                self.assertIn("parent_runs", str(answer))
                self.assertIn("procwatch", str(answer))
                self.assertFalse(parent_policy.status(self.root, policy=Policy(self.path))["direct"])
                self.assertEqual(inbox.delivered(self.live)[-1]["id"], msg["id"])
                self.assertNotIn("confidential", (self.live / parent_context.CONTEXT).read_text())

    def test_synthetic_wake_does_not_extend_or_reset_a_parent_exception(self):
        for agent in ("codex", "claude", "antigravity"):
            self.agent(agent)
            event = "PreInvocation" if agent == "antigravity" else "UserPromptSubmit"

            def post(text, agent=agent, event=event):
                self.hook(agent, event, lastUserInput=text, prompt=text)
                return parent_policy.status(self.root, policy=Policy(self.path))["direct"]

            parent_policy.allow(self.root, "integration work", policy=Policy(self.path))
            self.assertTrue(post("［プロセス終了の通知 2026-10-01 11:00］\nsweep-ref6"))
            if agent == "claude":
                self.assertTrue(post("agentrun has a background update. Check the attached hook context."))
            self.assertFalse(post("independent new assignment"))

    def test_agy_shrink_hot_reload_and_prompt_do_not_repeat_the_context(self):
        self.agent("antigravity")

        def reply(n, prompt="secret text", **kw):
            return self.hook("antigravity", "PreInvocation", initialNumSteps=n, invocationNum=n,
                             lastUserInput=prompt, **kw)

        self.assertIn("Orchestrator", str(reply(91)))
        self.assertFalse(reply(92))
        self.assertIn("Orchestrator", str(reply(4)))
        self.assertFalse(reply(5))
        self.assertIn("Orchestrator", str(reply(6, "new confidential text")))
        self.assertNotIn("confidential", (self.live / parent_context.CONTEXT).read_text())
        self.assertFalse(reply(7, "nested", rootConversationId="outer"))
        self.policy["orchestration"]["enforcement"] = "strict"
        self.save()
        self.assertIn("Routing changed", str(reply(8, "new confidential text")))
        self.assertFalse(reply(9, "new confidential text"))
        self.policy["orchestration"]["role_reminder"] = False
        self.save()
        self.assertFalse(reply(1))
        self.assertFalse(reply(2, "new"))

    def test_agy_repeated_text_after_stop_is_a_new_request_but_a_continuation_is_not(self):
        self.agent("antigravity")
        args = {"initialNumSteps": 4, "lastUserInput": "do that again"}
        self.hook("antigravity", "PreInvocation", **args)
        policy = Policy(self.path)
        parent_policy.allow(self.root, "necessary direct work", policy=policy)
        self.assertTrue(self.hook("antigravity", continuationActive=False))
        self.assertFalse(self.hook("antigravity", "PreInvocation", **args))
        self.assertTrue(parent_policy.status(self.root, policy=policy)["direct"])
        self.assertFalse(self.hook("antigravity"))
        self.assertIn("Orchestrator", str(self.hook("antigravity", "PreInvocation", **args)))
        self.assertFalse(parent_policy.status(self.root, policy=policy)["direct"])

    def test_deactivated_routes_expire_direct_grant_and_never_spin_on_errors(self):
        self.agent("claude")
        parent_policy.allow(self.root, "integration work", policy=Policy(self.path))
        self.policy["enabled"] = False
        self.save()
        self.assertIn("disabled", str(self.hook("claude", "UserPromptSubmit", prompt="separate task")))
        self.assertFalse(parent_policy.status(self.root, policy=Policy(self.path))["direct"])
        self.path.write_text("malformed")
        self.assertIn("Cannot read", str(self.hook("claude", "SessionStart")))
        self.assertFalse(self.hook("claude"))
        self.assertFalse(self.hook("claude", "SessionStart", agent_id="child"))
        self.env["AGENTRUN_ROLE"] = "worker"
        self.assertFalse(self.hook("claude", "SessionStart"))

    def test_parent_review_reminder_once_per_generation_and_no_direct_override_on_compaction(self):
        self.agent("codex")
        policy = Policy(self.path)
        payload = {"tool_name": "Write", "tool_input": {"file_path": "/workspace/code.py", "content": "z" * 5000}}
        for _ in range(2):
            parent_policy.after(self.root, payload, policy=policy)
            self.assertIn("independent review", str(self.hook("codex", "SessionStart", source="compact")))
            self.assertIn("--parent-review", self.hook("codex")["reason"])
            self.assertFalse(self.hook("codex"))

    def test_read_but_unconfirmed_work_is_not_hidden_by_an_independent_process(self):
        self.agent("codex")
        self.process()
        index = {"open_plans": 1, "latest_plan_id": "demo", "active_tasks": 0, "pending_reviews": 0,
                 "awaiting_acceptance": 1, "blocked": 0, "attention_ids": [harness.TASK], "total_tasks": 1,
                 "accepted": 0, "completed_plans": 0, "run_tasks": 1, "last_dispatch_at": time.time()}
        (self.root / "orchestration").mkdir(exist_ok=True)
        inbox.write_json(self.root / plan_store.INDEX, index)
        with inbox.listener(self.live, inbox.WATCH_LOCK), inbox.listener(self.live, inbox.RELAY_LOCK):
            self.watch.check()
            inbox.write_json(self.live / inbox.RELAY_STATUS, {"reason": "ready", "at": time.time()})
            self.assertIn("await acceptance", self.hook("codex")["reason"])
            self.assertFalse(self.hook("codex"))
            self.assertFalse((self.live / parent_wait.REQUEST).exists())

    def test_all_parents_defer_checks_while_busy_and_ask_only_for_new_verified_work(self):
        a, b, waiting = ("t-" + c * 20 for c in "abc")
        path = self.root / plan_store.INDEX
        path.parent.mkdir(exist_ok=True)
        for n, agent in enumerate(("claude", "codex", "antigravity")):
            with self.subTest(agent=agent):
                self.agent(agent)
                plan = "report-" + str(n)
                index = dict(open_plans=3, latest_plan_id=plan, current_plan_id=plan, active_tasks=1,
                             pending_reviews=0, awaiting_acceptance=2, blocked=0, total_tasks=5,
                             attention_ids=[a, b], acceptance_ids=[a, b], acceptance_seq=44,
                             accepted=0, completed_plans=0, run_tasks=3, last_dispatch_at=time.time())
                inbox.write_json(path, index)
                with shared_lease.gate(self.root, True):
                    self.assertFalse(self.hook(agent))
                    self.assertFalse(self.hook(agent))
                    overview = parent_context._overview(self.root)
                    self.assertIn("deferred", overview)
                    self.assertNotIn(a, overview)
                    self.assertNotIn("awaiting acceptance", overview)
                first = self.hook(agent)["reason"]
                self.assertIn("plan " + plan, first)
                self.assertIn(a, first)
                self.assertIn("Confirm only after verification", first)
                self.assertFalse(self.hook(agent))
                # Another result changed status, including a failed confirmation.
                index.update(acceptance_ids=[b], acceptance_seq=42, awaiting_acceptance=1, blocked=1,
                             attention_ids=[waiting, b])
                inbox.write_json(path, index)
                self.assertFalse(self.hook(agent))
                index.update(acceptance_seq=53)
                inbox.write_json(path, index)
                second = self.hook(agent)["reason"]
                self.assertIn(b, second)
                self.assertNotIn(waiting, second)
                self.assertFalse(self.hook(agent))

    def test_all_parents_deliver_current_questions_first_and_quiet_processed_receipts(self):
        path = self.root / plan_store.INDEX
        path.parent.mkdir(exist_ok=True)
        inbox.write_json(path, dict(open_plans=2, latest_plan_id="work", current_plan_id="work",
                                    active_tasks=1, pending_reviews=0, awaiting_acceptance=0, blocked=0,
                                    attention_ids=[], total_tasks=3, accepted=0, completed_plans=0,
                                    run_tasks=3, last_dispatch_at=time.time()))
        for agent in ("claude", "codex", "antigravity"):
            with self.subTest(agent=agent):
                self.agent(agent)
                old, ready, urgent = ("t-" + c * 20 for c in "abc")
                info = inbox.put(self.live, "delegate", "Status update only.", delegation=old, plan_id="past",
                                 outcome="stale", informational=True)
                checked = inbox.put(self.live, "delegate", "Awaiting inspection", delegation=ready,
                                    plan_id="work", outcome="verified")
                question = inbox.put(self.live, "delegate", "Question", delegation=urgent,
                                     plan_id="work", outcome="needs_input")
                event = "PreInvocation" if agent == "antigravity" else "UserPromptSubmit"
                answer = str(self.hook(agent, event))
                self.assertLess(answer.index(inbox.receipt(question)), answer.index(inbox.receipt(checked)))
                self.assertLess(answer.index(inbox.receipt(checked)), answer.index(inbox.receipt(info)))
                self.assertIn("（計画 past）（状態のみ）", answer)
                inbox.result_read(self.live, checked["id"])
                inbox.result_read(self.live, question["id"], resolved=True)
                self.assertFalse(self.hook(agent))
                self.assertFalse(self.hook(agent))
                self.assertNotIn("visible", inbox.notification_progress(self.live)[checked["id"]])


if __name__ == "__main__":
    unittest.main()
