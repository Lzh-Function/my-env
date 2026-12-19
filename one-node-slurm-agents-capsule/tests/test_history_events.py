"""Per-attempt coordinator decisions for new and existing histories."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_orchestrate as runtime
import test_parent_reviews as parents

# isort: split

import history_events
import history_orchestration
import task_report

TASK = "t-" + "c" * 20


def event(seq, attempt, status, phase="review", **extra):
    return dict(seq=seq, timestamp=1700000000 + seq, run_id="r1", task_id=TASK,
                phase=phase, attempt=attempt, status=status, **extra)


def enrich(task, events=()):
    # The collector has already validated the report and limited its public fields.
    attempts = []
    for raw in task["attempts"]:
        attempt = {k: raw[k] for k in ("phase", "revision", "error_kind") if k in raw}
        report = raw.get("report") or {}
        attempt.update({k: report[k] for k in ("verdict", "status", "findings", "questions", "checked_paths")
                        if k in report})
        history_events.coverage(raw, report, attempt, task.get("paths"))
        attempts.append(attempt)
    item = dict(status=task["status"], capability=task["route"]["capability"], attempts=attempts)
    if task.get("error_kind"):
        item["error_kind"] = task["error_kind"]
    return history_events.enrich(task, item, events)


class Snapshots(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.run = Path(directory.name)
        self.path = self.run / history_events.EVENTS
        self.warnings = set()

    def read(self):
        return history_events.snapshot(self.run, "r1", self.warnings)

    def store(self, *events):
        self.path.parent.mkdir(exist_ok=True)
        self.path.write_bytes(b"".join(json.dumps(e).encode() + b"\n" for e in events))

    def test_absent_is_normal_and_linked_or_oversized_events_are_never_imported(self):
        self.assertEqual(self.read(), {})
        self.path.parent.mkdir()
        self.assertEqual(self.read(), {})
        self.assertFalse(self.warnings)
        self.store(event(1, 1, "running", "work"))
        with patch.object(history_events, "LIMIT", self.path.stat().st_size - 1):
            self.assertEqual(self.read(), {})
        self.assertTrue(self.warnings)
        target = self.run / "elsewhere"
        self.path.rename(target)
        for link in (os.symlink, os.link):
            self.warnings.clear()
            link(target, self.path)
            self.assertEqual(self.read(), {})
            self.assertTrue(self.warnings)
            self.path.unlink()
        self.warnings.clear()
        self.path.parent.rename(self.run / "real")
        target.rename(self.run / "real/events.jsonl")
        self.path.parent.symlink_to(self.run / "real")
        self.assertEqual(self.read(), {})
        self.assertTrue(self.warnings)

    def test_payloads_duplicates_corrupt_and_foreign_lines_do_not_mask_good_events(self):
        first = event(1, 1, "reviewing", task="PRIVATE", paths=["PRIVATE"], message="PRIVATE")
        self.store(first, first, dict(first, seq=2, run_id="r2"), dict(first, seq=3, timestamp=float("nan")),
                   dict(first, seq=4, status="PRIVATE"), dict(first, seq=5, attempt=True),
                   dict(first, seq=6, status="PRIVATE" * 2000), [1], None,
                   event(7, 1, "changes_requested", operation="PRIVATE", error_kind="review_coverage"))
        with self.path.open("ab") as stream:
            stream.write(b'{"seq":8,')
        result = self.read()
        self.assertEqual([e["seq"] for e in result[TASK]], [1, 7])
        self.assertEqual(result[TASK][-1]["error_kind"], "review_coverage")
        self.assertTrue(self.warnings)
        self.assertNotIn("PRIVATE", str(result) + str(self.warnings))

    def test_legacy_cross_run_recheck_and_confirmation_keep_the_previous_decision(self):
        self.store(event(1, 0, "queued", "work"), event(2, 1, "running", "work"),
                   event(3, 1, "execution_done", "work"), event(4, 1, "review_queued"),
                   event(5, 2, "reviewing"), event(6, 2, "changes_requested", error_kind="review_coverage"))
        events = self.read()[TASK]
        self.store(*(dict(e, run_id="r2") for e in (event(7, 2, "review_queued"), event(8, 3, "reviewing"),
                                                   event(9, 3, "verified"), event(10, 3, "completed"))))
        events.extend(history_events.snapshot(self.run, "r2", self.warnings)[TASK])
        report = dict(status="done", verdict="approve")
        task = dict(status="completed", route={"capability": "implementation"}, paths=["new"],
                    attempts=[dict(phase="work", report={"status": "done"}),
                              dict(phase="review", before={"hashes": {"old": "PRIVATE"}},
                                   report=dict(report, checked_paths=["source/old"])),
                              dict(phase="review", report=dict(report, checked_paths=["new"]))])
        item = enrich(task, events)
        self.assertFalse(self.warnings)
        self.assertEqual(item["confirmed_run_id"], "r2")
        self.assertEqual(item["confirmed_at"], "2023-11-14T22:13:30+00:00")
        attempts = item["attempts"]
        self.assertEqual([a["run_id"] for a in attempts], ["r1", "r1", "r2"])
        self.assertEqual([a["operation"] for a in attempts], ["submit", "auto_review", "recheck"])
        self.assertEqual([a["round"] for a in attempts], [0, 1, 2])
        self.assertEqual([a["outcome"] for a in attempts], ["execution_done", "changes_requested", "verified"])
        self.assertEqual(attempts[1]["coverage"], {"missing": ["old"], "extra": ["source/old"]})
        self.assertNotIn("coverage", attempts[2])
        self.assertEqual(attempts[1]["started_at"], "2023-11-14T22:13:25+00:00")
        self.assertEqual(attempts[1]["ended_at"], "2023-11-14T22:13:26+00:00")
        self.assertNotIn("PRIVATE", str(item))
        self.assertEqual(history_events.counts([item]), dict(
            reviews=2, returned=1, review_coverage=1, unresolved_findings=0, incomplete=0, parent_reviews=0,
            rechecks=1, repairs=0, request_changes=0))
        task.update(status="stale", updated_at=1700000020)
        after = enrich(task, events + [event(11, 3, "stale", error_kind="inputs_changed")])
        self.assertNotIn("confirmed_at", after)
        self.assertNotIn("confirmed_run_id", after)
        self.assertEqual(after["attempts"][-1]["outcome"], "verified")

    def test_repair_and_incomplete_are_distinct_even_without_an_event_file(self):
        task = dict(status="blocked", route={"capability": "implementation"},
                    attempts=[dict(phase="work"),
                              dict(phase="review", report=dict(status="done", verdict="request_changes")),
                              dict(phase="work"), dict(phase="review", error_kind="review_limit",
                                                       report=dict(status="done", verdict="incomplete"))])
        item = enrich(task)
        self.assertEqual(item["attempts"][2]["operation"], "repair")
        self.assertEqual(item["attempts"][3]["outcome"], "blocked")
        self.assertEqual(history_events.counts([item]), dict(
            reviews=2, returned=2, review_coverage=0, unresolved_findings=1, incomplete=1, parent_reviews=0,
            rechecks=0, repairs=1, request_changes=1))

    def test_crash_recovery_does_not_claim_the_earlier_process_finished_in_the_new_run(self):
        task = dict(status="unknown", route={"capability": "investigation"},
                    attempts=[dict(phase="work", run_id="r1")])
        events = [event(1, 1, "running", "work"),
                  dict(event(2, 1, "unknown", "work", error_kind="service_interrupted"), run_id="r2")]
        attempt = enrich(task, events)["attempts"][0]
        self.assertEqual((attempt["run_id"], attempt["outcome"], attempt["error_kind"]),
                         ("r1", "unknown", "service_interrupted"))
        self.assertNotIn("ended_at", attempt)

    def test_later_failed_confirmation_is_not_a_provider_failure_with_a_missing_old_journal(self):
        raw = dict(phase="review", run_id="r1", report={"status": "done", "verdict": "approve"})
        task = dict(status="stale", updated_run_id="r2", error_kind="inputs_changed",
                    route={"capability": "code_review"}, attempts=[raw])
        stale = dict(event(3, 1, "stale", error_kind="inputs_changed"), run_id="r2")
        for events in ([], [stale], [dict(stale, operation="confirm")]):
            item = enrich(task, events)
            self.assertEqual(item["error_kind"], "inputs_changed")
            attempt = item["attempts"][0]
            self.assertNotIn("error_kind", attempt)
            self.assertNotIn("ended_at", attempt)
            self.assertNotIn("confirmed_at", item)
        raw["outcome"] = "verified"
        self.assertEqual(enrich(task, [stale])["attempts"][0]["outcome"], "verified")

    def test_legacy_parent_code_review_in_work_phase_still_counts_as_an_audit(self):
        task = dict(status="changes_requested", parent_revision="a" * 32, route={"capability": "code_review"},
                    attempts=[dict(phase="work", report=dict(status="done", verdict="approve", findings=["Defect"]))])
        item = enrich(task)
        self.assertEqual(item["attempts"][0]["operation"], "parent_review")
        self.assertEqual(item["attempts"][0]["review_issue"], "unresolved_findings")
        self.assertEqual(history_events.counts([item])["parent_reviews"], 1)

    def test_returned_counts_each_failed_gate_once_even_for_an_approval(self):
        rejected = dict(phase="review", status="done", outcome="changes_requested")
        attempts = [
            dict(rejected, verdict="request_changes", findings=["Defect"]),
            dict(rejected, verdict="approve", findings=["Unresolved"], coverage={"missing": ["file"]}),
            dict(rejected, verdict="approve", coverage={"missing": ["file"]}),
            dict(rejected, verdict="incomplete"),
            dict(phase="review", status="done", outcome="verified", verdict="approve"),
        ]
        counts = history_events.counts([dict(capability="implementation", attempts=attempts)])
        self.assertEqual((counts["reviews"], counts["returned"], counts["request_changes"]), (5, 4, 1))

    def test_coverage_is_exact_and_bounded_before_display_normalization(self):
        item = {}
        report = {"checked_paths": ["a b"] + [f"other-{idx}" for idx in range(100)]}
        history_events.coverage({"before": {"hashes": {"a  b": "PRIVATE"}}}, report, item, ["a b"])
        self.assertEqual(item["coverage"]["missing"], ["a  b"])
        self.assertIn("a b", item["coverage"]["extra"])
        self.assertEqual(item["coverage"]["extra_count"], 101)
        self.assertEqual(len(item["coverage"]["extra"]), 64)

    def test_verified_external_legacy_report_wins_over_the_truncated_preview(self):
        store = self.run / "reviewers"
        store.mkdir()
        route = dict(agent="codex", model="test", capability="code_review")
        task = dict(status="changes_requested", route=route, task_id=TASK, run_id="r1", plan_id="demo",
                    created_at=1700000000, paths=["README.md"], depends_on=[])
        for questions, findings, expected in (([], [], "review_coverage"), (["Why?"], [], "unresolved_findings"),
                                               ([], ["Defect"], "unresolved_findings")):
            report = dict(status="done", verdict="approve", summary="s" * 40000, findings=findings,
                          questions=questions, checked_paths=["source/README.md"])
            ref = task_report.store_large(store, report, 1)
            preview = task_report.preview(report)
            # A legacy preview may be incomplete or stale. The verified report has priority.
            preview.update(questions=[], findings=[])
            task["attempts"] = [dict(phase="review", route=route, report=preview, report_ref=ref,
                                     before={"hashes": {"README.md": "PRIVATE"}})]
            item = history_orchestration.task_summary(TASK, task, self.run, None, self.warnings, [])
            self.assertFalse(self.warnings)
            self.assertEqual(item["attempts"][0]["review_issue"], expected)
            self.assertEqual(item["attempts"][0]["coverage"], {"missing": ["README.md"], "extra": ["source/README.md"]})
            self.assertNotIn("PRIVATE", str(item))


class Recorded(runtime.Configured):
    parent = parents.ParentReviews.parent

    def saved(self, key):
        task = json.loads(self.s.coordinator.path.read_bytes())["tasks"][key]
        warnings = set()
        events = history_events.snapshot(self.runs, self.s.run_id, warnings)[key]
        self.assertFalse(warnings)
        self.assertNotIn("README.md", str(events))
        self.assertNotIn("mode=write", str(events))
        return task, events

    def test_recheck_preserves_an_approval_rejected_for_the_wrong_scope(self):
        key = self.submit("coverage", capability="implementation", task="mode=write scope-mismatch")["task_id"]
        self.assertEqual(self.wait(key)["status"], "changes_requested")
        self.control(key, "recheck", "check again using workspace-relative paths")
        self.assertEqual(self.wait(key)["status"], "verified")
        self.control(key, "confirm")
        task, events = self.saved(key)
        self.assertEqual([a["operation"] for a in task["attempts"]], ["submit", "auto_review", "recheck"])
        self.assertEqual([a["round"] for a in task["attempts"]], [0, 1, 2])
        self.assertEqual([a["operation"] for a in events if a["status"] == "reviewing"], ["auto_review", "recheck"])
        self.assertEqual(events[-1]["operation"], "confirm")
        # A later run may lack access to earlier event files.
        item = enrich(task)
        self.assertEqual(item["confirmed_run_id"], self.s.run_id)
        self.assertEqual(item["confirmed_at"], enrich(task, events)["confirmed_at"])
        review = item["attempts"][1]
        self.assertEqual(review["verdict"], "approve")
        self.assertEqual(review["outcome"], "changes_requested")
        self.assertEqual(review["error_kind"], "review_coverage")
        self.assertEqual(review["coverage"], {"missing": ["README.md"], "extra": ["source/README.md"]})
        self.assertEqual(history_events.counts([item])["rechecks"], 1)

    def test_large_report_repair_and_review_limit_keep_their_underlying_cause(self):
        self.policy["execution"]["max_review_rounds"] = 2
        self.update()
        key = self.submit("repair", capability="implementation", task="mode=write finding long-review")["task_id"]
        self.assertEqual(self.wait(key)["status"], "changes_requested")
        self.control(key, "repair", "mode=write")
        self.assertEqual(self.wait(key)["status"], "blocked")
        task, events = self.saved(key)
        self.assertEqual([a["operation"] for a in task["attempts"]],
                         ["submit", "auto_review", "repair", "auto_review"])
        final = task["attempts"][-1]
        self.assertTrue(final["report"]["truncated"])
        self.assertEqual(final["report_ref"]["report_attempt"], 4)
        self.assertEqual(final["error_kind"], "review_limit")
        self.assertEqual(final["review_issue"], "unresolved_findings")
        counts = history_events.counts([enrich(task, events)])
        self.assertEqual((counts["repairs"], counts["unresolved_findings"], counts["request_changes"]), (1, 2, 2))

    def test_parent_audit_is_distinct_from_a_standalone_code_review(self):
        revision = parents.ParentReviews.edit(self)
        key = parents.ParentReviews.audit(self)
        self.assertEqual(self.wait(key)["status"], "verified")
        updated = parents.ParentReviews.edit(self, size=1)
        self.assertNotEqual(updated, revision)
        self.assertEqual(self.control(key, "confirm")["status"], "stale")
        self.control(key, "recheck")
        self.assertEqual(self.wait(key)["status"], "verified")
        self.control(key, "confirm")
        task, events = self.saved(key)
        item = enrich(task, events)
        self.assertTrue(item["parent_review"])
        self.assertEqual([a["parent_revision"] for a in item["attempts"]], [revision, updated])
        self.assertNotIn(revision, str(events))
        self.assertEqual(item["attempts"][0]["operation"], "parent_review")
        self.assertEqual(history_events.counts([item])["parent_reviews"], 2)
        ordinary = self.submit("ordinary", capability="code_review")["task_id"]
        self.wait(ordinary)
        other = enrich(*self.saved(ordinary))
        self.assertEqual(history_events.counts([item, other])["reviews"], 3)
        self.assertEqual(history_events.counts([item, other])["parent_reviews"], 2)

    def test_rate_limit_and_replan_do_not_erase_the_previous_attempt(self):
        self.policy["execution"]["max_retries"] = 0
        self.policy["rules"][-1]["on_rate_limit"] = "writer"
        self.update()
        key = self.submit("quota", task="rate-probe")["task_id"]
        self.assertEqual(self.wait(key)["status"], "verified")
        self.control(key, "confirm")
        (self.workspace / "README.md").write_text("new evidence\n")
        self.s.call("task_control", dict(task_id=key, operation="replan", message="Private replan note",
                                         task="investigate"))
        self.assertEqual(self.wait(key)["status"], "verified")
        task, events = self.saved(key)
        self.assertEqual(task["revisions"][0]["run_id"], self.s.run_id)
        self.assertEqual([a["operation"] for a in task["attempts"]], ["submit", "fallback", "replan"])
        self.assertEqual([a["outcome"] for a in task["attempts"]], ["failed", "verified", "verified"])
        self.assertEqual(task["attempts"][0]["error_kind"], "rate_limit")
        self.assertEqual([e["revision"] for e in events if e["status"] == "running"], [0, 0, 1])
        self.assertNotIn("confirmed_run_id", enrich(task, events))
        self.assertNotIn("Private replan note", str(enrich(task, events)))

    def test_reply_and_explicit_scope_are_separate_from_retries(self):
        key = self.submit("clarify", task="mode=needs-input", capability="implementation", paths=[])["task_id"]
        self.assertEqual(self.wait(key)["status"], "needs_input")
        self.control(key, "reply", "mode=write")
        self.assertEqual(self.wait(key)["status"], "needs_scope")
        self.s.call("task_control", dict(task_id=key, operation="scope", paths=["README.md"], message="Audit scope"))
        self.assertEqual(self.wait(key)["status"], "verified")
        task, events = self.saved(key)
        item = enrich(task, events)
        self.assertEqual([a["operation"] for a in item["attempts"]], ["submit", "reply", "scope"])
        self.assertEqual([a["outcome"] for a in item["attempts"]], ["needs_input", "needs_scope", "verified"])
        self.assertEqual(item["attempts"][1]["error_kind"], "missing_scope")
