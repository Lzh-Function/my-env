"""Report projections in the private archive, with no container or provider imports."""

import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch

import test_history_delegation as base
import test_history_orchestration as orchestration

# isort: split

import history
import history_context
import history_orchestration
import history_reports as reports
import safe_files


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def external(store, report, number=1):
    """Write the coordinator's content-addressed file and return its limited preview."""
    raw = report if isinstance(report, bytes) else encoded(report)
    sha = hashlib.sha256(raw).hexdigest()
    path = store / "reviewers/orchestration/reports" / sha
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    ref = {"sha256": sha, "bytes": len(raw), "report_attempt": number}
    return path, {"report_ref": ref, "report": {"status": "done", "summary": "Preview", "truncated": True}}


class ReportTests(base.Base):
    def setUp(self):
        super().setUp()
        self.initialize()
        self.target = self.root / "archive"
        self.target.mkdir()

    def collect(self, attempt, number=1):
        warnings, item = set(), {}
        public = reports.collect(attempt, number, self.store, self.target, warnings, item)
        self.assertEqual(bool(warnings), bool(item.get("report_unavailable") or item.get("report_recovered")))
        return public, item

    def test_largest_stored_report_keeps_last_finding_without_raw_payload(self):
        report = {
            "status": "done", "summary": "詳細\n", "verdict": "request_changes",
            "questions": ["なぜ？"], "artifacts": ["doc.tex"], "checked_paths": ["lib.py"],
            "findings": [f"issue-{i}" for i in range(12)] + ["最後の検証項目"],
            "edits": [{"content": "PRIVATE"}], "notes": "PRIVATE", "assignment": "PRIVATE",
            "access_token": "PRIVATE", "commands_run": ["PRIVATE"], "target_id": "PRIVATE",
        }
        report["summary"] += "a" * (reports.LIMIT - len(encoded(report)))
        path, attempt = external(self.store, report)
        self.assertEqual(path.stat().st_size, reports.LIMIT)
        public, item = self.collect(attempt)
        self.assertTrue(item["truncated"])
        ref = item["report_ref"]
        self.assertNotEqual(ref["sha256"], attempt["report_ref"]["sha256"])
        archive = self.target / ref["path"]
        self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
        self.assertEqual(archive.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(archive.stat().st_size, ref["bytes"])
        self.assertTrue(b"PRIVATE" not in archive.read_bytes())
        self.assertEqual(public["summary"], report["summary"])
        path.unlink()
        self.assertEqual(reports.read(self.target, ref), public)
        self.assertEqual(public["findings"], report["findings"])
        self.assertEqual(public["checked_paths"], ["lib.py"])
        tasks = [{"task_id": "abc", "attempts": [item]}]
        self.assertTrue(reports.matches(tasks, self.target, ["Issue-11", "最後の検証項目", "LIB.PY", "なぜ？"]))

    def test_inline_limits_and_diagnostic_mode(self):
        self.assertEqual(self.collect({}), (None, {}))
        small = {"status": "done", "summary": "a" * 2000, "findings": ["x" * 512]}
        public, item = self.collect({"report": {**small, "notes": "excluded"}})
        self.assertEqual((public, item), (small, {}))
        self.assertEqual(list(self.target.iterdir()), [])
        for fields in ({"summary": "a" * 2001}, {"questions": ["x"] * 51}, {"artifacts": ["x" * 513]},
                       {"checked_paths": ["x"] * 257}, {"findings": ["x"] * 51}):
            full = {**small, **fields}
            attempt = {"report": full}
            data, item = self.collect(attempt)
            self.assertTrue(item["truncated"])
            self.assertEqual(reports.read(self.target, item["report_ref"]), data)
            self.assertEqual(full, data)
        _, attempt = external(self.store, small)
        item = {}
        with patch.object(safe_files, "write", side_effect=AssertionError):
            self.assertEqual(reports.collect(attempt, 1, self.store, None, set(), item), small)
        self.assertNotIn("report_ref", item)

    def test_deduplicate_public_content_and_find_terms_across_attempts(self):
        report = {"status": "done", "summary": "first\x1b\u202e\u2067\n\x1b[31mend\x1b[0m", "verdict": "approve"}
        _, first = external(self.store, {**report, "notes": "private1"})
        _, second = external(self.store, {**report, "notes": "private2"}, 2)
        _, third = external(self.store, {"status": "blocked", "summary": "second"}, 3)
        public, one = self.collect(first)
        self.assertEqual(public["summary"], "first\nend")
        _, two = self.collect(second, 2)
        self.assertEqual(one["report_ref"]["path"], two["report_ref"]["path"])
        self.assertEqual(len(list((self.target / "reports").glob("*.json"))), 1)
        with patch.object(safe_files, "write", side_effect=AssertionError):
            self.assertEqual(self.collect(second, 2)[1], two)
        _, three = self.collect(third, 3)
        tasks = [{"task_id": "abc", "attempts": [one, two, three]}]
        with patch.object(reports, "read", wraps=reports.read) as reader:
            hits = list(reports.hits(tasks, self.target, ["FIRST", "second", "absent"]))
            self.assertEqual(reader.call_count, 2)
        self.assertEqual(hits, [("abc", 1, {"FIRST"}), ("abc", 2, {"FIRST"}), ("abc", 3, {"second"})])
        self.assertTrue(reports.matches(tasks, self.target, ["FIRST", "second"]))
        self.assertFalse(reports.matches(tasks, self.target, ["FIRST", "private1"]))
        self.assertTrue(reports.matches(tasks, self.target, []))
        self.assertFalse(reports.matches([None, {"attempts": [None, one]}], self.target, ["FIRST"]))

    def test_external_loss_recovers_verified_archive_or_falls_back_to_preview(self):
        source, attempt = external(self.store, {"status": "done", "summary": "full report", "notes": "private"})
        public, item = self.collect(attempt)
        source.unlink()
        recovered, other = self.collect(attempt)
        self.assertTrue(other["report_recovered"])
        self.assertEqual(recovered, public)
        self.assertEqual(item["report_ref"], other["report_ref"])
        archive = self.target / item["report_ref"]["path"]
        archive.write_bytes(archive.read_bytes().replace(b"full", b"fake"))
        with self.assertRaises(ValueError):
            reports.read(self.target, item["report_ref"])
        self.assertFalse(reports.matches([{"attempts": [item]}], self.target, ["fake"]))
        fallback, item = self.collect(attempt)
        self.assertEqual(fallback["summary"], "Preview")
        self.assertTrue(item["report_unavailable"])
        self.assertTrue(item["truncated"])
        self.assertNotIn("report_ref", item)

    def test_untrusted_source_and_archive_references(self):
        source, attempt = external(self.store, {"status": "done", "summary": "full report"})
        ref = attempt["report_ref"]
        with patch.object(safe_files, "read", side_effect=AssertionError):
            for field in ({"bytes": reports.LIMIT + 1}, {"bytes": 0}, {"bytes": True}, {"sha256": "../outside"},
                          {"sha256": None}, {"report_attempt": 2}, {"report_attempt": True}):
                bad = {**ref, **field}
                public, item = self.collect({**attempt, "report_ref": bad})
                self.assertTrue(item["report_unavailable"])
                self.assertEqual(public["summary"], "Preview")
                with self.assertRaises(ValueError):
                    reports.read(self.target, bad)
        for extra in (b" ", b""):
            source.write_bytes(source.read_bytes().replace(b"full", b"fake")[:ref["bytes"]] + extra)
            self.assertTrue(self.collect(attempt)[1]["report_unavailable"])
        malformed = [b"\xff", b"{}", b"[", b"[]" * 2, b"[" * 1100 + b"]" * 1100,
                     b'{"summary":"foo","summary":"bar","status":"done"}',
                     {"status": "done", "summary": "ok", "questions": [{}]},
                     {"status": "done", "summary": "ok", "checked_paths": ["a"] * 1001},
                     {"status": "done", "summary": "ok", "verdict": "unknown"}]
        for report in malformed:
            _, bad = external(self.store, report)
            self.assertTrue(self.collect(bad)[1]["report_unavailable"])
        self.assertEqual(list(self.target.iterdir()), [])
        self.assertIsNone(self.collect({"report": {"status": "done"}})[0])

    def test_swapping_maps_between_equal_size_reports_cannot_substitute_another_task(self):
        path, first = external(self.store, {"status": "done", "summary": "abc"})
        other, second = external(self.store, {"status": "done", "summary": "def"})
        self.collect(first)
        self.collect(second)
        maps = self.target / "reports"
        (maps / (path.name + ".ref")).write_bytes((maps / (other.name + ".ref")).read_bytes())
        path.unlink()
        public, item = self.collect(first)
        self.assertTrue(item["report_unavailable"])
        self.assertEqual(public["summary"], "Preview")

    def test_linked_files_and_folders_are_never_followed(self):
        original = {"status": "done", "summary": "full report"}
        source, attempt = external(self.store, original)
        outside = self.root / "outside"
        source.rename(outside)
        for linked in (True, False):
            if linked:
                source.symlink_to(outside)
            else:
                os.link(outside, source)
            self.assertTrue(self.collect(attempt)[1]["report_unavailable"])
            source.unlink()
        outside.rename(source)
        source.parent.rename(outside)
        source.parent.symlink_to(outside)
        self.assertTrue(self.collect(attempt)[1]["report_unavailable"])
        source.parent.unlink()
        outside.rename(source.parent)
        outside.mkdir()
        folder = self.target / "reports"
        folder.symlink_to(outside)
        self.assertTrue(self.collect(attempt)[1]["report_unavailable"])
        self.assertEqual(list(outside.iterdir()), [])
        folder.unlink()
        ref = self.collect(attempt)[1]["report_ref"]
        archive = self.target / ref["path"]
        archive.rename(outside / "copy")
        for linked in (True, False):
            if linked:
                archive.symlink_to(outside / "copy")
            else:
                os.link(outside / "copy", archive)
            with self.assertRaises(ValueError):
                reports.read(self.target, ref)
            self.assertTrue(self.collect(attempt)[1]["report_unavailable"])
            archive.unlink()
        self.assertEqual((outside / "copy").read_bytes(), encoded(original))
        with self.assertRaises(ValueError):
            reports.read(self.target, {**ref, "path": "../outside/copy"})

    def test_safe_read_single_link_is_opt_in_and_rechecks_the_descriptor(self):
        path = self.root / "evidence"
        path.write_bytes(b"12345")
        linked = self.root / "copy"
        os.link(path, linked)
        self.assertEqual(safe_files.read(path, self.root, 2), b"123")
        with self.assertRaises(safe_files.UnsafePath):
            safe_files.read(path, self.root, 2, single_link=True)
        linked.unlink()
        self.assertEqual(safe_files.read(path, self.root, 2, single_link=True), b"123")
        real_fstat = os.fstat
        checks = []

        def changing(descriptor):
            if checks:
                path.write_bytes(b"changed")
            checks.append(descriptor)
            return real_fstat(descriptor)

        with patch.object(os, "fstat", changing), self.assertRaises(safe_files.UnsafePath):
            safe_files.read(path, self.root, single_link=True)
        self.assertEqual(checks[0], checks[1])


class ArchiveTests(base.Base):
    store_tasks = orchestration.OrchestrationTests.store_tasks
    export = orchestration.OrchestrationTests.export

    def test_review_uses_verified_fields_even_when_the_preview_is_malformed_or_misleading(self):
        self.codex()
        target = self.root / "archive"
        target.mkdir()
        task = orchestration.task()
        review = task["attempts"][1]
        full = {"status": "done", "summary": "x" * 40000, "verdict": "approve",
                "checked_paths": ["src/fix.py"], "questions": [], "findings": []}
        _, attempt = external(self.store, full, 2)
        review.update(attempt)
        false_alarm = {**full, "summary": "preview", "checked_paths": ["other"], "questions": ["false alarm"]}
        for preview in ("broken", false_alarm):
            review["report"] = preview
            self.store_tasks(task)
            context = history_context.History(self.run, self.data, self.store, set())
            (record,) = history_orchestration.snapshot(self.store, context, target)
            verified = record["attempts"][1]
            self.assertEqual(verified["checked_paths"], ["src/fix.py"])
            self.assertEqual(verified["questions"], [])
            self.assertNotIn("coverage", verified)
            self.assertNotIn("review_issue", verified)
        # The coordinator compares all checked paths. The history preview has room for 256.
        task["paths"] = [f"file-{i}" for i in range(256)]
        review["before"] = {"hashes": dict.fromkeys(task["paths"], "NOT EXPORTED")}
        _, attempt = external(self.store, {**full, "checked_paths": task["paths"] + ["excess"]}, 2)
        review.update(attempt)
        self.store_tasks(task)
        (record,) = history_orchestration.snapshot(self.store, context, target)
        self.assertEqual(record["attempts"][1]["coverage"]["extra"], ["excess"])

    def test_long_report_is_searchable_after_source_removal_without_spilling_into_notes_or_sqlite(self):
        self.codex()
        task = orchestration.task()
        report = {"status": "done", "summary": "a" * 40000 + "private-tail-needle", "verdict": "approve",
                  "findings": [f"Finding-{i}" for i in range(12)], "checked_paths": ["lib.py"], "notes": "RAW NOTES"}
        source, attempt = external(self.store, report, 2)
        task["attempts"][1].update(attempt)
        self.store_tasks(task)
        result = history.archive(self.run)
        self.assertEqual(result["warnings"], [])
        first, second = self.metadata(result)["orchestration"][0]["attempts"]
        self.assertNotIn("report_ref", first)
        self.assertEqual(second["findings"][-1], "Finding-11")
        self.assertTrue(second["truncated"])
        archive = reports.storage(self.history_root, Path(result["markdown"]).parent.name, "first-run")
        self.assertEqual(reports.read(archive, second["report_ref"])["checked_paths"], ["lib.py"])
        archived_text = self.markdown()
        source.unlink()
        self.parent.rename(self.root / "moved project")
        for text in (archived_text, self.export()[0], *self.database_rows()[0][2:]):
            self.assertNotIn("private-tail-needle", text)
            self.assertNotIn("RAW NOTES", text)
        listing = self.history_cli("search", "writer-123", "PRIVATE-TAIL-NEEDLE")
        self.assertIn("first-run", listing)
        self.assertIn(orchestration.A, listing)
        full = self.history_cli("report", "first-run", orchestration.A, "2")
        self.assertIn("private-tail-needle", full)
        self.assertNotIn("RAW NOTES", full)
        self.assertIn("修正済み", self.history_cli("report", "first-run", orchestration.A, "1"))
        (archive / second["report_ref"]["path"]).write_bytes(b"tampered")
        self.assertNotIn("first-run", self.history_cli("search", "private-tail-needle"))
