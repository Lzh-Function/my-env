"""Passive shared-job hints through each managed CLI hook adapter."""

import os
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime/agentrun"))

import inbox
import parent_wait
import resource_activity
import resource_context as context
import resource_policy
import test_parent_wait as harness

SECRET = "private-name --token=/secret/path"
PREFIX = "Shared job snapshot"
GIB = 1024 ** 3


def snapshot():
    return dict(version=1, job="123", at=time.time(), age=1, ticket="f" * 48, self="3",
                cpu_total=64, cpu_cores=42.2, memory_used=183 * GIB, memory_total=256 * GIB,
                memory_available=73 * GIB, memory_reserved=8 * GIB, memory_headroom=56 * GIB,
                pressure="normal", steps={
                    "1": dict(agent="claude", foreground=0, processes=1, delegates=0, cpu_cores=32,
                              memory_used=140 * GIB, memory_reserved=8 * GIB, command=SECRET),
                    "2": dict(agent="antigravity", foreground=1, processes=0, delegates=1,
                              cpu_cores=8, memory_used=28 * GIB, repo=SECRET),
                    "3": dict(agent="codex", foreground=0, processes=0, delegates=0,
                              cpu_cores=2.2, memory_used=15 * GIB)},
                gpus=[dict(index=0, utilization=98, memory_used=71 * GIB, memory_total=80 * GIB,
                           steps=["1"], busy=True, reserved_by="1"),
                      dict(index=1, utilization=0, memory_used=2 * GIB, memory_total=80 * GIB,
                           steps=[], busy=False, reserved_by=None)])


class SharedContext(unittest.TestCase):
    hook = harness.Parent.hook

    def setUp(self):
        harness.Parent.setUp(self)
        self.env.update(AGENTRUN_SHARED_JOB="1", SLURM_JOB_ID="123", SLURM_STEP_ID="3",
                        PROCWATCH_DIR=str(self.pc),
                        AGENTRUN_WORKSPACE=str(self.root),
                        AGENTRUN_DELEGATE_SKILLS_DIR=str(harness.ROOT / "common/skills"))
        self.path = self.live / ".agentrun-resources.json"
        self.mark = self.live / context.MARK
        self.data = snapshot()
        self.payload = {"hook_event_name": "PostToolUse"}

    def save(self, changes=None):
        inbox.write_json(self.path, dict(self.data, at=time.time()) | (changes or {}))

    def shell(self, agent, event, ident=None, command="echo private-argument"):
        script = "block_dangerous_command" if event == "PreToolUse" else "record_file_changes"
        if agent == "antigravity":
            call = dict(name="run_command", args={"CommandLine": command})
            if ident:
                call["id"] = ident
            return self.hook(agent, event, script, toolCall=call)
        body = dict(tool_name="Bash", tool_input={"command": command}, turn_id="first")
        if ident:
            body["tool_use_id"] = ident
        return self.hook(agent, event, script, **body)

    def check_shells(self, count):
        with patch.dict(os.environ, self.env):
            self.watch.check()
        row = resource_policy.load(self.root, resource_policy.ACTIVITY)
        self.assertEqual(row, dict(at=row["at"], foreground=count, processes=0, delegates=0))
        self.assertNotIn("private-argument", (self.root / resource_activity.SHELLS).read_text())

    def test_existing_watcher_counts_only_running_work_without_posting_mail(self):
        harness.Parent.process(self, "private-job")
        parent_wait.publish(self.live, harness.TASK, "running")
        parent_wait.publish(self.live, harness.DELEGATE, "queued")
        self.shell("codex", "PreToolUse", "first")
        with patch.dict(os.environ, self.env):
            self.watch.check()
        row = resource_policy.load(self.root, resource_policy.ACTIVITY)
        self.assertEqual(row, dict(at=row["at"], foreground=1, processes=1, delegates=1))
        self.assertFalse(inbox.pending(self.live))
        self.assertFalse((self.live / inbox.WAKE_REQUEST).exists())

    def test_unwritable_activity_mark_does_not_block_a_tool_or_hold_a_lease(self):
        (self.root / resource_activity.SHELLS).mkdir()
        for ident in ("one", "two", "three"):
            answer = self.shell("codex", "PreToolUse", ident)
            self.assertNotIn(answer.get("decision"), ("block", "deny"), answer)
            if ident == "two":
                self.hook("codex", "Stop", turn_id="first")
            else:
                self.shell("codex", "PostToolUse", ident)

    def test_status_checks_stay_available_during_a_writer_without_exempting_other_shells(self):
        with harness.shared_lease.gate(self.root, True):
            for agent, command in (("claude", "agent-resources"), ("codex", "agent-resources --json"),
                                   ("antigravity", "agent-delegate resources")):
                with self.subTest(agent=agent):
                    self.env["AGENTRUN_AGENT"] = agent
                    answer = self.shell(agent, "PreToolUse", "check", command)
                    self.assertNotIn(answer.get("decision"), ("block", "deny"), answer)
                    self.shell(agent, "PostToolUse", "check", command)
                    refused = self.shell(agent, "PreToolUse", "chain", command + " && pwd")
                    self.assertIn(refused.get("decision"), ("block", "deny"), refused)
                    self.check_shells(0)

    def test_all_cli_shells_clear_on_finish_and_stop_without_blocking_followup_tools(self):
        for role in ("worker", "orchestrator"):
            for agent in ("claude", "codex", "antigravity"):
                with self.subTest(role=role, agent=agent):
                    self.env.update(AGENTRUN_ROLE=role, AGENTRUN_AGENT=agent)
                    inbox.write_json(self.root / "session.json", {"agent": agent, "run_id": "one"})
                    for ident in ("complete", "missing-post", None):
                        answer = self.shell(agent, "PreToolUse", ident)
                        self.assertNotIn(answer.get("decision"), ("block", "deny"), answer)
                        self.check_shells(1)
                        if ident == "missing-post":
                            self.hook(agent, "Stop", turn_id="first")
                        else:
                            self.shell(agent, "PostToolUse", ident)
                        self.check_shells(0)
                    refused = self.shell(agent, "PreToolUse", "refused", "cat .env")
                    self.assertIn(refused.get("decision"), ("block", "deny"))
                    self.check_shells(0)

    def test_failure_and_interruption_clear_only_this_sessions_shells(self):
        for agent, event in (("claude", "PostToolUseFailure"), ("claude", "PermissionDenied"),
                             ("claude", "StopFailure"), ("codex", "Interrupt")):
            with self.subTest(agent=agent, event=event):
                self.env["AGENTRUN_AGENT"] = agent
                inbox.write_json(self.root / "session.json", {"agent": agent, "run_id": "one"})
                self.shell(agent, "PreToolUse", event)
                self.check_shells(1)
                if event in ("Interrupt", "StopFailure"):
                    self.hook(agent, event, turn_id="first")
                else:
                    self.shell(agent, event, event)
                self.check_shells(0)
        self.env["AGENTRUN_ROLE"] = "worker"
        with patch.dict(os.environ, self.env):
            resource_activity.mark(self.root, dict(session_id="other", tool_name="Bash", tool_use_id="2"), True)
        self.shell("codex", "PreToolUse", "own")
        self.check_shells(2)
        self.hook("codex", "Stop")
        self.check_shells(1)

    def test_every_cli_and_role_gets_first_context_and_restore_without_repeated_prompts(self):
        for role in ("worker", "orchestrator"):
            for agent in ("codex", "claude", "antigravity"):
                with self.subTest(role=role, agent=agent):
                    self.env.update(AGENTRUN_ROLE=role, AGENTRUN_AGENT=agent)
                    inbox.write_json(self.root / "session.json", {"agent": agent, "run_id": "one"})
                    self.mark.unlink(missing_ok=True)
                    self.save()
                    if agent == "antigravity":
                        def message(n, call=1):
                            return self.hook("antigravity", "PreInvocation", initialNumSteps=n,
                                             invocationNum=call, lastUserInput=SECRET)

                        answer = message(60, 5)
                        value = answer["injectSteps"][0]["systemMessage"]["systemMessage"]
                        self.assertNotIn(PREFIX, str(message(61)))
                        self.assertIn(PREFIX, str(message(2)))
                        self.assertNotIn(PREFIX, str(message(3)))
                        self.assertNotIn(PREFIX, str(self.hook(agent, "PreInvocation", initialNumSteps=1,
                                                              rootConversationId="other")))
                    else:
                        answer = self.hook(agent, "SessionStart", source="startup")
                        value = answer["hookSpecificOutput"]["additionalContext"]
                        for source in ("resume", "compact"):
                            self.assertIn(PREFIX, str(self.hook(agent, "SessionStart", source=source)))
                        self.assertNotIn(PREFIX, str(self.hook(agent, "SessionStart", agent_id="child")))
                        self.assertNotIn(PREFIX, str(self.hook(agent, "UserPromptSubmit", prompt=SECRET)))
                        self.assertNotIn(PREFIX, str(self.hook(agent, "PostToolUse")))
                    self.assertIn(PREFIX, value)
                    self.assertIn("you S3", value)
                    self.assertIn("S1 claude", value)
                    self.assertIn("S2 agy", value)
                    self.assertIn("procwatch start NAME --ram 8G --gpu auto -- COMMAND", value)
                    self.assertIn("Only on explicit user request", value)
                    self.assertIn("--ram-limit 8G", value)
                    self.assertIn("8 GiB reserved peak", value)
                    self.assertNotIn("S3 codex", value)
                    self.assertNotIn(SECRET, value + self.mark.read_text())
                    self.assertNotIn(self.data["ticket"], value + self.mark.read_text())
                    self.save(dict(pressure="low", memory_headroom=2 * GIB))
                    update = self.hook(agent, "PostToolUse", "update_run_status",
                                       tool_name="Bash", tool_input={"command": "pwd"})
                    if agent == "antigravity":
                        self.assertFalse(update)  # agy delivers context only on PreInvocation
                        update = message(4)
                    self.assertIn("Launch headroom 2 GiB (low)", str(update))
                    self.assertNotIn("decision", update)
                    self.assertNotIn("--ram-limit", str(update))
                    self.assertNotIn(PREFIX, str(self.hook(agent)))
                    self.assertFalse(inbox.pending(self.live))
                    self.assertFalse((self.live / inbox.WAKE_REQUEST).exists())

    def test_late_snapshot_after_launch_and_critical_pressure_on_shell_or_mcp(self):
        self.env["AGENTRUN_ROLE"] = "worker"
        self.env.pop("PROCWATCH_DIR")
        self.assertFalse(self.hook("claude", "SessionStart"))
        self.save()
        with patch.dict(os.environ, self.env):
            child = context.for_child(self.root)
        self.assertIn(PREFIX, child)
        self.assertNotIn("--ram-limit", child)
        self.assertNotIn(SECRET, child)
        self.assertFalse(self.mark.exists())
        first = self.hook("claude", "PostToolUse", "update_run_status", tool_name="Bash",
                          tool_input={"command": "pwd"})
        self.assertIn(PREFIX, str(first))
        self.assertNotIn("procwatch start", str(first))
        self.save(dict(pressure="critical", memory_headroom=0))
        inbox.put(self.live, "process", "Exited", process="test", exit_code=0)
        answer = self.hook("claude", "PostToolUse", tool_name="mcp__delegate__delegate_task")
        value = answer["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Launch headroom 0 GiB (critical)", value)
        self.assertIn("Light work", value)
        self.assertNotIn("--ram-limit", value)
        self.assertIn("test exit 0", value)
        self.assertIn("test exit 0", answer["systemMessage"])
        self.assertNotIn(PREFIX, answer["systemMessage"])
        self.assertNotIn("decision", answer)
        self.assertFalse(self.hook("claude", "PostToolUse"))
        self.save(dict(at=time.time() - 600))
        self.assertFalse(self.hook("claude", "SessionStart", source="compact"))
        self.save(dict(pressure="critical", memory_headroom=0))
        self.assertIn(PREFIX, str(self.hook("claude", "UserPromptSubmit")))
        self.assertFalse(self.hook("claude", "PostToolUse"))

    def test_unavailable_or_stale_data_never_hides_mail_or_enters_a_private_run(self):
        self.env["AGENTRUN_ROLE"] = "worker"
        for fields in (dict(at=time.time() - 600), dict(job="124"), dict(self="123"), dict(ticket="bad")):
            self.save(fields)
            self.assertFalse(self.hook("codex", "SessionStart"))
        self.path.write_text("{")
        inbox.put(self.live, "process", "Exited", process="test", exit_code=9)
        answer = self.hook("codex", "PostToolUse")
        self.assertIn("test exit 9", str(answer))
        self.assertNotIn(PREFIX, str(answer))
        self.save()
        self.env.pop("AGENTRUN_SHARED_JOB")
        self.assertFalse(self.hook("claude", "SessionStart"))
        self.assertFalse(self.mark.exists())

    def mock_snapshot(self):
        self.enterContext(patch.dict(os.environ, self.env))
        self.enterContext(patch.object(context.resource_client, "snapshot", return_value=self.data))
        timer = self.enterContext(patch.object(context, "time"))
        timer.time.return_value = 1000
        return timer

    def test_only_material_changes_inject_and_urgent_pressure_bypasses_cooldown(self):
        timer = self.mock_snapshot()

        def call():
            return context.reminder(self.root, self.payload)

        self.assertIn("GPU0 reserved S1", call())
        self.data.update(cpu_cores=43, memory_headroom=55 * GIB)
        self.data["gpus"][0]["utilization"] = 52
        timer.time.return_value += 300
        self.assertFalse(call())
        self.data["steps"]["1"]["processes"] = 0
        self.assertIn("no tracked commands", call())
        self.data["gpus"][1]["reserved_by"] = "2"
        self.assertFalse(call())
        timer.time.return_value += context.COOLDOWN
        self.assertIn("GPU1 reserved S2", call())
        self.data.update(pressure="critical", memory_headroom=GIB-1)
        self.assertIn("0.9 GiB (critical)", call())
        self.assertFalse(call())
        self.data.update(pressure="normal", memory_headroom=64 * GIB)
        self.assertIn("64 GiB (normal)", call())
        self.data.update(memory_headroom=128 * GIB)
        timer.time.return_value += context.COOLDOWN
        self.assertIn("128 GiB", call())
        self.data.update(cpu_cores=63)
        timer.time.return_value += context.COOLDOWN
        self.assertIn("63/64 cores", call())

    def test_large_jobs_are_bounded_and_a_busy_hook_never_holds_another_tool(self):
        self.mock_snapshot()
        self.data["steps"].update({str(n): self.data["steps"]["2"] for n in range(4, 513)})
        self.data["gpus"] = [dict(self.data["gpus"][1], index=n) for n in range(256)]
        with inbox.listener(self.live, context.LOCK) as locked:
            self.assertTrue(locked)
            self.assertFalse(context.reminder(self.root, self.payload))
        self.assertFalse(self.mark.exists())
        parent = context.reminder(self.root, self.payload)
        child = context.for_child(self.root)
        self.assertIn("S1 claude", parent)
        self.assertIn(" | +507", parent)
        self.assertIn(" | +509", child)
        self.assertIn(" | +252", parent)
        self.assertIn(" | +254", child)
        self.assertLess(len(parent), 1200)
        self.assertLess(len(child), 800)

    def test_child_does_not_consume_parent_hint_and_parallel_tools_only_inject_once(self):
        self.mock_snapshot()
        self.data["steps"]["1"]["agent"] = SECRET
        self.data["steps"][SECRET] = self.data["steps"]["1"]
        self.data["gpus"][0].update(steps=[SECRET], reserved_by=SECRET)
        self.data.update(memory_headroom=None, pressure=SECRET)
        child = context.for_child(self.root)
        self.assertIn("headroom ? GiB (unknown)", child)
        self.assertIn("assigned devices", child)
        self.assertNotIn("--gpu auto", child)
        self.assertNotIn(SECRET, child)
        self.assertFalse(self.mark.exists())
        with ThreadPoolExecutor(max_workers=6) as pool:
            items = list(pool.map(lambda _: context.reminder(self.root, self.payload), range(12)))
        hints = [message for message in items if message]
        self.assertEqual(len(hints), 1)
        self.assertNotIn(SECRET, hints[0] + self.mark.read_text())
        self.assertIn(PREFIX, context.for_child(self.root))
        with patch.object(context.resource_client, "snapshot", side_effect=OSError):
            self.assertEqual(context.for_child(self.root), "")
