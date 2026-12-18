"""Real Codex hook sequences. No contact with an external model or real session storage."""

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

RUNTIME = Path(__file__).resolve().parents[1] / "runtime/agentrun"
sys.path.insert(0, str(RUNTIME))
import shared_lease as lease


class ParentLeases(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.run = root / "run"
        self.run.mkdir()
        codex = root / ".codex"
        self.transcript = codex / "sessions/2026/12/17/rollout-time-test-session.jsonl"
        self.transcript.parent.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(codex)))
        self.outer = {"tool_name": "Bash", "tool_use_id": "call_a", "session_id": "test-session",
                      "turn_id": "turn-1", "cwd": "/workspace", "transcript_path": str(self.transcript),
                      "hook_event_name": "PreToolUse",
                      "tool_input": {"command": "cd sub &&\napply_patch <<'EOF'\n" + self.body + "\nEOF"}}
        self.inner = dict(self.outer, tool_name="apply_patch", parent_tool_use_id="call_a", tool_use_id="inner-id",
                          tool_input={"command": self.body}, cwd="/workspace/sub", workspace_cwd="/workspace")
        self.next = dict(self.outer, tool_use_id="call_b", tool_input={"command": "echo yes"})

    body = "*** Begin Patch\n*** Add File: a.py\n+private data\n*** End Patch"

    def state(self):
        return lease.parent_state(self.run)

    def pre(self, event):
        lease.parent_hook(event, True, self.run)

    def post(self, event):
        lease.parent_hook(dict(event, hook_event_name="PostToolUse"), False, self.run)

    def receipt(self, call="call_a", turn="turn-1", output="apply_patch verification failed: file missing",
                kind="function_call_output"):
        return json.dumps({"type": "response_item", "payload": {
            "type": kind, "output": output, "call_id": call,
            "internal_chat_message_metadata_passthrough": {"turn_id": turn}}}) + "\n"

    def test_nested_patch_transfers_exclusive_lease_without_claiming_a_shell_probe(self):
        self.pre(self.outer)
        first = self.state()["active"]
        for field in ("session_id", "turn_id", "parent_tool_use_id"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "no matching Post"):
                self.pre(dict(self.inner, **{field: "wrong"}))
        self.assertEqual(self.state()["active"], first)
        self.pre(self.inner)
        self.assertNotEqual(self.state()["active"], first)
        self.assertNotIn("private data", json.dumps(self.state()))
        for unrelated in (self.next, self.inner, dict(self.inner, tool_use_id="duplicate")):
            with self.assertRaisesRegex(ValueError, "no matching Post"):
                self.pre(unrelated)
        self.post(self.outer)
        self.assertTrue(self.state()["active"])
        self.post(self.inner)
        self.assertEqual(self.state(), {})
        self.pre(self.next)
        self.post(self.next)
        self.assertEqual(self.state(), {"ready": True})

    def test_multiline_evidence_control_does_not_lock_out_its_own_snapshot(self):
        command = ("agent-delegate task-control t-123 reply --message '図と値を確認' \\\n"
                   "  --evidence plots/records.csv \\\n\t--evidence 'plots/fig_*.png'")
        for argv in (command, ["bash", "-lc", command],
                     "agent-delegate task-control t-123 reply --message 図とCSV。 --evidence='plots/fig_*.png'"):
            tool = dict(self.next, tool_input={"command": argv})
            self.pre(tool)
            with lease.parent_read(self.run, service=True):
                self.assertFalse(self.state().get("active"))
            self.post(tool)
        for suffix in ("; echo x", " >>log", " | tee log", "\npwd", " $(pwd)", " && true", " &"):
            with self.subTest(suffix=suffix):
                tool = dict(self.next, tool_input={"command": command + suffix})
                self.pre(tool)
                self.assertTrue(self.state().get("active"))
                self.post(tool)

    def test_rejection_without_post_releases_before_next_tool_or_delegation(self):
        for inner, command in ((False, "echo success"), (True, "agent-delegate task --task 'hello'")):
            with self.subTest(inner=inner, command=command):
                self.transcript.unlink(missing_ok=True)
                self.pre(self.outer)
                if inner:
                    self.pre(self.inner)
                self.transcript.write_text("x"*100000 + "\n" + self.receipt())
                followup = dict(self.next, tool_input={"command": command})
                self.pre(followup)
                if inner:
                    self.assertEqual(self.state(), {"ready": True})
                    with lease.child_lease(self.run, True, threading.Event(), timeout=0):
                        pass
                self.post(followup)
                self.assertEqual(self.state(), {"ready": True})

    def test_direct_patch_rejection_can_retire_on_next_mcp_hook(self):
        self.pre(dict(self.inner, tool_use_id="direct", parent_tool_use_id=None))
        with self.assertRaisesRegex(ValueError, "no matching Post"):
            self.pre(dict(self.inner, parent_tool_use_id="direct"))
        self.transcript.write_text(self.receipt(call="direct", kind="custom_tool_call_output",
                                                output="patch rejected: empty patch"))
        lease.recover_rejected_patch(dict(self.next, tool_name="mcp__delegate__delegate_policy"), self.run)
        self.assertFalse(self.state())

    def test_untrusted_or_mismatched_receipts_and_time_never_release(self):
        self.pre(self.outer)
        expected = self.state()
        for receipt in (self.receipt(call="wrong"), self.receipt(turn="wrong"), self.receipt(kind="message"),
                        self.receipt(output="Running\napply_patch verification failed: pending"), "not-json",
                        self.receipt() + self.receipt(kind="function_call"),
                        self.receipt() + ("x"*65536 + "\n")):
            self.transcript.write_text(receipt)
            with self.assertRaisesRegex(ValueError, "no matching Post"):
                self.pre(self.next)
            self.assertEqual(self.state(), expected)
        outside = self.run / self.transcript.name
        outside.write_text(self.receipt())
        self.transcript.unlink()
        self.transcript.symlink_to(outside)
        for followup in (self.next, dict(self.next, transcript_path=str(outside))):
            with self.assertRaisesRegex(ValueError, "no matching Post"):
                self.pre(followup)
        self.transcript.unlink()
        self.transcript.hardlink_to(outside)
        with self.assertRaisesRegex(ValueError, "no matching Post"):
            self.pre(self.next)
        self.transcript.unlink()
        self.transcript.write_text(self.receipt())
        for field in ("session_id", "turn_id", "agent_id"):
            with self.assertRaisesRegex(ValueError, "no matching Post"):
                self.pre(dict(self.next, **{field: "other"}))
        lease.end_parent_turn(dict(self.outer, hook_event_name="Stop"), self.run)
        self.assertFalse(self.state())

    def test_no_patch_recovery_for_arbitrary_bash(self):
        self.pre(dict(self.outer, tool_input={"command": "python3 run.py"}))
        self.transcript.write_text(self.receipt())
        with self.assertRaisesRegex(ValueError, "no matching Post"):
            self.pre(self.inner)
        with self.assertRaisesRegex(ValueError, "no matching Post"):
            self.pre(self.next)

    def test_argv_wrappers_and_control_commands(self):
        probe = dict(self.next, tool_input={"command": ["/bin/bash", "-lc", lease.PROBE]})
        self.pre(probe)
        self.post(probe)
        self.assertTrue(lease.hooks_ready(self.run))
        self.pre(self.next)
        for command in (["bash", "-lc", "agent-delegate wait-any --timeout 300"],
                        ["agent-delegate", "parent", "--reason", "requested fix"]):
            self.pre(dict(self.outer, tool_input={"command": command}))
        for command in (["python", "-c", "agent-delegate wait-any"], ["bash", "-lc", "agent-delegate list > f"],
                        ["bash", "-lc", "agent-delegate task-status; touch f"], ["echo", "agent-delegate plan"]):
            with self.assertRaisesRegex(ValueError, "no matching Post"):
                self.pre(dict(self.outer, tool_input={"command": command}))
        self.post(self.next)
