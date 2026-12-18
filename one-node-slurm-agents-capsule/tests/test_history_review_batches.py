"""Additional review evidence stays attached to its original attempt across rechecks and resumes."""

import hashlib
import json

import test_history_delegation as base
import test_history_orchestration as tasks

# isort: split

import history
import history_events
import sessions
from support import write_jsonl


def review(index, total, paths, *, round_=1, set_id="a" * 64, **changes):
    batch = dict(index=index, total=total, paths=paths, bytes=4096, set_id=set_id, raw="PRIVATE FILE CONTENT")
    return dict(route=tasks.REVIEWER, phase="review", run_id="first-run", round=round_,
                operation="review_batch" if index > 1 else "auto_review",
                before={"hashes": {"src/fix.py": "PRIVATE HASH"}}, review_batch=batch,
                outcome="batch_approved" if index < total else "verified",
                report=dict(status="done", verdict="approve", summary="問題なし", checked_paths=["src/fix.py", *paths],
                            questions=[], findings=[])) | changes


class ReviewBatches(base.Base):
    store_tasks = tasks.OrchestrationTests.store_tasks
    export = tasks.OrchestrationTests.export

    def setUp(self):
        super().setUp()
        self.codex()

    def save(self, *attempts, **changes):
        writer = tasks.task()["attempts"][0]
        self.store_tasks(tasks.task(attempts=[writer, *attempts], **changes))
        result = history.archive(self.run)
        self.assertEqual(result["warnings"], [])
        return self.metadata(result)["orchestration"][0]

    def ledger(self):
        charts = [f"plot-{i}.png" for i in range(9)]
        names = ["records.csv", *charts]
        plan = dict(hashes={p: hashlib.sha256(p.encode()).hexdigest() for p in names},
                    sizes=dict.fromkeys(names, 100), bytes=1000, common=names[:1], groups=[charts[:8], charts[8:]])
        ident = hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        attempts = [tasks.task()["attempts"][0]]
        evidence = {"hashes": {"src/fix.py": "d" * 64}}
        for index, group in enumerate(plan["groups"], 1):
            paths = plan["common"] + group
            attempt = review(index, 2, paths, set_id=ident, before=evidence)
            attempt["review_batch"].pop("raw")
            attempt["review_batch"]["bytes"] = 100 * len(paths)
            attempts.append(attempt)
        return tasks.task(attempts=attempts, round=1, phase="review", evidence=evidence,
                          review_materials=plan, batch_approvals=[2, 3])

    def test_live_approval_proof_must_match_every_accepted_group(self):
        self.store_tasks(self.ledger())
        result = history.archive(self.run)
        self.assertEqual(result["warnings"], [])
        valid, = self.metadata(result)["orchestration"]
        self.assertEqual(valid["status"], "completed")
        self.assertNotIn("review_materials", valid)
        self.assertNotIn("batch_approvals", valid)
        for issue in ("missing plan", "missing proof", "empty attempts", "wrong attempt", "prerequisites",
                      "generation", "primary content", "omitted image"):
            with self.subTest(issue=issue):
                task = self.ledger()
                first = task["attempts"][1]
                if issue == "missing plan":
                    del task["review_materials"]
                elif issue == "missing proof":
                    del task["batch_approvals"]
                elif issue == "empty attempts":
                    task["attempts"] = []
                elif issue == "wrong attempt":
                    task["batch_approvals"] = [1, 3]
                elif issue == "prerequisites":
                    first["prerequisites"] = {tasks.B: "f" * 64}
                elif issue == "generation":
                    first["parent_revision"] = "f" * 32
                elif issue == "primary content":
                    first["before"] = {"hashes": {"src/fix.py": "f" * 64}}
                elif issue == "omitted image":
                    task["status"] = "verified"
                    # Even agreement between the attempt and its report cannot narrow the frozen plan.
                    first["review_batch"]["paths"].pop()
                    first["report"]["checked_paths"].pop()
                self.store_tasks(task, tasks.task(tasks.B))
                result = history.archive(self.run)
                self.assertTrue(result["warnings"])
                broken, unaffected = self.metadata(result)["orchestration"]
                self.assertEqual(broken["status"], "unknown")
                self.assertNotIn("acceptance_evidence", broken)
                self.assertNotIn("confirmed_run_id", broken)
                self.assertEqual(unaffected["status"], "completed")

    def test_older_verified_review_is_independent_of_later_recheck_proof(self):
        first = self.run
        self.run = self.parent / "second-run"
        self.run.mkdir()
        sessions.init(self.run, "codex", str(self.root), "assist", first)
        write_jsonl(first / "orchestration/events.jsonl", [
            dict(seq=1, timestamp=1700000000, task_id=tasks.A, run_id=first.name, phase="review", attempt=2,
                 status="verified", round=1)])
        task = self.ledger()
        for attempt in task["attempts"][1:]:
            attempt.update(round=2, run_id=self.run.name)
        task["attempts"][1]["operation"] = "recheck"
        task["attempts"].insert(1, review(1, 1, ["original.png"]))
        task.update(round=2, updated_run_id=self.run.name, batch_approvals=[3, 4])
        self.store_tasks(task)
        latest = history.archive(self.run)
        self.assertEqual(latest["warnings"], [])
        self.assertEqual(self.metadata(latest)["orchestration"][0]["status"], "completed")
        older = history.archive(first)
        self.assertEqual(older["warnings"], [])
        item, = self.metadata(older)["orchestration"]
        self.assertEqual(item["status"], "verified")
        self.assertEqual(item["attempts"][-1]["review_batch"]["paths"], ["original.png"])
        self.assertNotIn("records.csv", str(item))
        self.assertNotIn("acceptance_evidence", item)

    def test_all_groups_are_searchable_with_the_right_attempt_number(self):
        names = [f"fig/plot-{n:02}.png" for n in range(45)]
        attempts = [review(i + 1, 6, ["values.csv", *names[i * 8:i * 8 + 8]]) for i in range(6)]
        item = self.save(*attempts)
        reviews = item["attempts"][1:]
        self.assertTrue(all(a["round"] == 1 and "coverage" not in a for a in reviews))
        self.assertEqual(reviews[-1]["operation"], "review_batch")
        self.assertEqual([a["outcome"] for a in reviews], ["batch_approved"] * 5 + ["verified"])
        self.assertEqual(item["paths"], ["src/fix.py"])
        self.assertNotIn("PRIVATE", self.markdown())
        self.assertNotIn("PRIVATE", str(item))
        result = self.history_cli("search", "plot-44.png")
        self.assertIn("レビュー 6 件 / 差し戻し 0 件 / 完了 1 件", result)
        self.assertIn("分割監査 1 ラウンド（6 組）", result)
        self.assertIn("追加資料 6/6 組目", result)
        self.assertNotIn("追加資料 1/6 組目", result)
        command = result.split("agentrun history report ")[1].splitlines()[0].split()
        self.assertEqual(command[1:], [tasks.A, "7"])
        self.assertEqual(json.loads(self.history_cli("report", *command))["checked_paths"],
                         ["src/fix.py", "values.csv", *names[40:]])
        choices = self.history_cli("report-choices").splitlines()
        self.assertEqual(len(choices), 7)  # original implementation and six review attempts
        self.assertIn("追加資料 6/6 組目", choices[0])
        note, = self.export()
        self.assertIn("分割監査 1 ラウンド（6 組）", note)
        self.assertEqual(note.count("この組のみ確認済み"), 5)
        self.assertIn("追加資料 1/6 組目", note)
        self.assertIn("追加資料 6/6 組目", note)
        self.assertIn("4,096 バイト", note)
        self.assertNotIn("第 2 ラウンド", note)
        self.assertNotIn("PRIVATE", note)
        self.assertNotIn("監査範囲の不一致", note)
        for path in names:
            self.assertEqual(note.count(path), 1)

    def test_compare_original_and_extra_paths_together_before_preview_and_escape_notes(self):
        paths = ["chart  1.png", "plots/[[not a link]] %% agentrun:end %%.png"]
        partial = review(1, 1, paths, operation="reply", outcome="changes_requested")
        partial["report"]["checked_paths"] = ["chart 1.png", paths[1]]
        item = self.save(partial, status="changes_requested")
        last = item["attempts"][-1]
        self.assertEqual(last["coverage"], {"missing": ["chart  1.png", "src/fix.py"], "extra": ["chart 1.png"]})
        self.assertEqual(last["review_issue"], "review_coverage")
        note, = self.export()
        self.assertIn("追加資料 1/1 組目", note)
        self.assertIn("監査範囲の不一致", note)
        self.assertNotIn("[[not a link]]", note)
        self.assertNotIn("分割監査", note)
        self.assertEqual(note.count("\n%% agentrun:begin "), note.count("\n%% agentrun:end %%"))
        self.assertNotIn("PRIVATE", note)

    def test_replies_and_new_sets_can_coexist_in_one_round(self):
        question = review(1, 2, ["old.png"], outcome="needs_input")
        question["report"].update(status="needs_input", questions=["Please add the CSV."])
        first = review(1, 2, ["new.png", "records.csv"], set_id="f" * 64, operation="reply")
        other = review(2, 2, ["other.png", "records.csv"], set_id="f" * 64)
        retry = dict(first, outcome="failed", error_kind="rate_limit", report=None)
        item = self.save(question, retry, dict(first, operation="auto_retry"), other)
        self.assertEqual(item["status"], "completed")
        self.assertEqual(history_events.counts([item])["rechecks"], 0)
        self.assertIn("分割監査 1 ラウンド（3 組）", self.history_cli("list"))
        note, = self.export()
        self.assertIn("回答待ち", note)
        self.assertIn("追加資料 2/2 組目", note)
        self.assertNotIn("第 2 ラウンド", note)

    def test_interrupted_group_retried_in_the_same_round_needs_its_own_manifest(self):
        first = review(1, 2, ["a.png"])
        interrupted = review(2, 2, ["b.png"], outcome="unknown", error_kind="service_interrupted", report=None)
        final = review(2, 2, ["b.png"], operation="retry")
        item = self.save(first, interrupted, final)
        self.assertEqual(item["status"], "completed")
        self.assertIn("分割監査 1 ラウンド（2 組）", self.history_cli("list"))
        del final["review_batch"]
        self.store_tasks(tasks.task(attempts=[first, interrupted, final]))
        result = history.archive(self.run)
        self.assertTrue(result["warnings"])
        item = self.metadata(result)["orchestration"][0]
        self.assertEqual(item["status"], "unknown")
        self.assertNotIn("acceptance_evidence", item)

    def test_approval_checks_full_path_list_before_truncating_the_report_preview(self):
        primary = [f"src/{n}.py" for n in range(64)]
        common = [f"data/{n}.csv" for n in range(256)]
        batch = review(1, 1, common, before={"hashes": dict.fromkeys(primary, "PRIVATE")})
        batch["report"]["checked_paths"] = primary + common
        item = self.save(batch, paths=primary)
        attempt = item["attempts"][-1]
        self.assertNotIn("coverage", attempt)
        self.assertEqual(attempt["checked_paths_count"], 320)
        self.assertEqual(len(attempt["checked_paths"]), 256)
        report = json.loads(self.history_cli("report", "first-run", tasks.A, "2"))
        self.assertEqual(report["checked_paths"], primary + common)
        self.assertIn("追加資料 1/1 組目", self.history_cli("search", common[-1]))
        self.assertNotIn("PRIVATE", self.markdown())

    def test_batch_approval_cannot_span_a_material_change_or_lack_coverage(self):
        first = review(1, 2, ["a.png"])
        previous = review(1, 2, ["old.png"], set_id="f" * 64, outcome="needs_input")
        missing = review(1, 1, ["b.png"])
        del missing["report"]["checked_paths"]
        for sequence in ([first, previous, review(2, 2, ["b.png"])], [missing]):
            self.store_tasks(tasks.task(attempts=sequence))
            result = history.archive(self.run)
            self.assertTrue(result["warnings"])
            item = self.metadata(result)["orchestration"][0]
            self.assertEqual(item["status"], "unknown")
            self.assertNotIn("acceptance_evidence", item)
        self.assertEqual(item["attempts"][0]["coverage"]["missing"], ["b.png", "src/fix.py"])

    def test_previous_round_or_set_cannot_substitute_for_an_unrecorded_approval(self):
        first = review(1, 2, ["a.png"])
        for final in (review(2, 2, ["b.png"], set_id="b" * 64), review(2, 2, ["b.png"], round_=2), first):
            with self.subTest(batch=final["review_batch"]):
                self.store_tasks(tasks.task(attempts=[first, final]))
                result = history.archive(self.run)
                self.assertTrue(result["warnings"])
                item = self.metadata(result)["orchestration"][0]
                self.assertEqual(item["status"], "unknown")
                self.assertNotIn("acceptance_evidence", item)
                self.assertNotIn("confirmed_run_id", item)
                self.assertNotIn("verified", str(item))

    def test_bad_optional_batch_data_does_not_import_payloads_or_erase_other_reviews(self):
        for invalid in (None, {"index": True}, {"total": 0}, {"bytes": -1}, {"paths": ["../PRIVATE"]},
                        {"paths": ["a", "a"]}, {"set_id": "PRIVATE"}, {"paths": ["PRIVATE\nINJECT"]}):
            with self.subTest(invalid=invalid):
                raw = review(1, 1, ["original.png"])
                raw["review_batch"] = None if invalid is None else {**raw["review_batch"], **invalid}
                self.store_tasks(tasks.task(attempts=[raw]), tasks.task(tasks.B))
                result = history.archive(self.run)
                self.assertTrue(result["warnings"])
                first, second = self.metadata(result)["orchestration"]
                self.assertEqual(first["status"], "unknown")
                self.assertEqual(second["status"], "completed")
                self.assertNotIn("PRIVATE", self.markdown())
                self.assertNotIn("review_batch", first["attempts"][0])

    def test_rearchiving_preserves_the_wait_between_groups_without_leaking_future_paths(self):
        first = self.run
        self.run = self.parent / "second-run"
        self.run.mkdir()
        sessions.init(self.run, "codex", str(self.root), "assist", first)
        write_jsonl(first / "orchestration/events.jsonl", [
            dict(seq=1, timestamp=1700000000, task_id=tasks.A, run_id=first.name, phase="review", attempt=2,
                 status="review_queued", operation="review_batch", round=1)])
        self.save(review(1, 2, ["now.png"]), review(2, 2, ["later.png"], run_id=self.run.name),
                  updated_run_id=self.run.name)
        result = history.archive(first)
        self.assertEqual(result["warnings"], [])
        item = self.metadata(result)["orchestration"][0]
        self.assertEqual(item["status"], "review_queued")
        self.assertEqual(item["events"][0]["operation"], "review_batch")
        self.assertEqual(item["attempts"][-1]["outcome"], "batch_approved")
        self.assertNotIn("later.png", str(item))
        self.assertNotIn("acceptance_evidence", item)
