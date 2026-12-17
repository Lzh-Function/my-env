"""An independent parent review is scoped to captured evidence and one generation of direct edits."""

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime/agentrun"))

import parent_policy
import shared_lease
from test_orchestrate import Configured


class ParentReviews(Configured):
    def parent(self, **params):
        return self.s.call("parent", params)

    def edit(self, name="README.md", size=5000):
        payload = {"tool_name": "Write", "tool_input": {"file_path": name, "content": "x" * size}}
        with patch.dict(os.environ, AGENTRUN_WORKSPACE=str(self.workspace)):
            parent_policy.after(self.runs, payload, store=self.s.store, policy=self.s.coordinator.policy())
        return self.parent()["revision"]

    def audit(self, name="audit", **kw):
        return self.submit(name, **({"capability": "code_review", "parent_review": True} | kw))["task_id"]

    def test_direct_exception_never_waives_evidence_or_approval(self):
        self.assertEqual(self.s.call("policy", {})["orchestration"]["enforcement"], "balanced")
        with shared_lease.gate(self.runs, True):
            self.assertTrue(self.parent(reason="The user explicitly assigned the integration.")["direct"])
        rev = self.edit()
        self.assertTrue(self.parent()["review_due"])
        ordinary = self.submit("routine", capability="code_review")["task_id"]
        self.assertEqual(self.wait(ordinary)["phase"], "work")
        self.control(ordinary, "confirm")
        self.assertTrue(self.parent()["review_due"])
        key = self.audit()
        self.assertEqual(self.audit(), key)
        result = self.wait(key)
        self.assertEqual((result["phase"], result["parent_revision"], result["status"]),
                         ("review", rev, "verified"), str(result.get("error")))
        self.assertEqual(result["original"], {"uncaptured": ["README.md"], "hashes": {}})
        self.assertTrue(self.parent()["review_due"])
        self.assertEqual(self.parent()["delegations"], 2)
        self.assertEqual(self.control(key, "confirm")["status"], "completed")
        self.assertFalse(self.parent()["review_due"])
        self.assertFalse((self.s.store / "orchestration/blobs").exists())

    def test_discovery_burst_suggests_investigation_once_without_blocking_or_copying(self):
        notes = []
        for i in range(18):
            answer = self.s.call("search", {"query": f"private-search-{i}"})
            self.assertEqual(answer["matches"], [])
            if "orchestration_hint" in answer:
                notes.append(i)
        self.assertEqual(notes, [11])
        self.assertEqual(self.s.call("read", {"path": "README.md"})["content"], "hello\n")
        self.assertNotIn("private-search", (self.s.store / parent_policy.STATE).read_text())
        self.assertFalse(self.parent()["review_due"])
        self.assertFalse(self.s.coordinator.tasks)
        self.assertFalse((self.s.store / "orchestration/blobs").exists())

    def test_same_bytes_new_generation_and_live_changes_both_invalidate_approval(self):
        for n in range(2):
            before = self.edit()
            key = self.audit("audit-" + str(n))
            self.assertEqual(self.wait(key)["status"], "verified")
            if n:
                (self.workspace / "README.md").write_text("changed without hook")
            else:
                self.assertNotEqual(self.edit(size=1), before)
            self.assertEqual(self.control(key, "confirm")["status"], "stale")
            self.assertTrue(self.parent()["review_due"])
            self.control(key, "recheck", "Check updated files")
            self.assertEqual(self.wait(key)["status"], "verified")
            self.control(key, "confirm", "Current evidence verified")
            self.assertFalse(self.parent()["review_due"])

    def test_rejected_review_cannot_turn_into_work_or_replay_edits(self):
        self.edit()
        key = self.audit(task="mode=write finding")
        answer = self.wait(key)
        self.assertEqual(answer["status"], "changes_requested")
        self.assertEqual(answer["next_action"], "recheck")
        for op in ("confirm", "repair", "replan"):
            with self.assertRaises(ValueError):
                self.control(key, op)
        self.edit(size=5)
        self.control(key, "recheck", "fixed")
        self.assertEqual(self.wait(key)["status"], "verified")
        self.control(key, "confirm")
        self.assertFalse(self.parent()["review_due"])

    def test_only_the_union_of_current_approved_files_counts(self):
        self.edit()
        self.edit("notes.txt")
        key = self.audit()
        self.assertEqual(self.wait(key)["status"], "verified")
        self.control(key, "confirm")
        self.assertTrue(self.parent()["review_due"])
        (self.workspace / "README.md").write_text("newer")
        second = self.audit("second", paths=["notes.txt"])
        self.assertEqual(self.wait(second)["status"], "verified")
        self.control(second, "confirm")
        self.assertTrue(self.parent()["review_due"])
        self.control(key, "recheck")
        self.assertEqual(self.wait(key)["status"], "verified")
        self.control(key, "confirm", "checked current version")
        self.assertFalse(self.parent()["review_due"])

    def test_old_approval_never_hides_new_findings_even_when_another_file_passes(self):
        self.edit()
        self.edit("notes.txt")
        original = self.audit()
        self.assertEqual(self.wait(original)["status"], "verified")
        self.control(original, "confirm")
        second = self.audit("second", task="mode=write finding")
        self.assertEqual(self.wait(second)["status"], "changes_requested")
        other = self.audit("other", paths=["notes.txt"])
        self.assertEqual(self.wait(other)["status"], "verified")
        self.control(other, "confirm")
        self.assertTrue(self.parent()["review_due"])
        self.control(second, "recheck", "fixed")
        self.assertEqual(self.wait(second)["status"], "verified")
        self.control(second, "confirm")
        self.assertFalse(self.parent()["review_due"])

    def test_reject_unrelated_targets_unknown_exclusions_and_optional_reviews(self):
        with self.assertRaisesRegex(ValueError, "No outstanding"):
            self.audit()
        self.edit()
        self.edit("notes.txt")
        for attrs in ({"capability": "implementation"}, {"required": False}, {"parallel": True},
                      {"paths": []}, {"paths": ["missing"]}, {"paths": [".env"]},
                      {"exclusions": {"README.md": "skip"}}, {"exclusions": {"notes.txt": ""}},
                      {"exclusions": {"unknown": "skip"}}, {"parent_review": "true"},
                      {"parent_review": False, "exclusions": {}}):
            with self.subTest(args=attrs), self.assertRaises(ValueError):
                self.audit(**attrs)
        self.assertFalse(self.parent()["reviews"])
        key = self.audit(exclusions={"notes.txt": "Local generated artifact, inspected separately."})
        self.assertEqual(self.wait(key)["status"], "verified")
        self.control(key, "confirm")
        self.assertFalse(self.parent()["review_due"])

    def test_corrupt_parent_metadata_does_not_quarantine_workspace(self):
        self.edit()
        (self.s.store / parent_policy.STATE).write_text("{")
        with self.assertRaises(ValueError):
            self.parent()
        key = self.submit("regular")["task_id"]
        self.assertEqual(self.wait(key)["status"], "verified")
        self.assertFalse(self.s.call("policy", {})["quarantined"])

    def test_recovery_after_interrupted_audit_rechecks_without_replaying(self):
        self.edit()
        key = self.audit()
        self.assertEqual(self.wait(key)["status"], "verified")
        node = self.s.coordinator.get(key)
        with self.s.coordinator.pool.lock:
            self.s.coordinator.transition(node, "unknown", "service_interrupted")
        result = self.wait(key)
        self.assertIn("recheck", result["recovery"])
        self.assertEqual(result["next_action"], "recheck")
        self.control(key, "recheck")
        result = self.wait(key)
        self.assertEqual([a["phase"] for a in result["attempts"]], ["review", "review"])
        self.control(key, "confirm")
        self.assertFalse(self.parent()["review_due"])

    def test_explicit_ignored_only_artifact_scope_never_dispatches_or_reads_files(self):
        (self.workspace / ".gitignore").write_text("generated.bin\n")
        (self.workspace / "generated.bin").write_bytes(b"private")
        self.edit("generated.bin")
        with self.assertRaises(ValueError):
            self.parent(exclusions={"generated.bin": ""})
        discarded = self.parent(exclusions={"generated.bin": "Training output only"})
        self.assertEqual(discarded["excluded_artifacts"], ["generated.bin"])
        self.assertFalse(discarded["review_due"])
        self.assertNotIn("private", json.dumps(discarded))
        self.assertFalse(self.s.coordinator.tasks)
        self.edit()
        with self.assertRaisesRegex(ValueError, "reviewable edit"):
            self.parent(exclusions={"README.md": "This is not an ignored file."})
        self.assertTrue(self.parent()["review_due"])

    def test_new_revision_requires_new_justification_and_overlap_is_refused(self):
        self.edit()
        self.edit("notes.txt")
        key = self.audit(exclusions={"notes.txt": "generated notes"})
        self.assertEqual(self.wait(key)["status"], "verified")
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            self.audit("duplicate")
        self.edit("notes.txt")
        self.control(key, "recheck")
        self.assertEqual(self.wait(key)["parent_exclusions"], {})
        self.control(key, "confirm")
        self.assertTrue(self.parent()["review_due"])
        other = self.audit("notes", paths=["notes.txt"])
        self.assertEqual(self.wait(other)["status"], "verified")
        self.control(other, "confirm")
        self.assertFalse(self.parent()["review_due"])

    def test_implicit_keys_distinguish_new_edits_and_confirmation_after_recheck(self):
        self.edit()
        args = {"capability": "code_review", "parent_review": True, "paths": ["README.md"], "task": "Review"}
        key = self.s.call("task", args)["task_id"]
        self.assertEqual(self.wait(key)["status"], "verified")
        self.assertTrue(self.s.call("task", args)["repeated"])
        self.edit()
        self.assertEqual(self.control(key, "confirm")["status"], "stale")
        self.control(key, "recheck")
        self.s.call("task_wait", {"task_ids": [key], "timeout": 15})
        with self.assertRaisesRegex(ValueError, "task-result"):
            self.control(key, "confirm")
        self.assertTrue(self.parent()["review_due"])
        self.assertEqual(self.wait(key)["status"], "verified")
        with patch.object(parent_policy, "reviewed", side_effect=OSError("busy")):
            self.assertEqual(self.control(key, "confirm")["status"], "completed")
        self.assertTrue(self.parent()["review_due"])
        self.assertTrue(self.control(key, "confirm")["repeated"])
        self.assertFalse(self.parent()["review_due"])
        self.edit()
        second = self.s.call("task", args)["task_id"]
        self.assertNotEqual(second, key)
        self.assertEqual(self.wait(second)["status"], "verified")
        self.control(second, "confirm")
        self.assertFalse(self.parent()["review_due"])

    def test_real_cli_and_mcp_parent_share_state(self):
        try:
            import delegate_mcp
        except ImportError:
            self.skipTest("Needs mcp")
        import test_delegate_service as fixtures
        self.s.close()
        self.short_socket_dir = fixtures.Transport.short_socket_dir.__get__(self)
        fixtures.Transport.serve(self, orchestrator=True, routing=str(self.path))
        cli = fixtures.Transport.cli.__get__(self)
        self.edit()
        self.assertTrue(json.loads(cli("parent", "--reason", "Integration only").stdout)["direct"])
        with patch.object(delegate_mcp.client, "RUNTIME", self.socket_dir):
            self.assertTrue(delegate_mcp.delegate_parent()["direct"])
            key = json.loads(cli("task", "--task", "Check implementation", "--capability", "code_review",
                                 "--parent-review", "--path", "README.md").stdout)["task_id"]
            self.assertEqual(delegate_mcp.delegate_parent()["reviews"][0]["task_id"], key)
            self.assertEqual(delegate_mcp.delegate_task("Check implementation", "code_review",
                                                       ["README.md"], parent_review=True)["task_id"], key)


if __name__ == "__main__":
    unittest.main()
