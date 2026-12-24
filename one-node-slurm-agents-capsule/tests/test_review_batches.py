"""Review-only scope, group acceptance, staleness and old-service compatibility."""
import importlib.util
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from importlib.machinery import SourceFileLoader
from unittest.mock import patch

import test_delegate_service as service
import test_orchestrate as fixtures
import test_parent_reviews as parents
from test_review_matrix import png

# isort: split

import inbox
import review_materials


class Evidence(fixtures.Configured):
    parent = parents.ParentReviews.parent
    edit = parents.ParentReviews.edit
    audit = parents.ParentReviews.audit

    def setUp(self):
        super().setUp()
        self.data = self.workspace / "metrics.csv"
        self.data.write_text("family,cells\nsvm,1274\n")
        self.plots = [f"overview-{n:02}.png" for n in range(9)]
        for n, name in enumerate(self.plots):
            (self.workspace / name).write_bytes(png(n, 0))
        self.proof = ["metrics.csv", "overview-*.png"]

    def reviewer(self, code):
        anchor = "    if 'long-review' in prompt:"
        reader = fixtures.READER_SCRIPT.replace(anchor, code + "\n" + anchor)
        self.binary.write_text(fixtures.SCRIPT.replace(repr(fixtures.READER_SCRIPT), repr(reader)))

    def implementation(self, **params):
        return self.submit("edit", capability="implementation", task="mode=write", **params)["task_id"]

    def act(self, key, operation, **fields):
        return self.s.call("task_control", dict(task_id=key, operation=operation, message="Review the output", **fields))

    def test_solely_generated_review_never_claims_a_parent_edit(self):
        limits = self.s.call("policy", {})["review_evidence_limits"]
        self.assertEqual(limits["images_per_batch"], 8)
        key = self.submit("generated", capability="code_review", paths=[], evidence_paths=self.proof)["task_id"]
        task = self.wait(key)
        self.assertEqual(task["status"], "verified", task.get("error"))
        self.assertEqual(task["review_progress"]["approved"], 2)
        plan = self.s.call("plan", {"plan_id": "demo"})
        self.assertEqual(plan["tasks"][0]["review_progress"], task["review_progress"])
        self.assertNotIn("parent_revision", task)
        self.assertEqual(task["paths"], [])
        self.assertEqual(task["evidence"]["hashes"], {})
        self.assertEqual(task["attempts"][1]["report"]["checked_paths"], ["metrics.csv", self.plots[-1]])
        self.assertEqual(self.control(key, "confirm")["status"], "completed")
        self.assertFalse((self.s.store / "orchestration/blobs").exists())

    def test_standalone_directory_and_unrelated_commit_between_batches(self):
        (self.workspace / "src").mkdir()
        (self.workspace / "src/file.py").write_text("x = 1\n")
        turn = fixtures.Reviewer.turn

        def commit_elsewhere(peer, directory, *args, **kwargs):
            if json.loads((directory / "manifest.json").read_text())["review_batch"]["index"] == 1:
                service.git(self.workspace, "add", "notes.txt")
                service.git(self.workspace, "commit", "-m", "Unrelated note")
            return turn(peer, directory, *args, **kwargs)

        with patch.object(fixtures.Reviewer, "turn", commit_elsewhere):
            key = self.submit("dir", capability="code_review", paths=["src/"], evidence_paths=self.proof)["task_id"]
            task = self.wait(key)
        self.assertEqual(task["status"], "verified", task.get("error"))
        self.assertEqual(task["paths"], ["src/file.py"])
        self.assertEqual(task["requested_paths"], ["src/"])
        self.assertCountEqual(task["attempts"][-1]["report"]["checked_paths"],
                              ["src/file.py", "metrics.csv", self.plots[-1]])
        self.assertEqual(self.control(key, "confirm")["status"], "completed")

    def test_plain_code_review_question_promotes_to_independent_audit(self):
        reader = fixtures.READER_SCRIPT.replace("status='done',summary=provider", "status='needs_input',summary=provider")
        self.binary.write_text(fixtures.SCRIPT.replace(repr(fixtures.READER_SCRIPT), repr(reader)))
        key = self.submit("plain", capability="code_review")["task_id"]
        self.assertEqual(self.wait(key)["status"], "needs_input")
        self.act(key, "reply", paths=self.proof)
        task = self.wait(key)
        self.assertEqual(task["status"], "verified", task.get("error"))
        self.assertTrue(task["standalone_review"])
        self.assertEqual(task["review_progress"]["approved"], 2)
        self.assertEqual(self.control(key, "confirm")["status"], "completed")

    def test_parent_output_added_after_question_requires_full_current_generation(self):
        self.reviewer("""    if manifest['review_batch']['index'] == 2 and 'metrics.csv' not in result['checked_paths']:
        result.update(status='needs_input',verdict='incomplete',questions=['Please supply the data.'])""")
        self.edit()
        (self.workspace / self.plots[0]).write_bytes(png(0, 3 * 1024**2))
        initial = self.edit(self.plots[0])
        key = self.audit(evidence_paths=["overview-*.png"])
        first = self.wait(key)
        self.assertEqual(first["status"], "needs_input", first.get("error"))
        self.assertEqual(first["parent_revision"], initial)
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            self.audit("overlap", paths=[], evidence_paths=[self.plots[0]])
        version = self.edit("metrics.csv")
        self.act(key, "reply", evidence_paths=["metrics.csv"])
        task = self.wait(key)
        self.assertEqual(task["status"], "verified", task.get("error"))
        self.assertEqual(task["parent_revision"], version)
        self.assertEqual(task["batch_approvals"], [3, 4])
        self.assertTrue(self.parent()["review_due"])
        self.assertEqual(self.parent()["reviews"][0]["evidence_paths"], sorted(["metrics.csv", *self.plots]))
        with patch.object(review_materials, "matches", wraps=review_materials.matches) as check:
            self.assertEqual(self.control(key, "confirm")["status"], "completed")
            self.assertEqual(check.call_count, 1)
        self.assertFalse(self.parent()["review_due"])
        self.assertEqual(self.parent()["reviews"], [])

    def test_generated_only_parent_edit_needs_no_artificial_primary_path(self):
        self.edit(self.plots[0])
        key = self.audit(paths=[], evidence_paths=self.proof)
        self.assertEqual(self.wait(key)["status"], "verified")
        self.assertTrue(self.parent()["review_due"])
        self.assertEqual(self.control(key, "confirm")["status"], "completed")
        self.assertFalse(self.parent()["review_due"])

    def test_scope_at_reviewer_question_can_add_files_and_does_not_rerun_edits(self):
        self.reviewer("""    if 'review_batch' not in manifest:
        result.update(status='done',verdict='incomplete', questions=['Supply an image.'])""")
        key = self.implementation()
        self.assertEqual(self.wait(key)["status"], "needs_input")
        # Every rejection is pre-launch and leaves the question answerable.
        (self.workspace / ".gitignore").write_text("hidden.csv\n")
        (self.workspace / "hidden.csv").write_text("unrelated private content")
        for path in ("hidden.csv", "../metrics.csv", ".env", "missing.png", "empty_*.png"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.act(key, "reply", paths=[path], request_id="proof")
            self.assertEqual(len(self.wait(key)["attempts"]), 2)
        self.act(key, "scope", paths=["README.md", "metrics.csv", self.plots[0]], request_id="proof")
        task = self.wait(key)
        self.assertEqual(task["status"], "verified", task.get("error"))
        self.assertEqual(task["phase"], "review")
        self.assertEqual(task["round"], 1)
        self.assertEqual(task["paths"], ["README.md"])
        self.assertEqual([a["phase"] for a in task["attempts"]], ["work", "review", "review"])
        self.assertCountEqual(task["attempts"][-1]["report"]["checked_paths"],
                              ["README.md", "metrics.csv", self.plots[0]])

    def test_uncovered_second_group_cannot_be_approved_or_reset_the_round_budget(self):
        self.policy["execution"]["max_review_rounds"] = 2
        self.update()
        self.reviewer("""    if manifest['review_batch']['index'] == 2:
        result['checked_paths'].remove('overview-08.png')""")
        key = self.implementation(evidence_paths=self.proof)
        task = self.wait(key)
        self.assertEqual((task["status"], task["error_kind"]), ("changes_requested", "review_coverage"))
        self.assertEqual(task["review_progress"]["approved"], 1)
        self.assertEqual(task["next_action"], "recheck")
        with self.assertRaises(ValueError):
            self.control(key, "confirm")
        self.act(key, "recheck")
        end = self.wait(key)
        self.assertEqual((end["status"], end["error_kind"]), ("blocked", "review_limit"))
        self.assertEqual([a["round"] for a in end["attempts"]], [0, 1, 1, 2, 2])
        with self.assertRaises(ValueError):
            self.act(key, "recheck", evidence_paths=self.proof, request_id="another")

    def test_final_round_question_and_timeout_can_be_resolved_without_an_extra_round(self):
        self.policy["execution"]["max_review_rounds"] = 20
        self.update()
        self.reviewer("""    if 'pass 20' in prompt and 'fixed' not in prompt:
        result.update(status='needs_input', verdict='incomplete', findings=[], questions=['What changed?'])""")
        key = self.submit("extended", capability="implementation", task="mode=write finding")["task_id"]
        for number in range(1, 20):
            task = self.wait(key)
            self.assertEqual((task["status"], task["round"]), ("changes_requested", number))
            self.control(key, "recheck", f"Review pass {number + 1}")
        task = self.wait(key)
        self.assertEqual((task["status"], task["round"]), ("needs_input", 20))
        with patch("orchestrate.run_turn", side_effect=TimeoutError("late timeout")):
            self.control(key, "reply", "The issue is fixed")
            failed = self.wait(key)
        self.assertEqual(failed["error_kind"], "timeout")
        self.assertTrue(failed["retryable_now"])
        self.control(key, "retry")
        final = self.wait(key)
        self.assertEqual((final["status"], final["round"]), ("verified", 20))
        self.assertEqual([a["phase"] for a in final["attempts"]].count("work"), 1)
        with self.assertRaisesRegex(ValueError, "No review round"):
            self.control(key, "recheck", "Review pass 21")
        self.assertEqual(self.control(key, "confirm")["status"], "completed")

    def test_repeated_timeouts_still_exhaust_the_retry_budget(self):
        with patch("orchestrate.run_turn", side_effect=TimeoutError("no progress")):
            key = self.submit("timeouts")["task_id"]
            for number in range(1, 16):
                self.assertTrue(self.wait(key)["retryable_now"])
                self.act(key, "retry", request_id=f"retry-{number}")
            task = self.wait(key)
            self.assertFalse(task["retryable_now"])
            self.assertEqual(len(task["attempts"]), 16)
            with self.assertRaisesRegex(ValueError, "Attempt limit reached"):
                self.act(key, "retry", request_id="exhausted")

    def test_approved_groups_do_not_use_the_retry_budget(self):
        for index in range(129):
            (self.workspace / f"series-{index:03}.png").write_bytes(png(index, 0))
        turn = fixtures.Reviewer.turn

        def timeout_at_last(peer, directory, *args, **kwargs):
            if json.loads((directory / "manifest.json").read_text())["review_batch"]["index"] == 17:
                raise TimeoutError("late failure")
            return turn(peer, directory, *args, **kwargs)

        with patch.object(fixtures.Reviewer, "turn", timeout_at_last):
            key = self.submit("large", capability="code_review", paths=[], evidence_paths=["series-*.png"])["task_id"]
            task = self.wait(key, timeout=90)
        self.assertEqual((task["status"], task["error_kind"]), ("failed", "timeout"))
        self.assertTrue(task["retryable_now"])
        self.assertEqual(task["review_progress"]["approved"], 16)
        self.assertNotIn("Edits are live", task["recovery"])
        self.control(key, "retry")
        final = self.wait(key)
        self.assertEqual(final["status"], "verified", final.get("error"))
        self.assertEqual(final["batch_approvals"], [*range(1, 17), 18])
        self.assertEqual(self.control(key, "confirm")["status"], "completed")

    def test_missing_evidence_without_a_structured_question_does_not_request_a_code_change(self):
        self.policy["execution"]["max_review_rounds"] = 1
        self.update()
        self.reviewer("""    if 'review_batch' not in manifest:
        result.update(status='done',verdict='incomplete',summary='Missing generated plots.')""")
        key = self.implementation()
        task = self.wait(key)
        self.assertEqual((task["status"], task["next_action"]), ("needs_input", "reply"))
        self.act(key, "reply", evidence_paths=self.proof)
        result = self.wait(key)
        self.assertEqual((result["status"], result["round"]), ("verified", 1))

    def test_recheck_after_changes_refreshes_all_groups_and_can_confirm_with_the_same_message(self):
        key = self.implementation(evidence_paths=self.proof)
        original = self.wait(key)
        self.assertEqual(original["status"], "verified")
        (self.workspace / self.plots[0]).write_bytes(png(44, 0))
        self.assertEqual(self.control(key, "confirm")["status"], "stale")
        self.act(key, "recheck")
        current = self.wait(key)
        self.assertEqual(current["status"], "verified")
        self.assertNotEqual(original["attempts"][-1]["review_batch"]["set_id"],
                            current["attempts"][-1]["review_batch"]["set_id"])
        self.assertEqual([a["round"] for a in current["attempts"]], [0, 1, 1, 2, 2])
        self.assertEqual(self.control(key, "confirm")["status"], "completed")
        self.assertTrue(self.control(key, "confirm")["repeated"])
        self.assertEqual((self.workspace / "README.md").read_text().count("changed by"), 1)

    def test_changed_files_from_a_previous_group_invalidate_the_whole_review(self):
        turn = fixtures.Reviewer.turn

        def replace_earlier_image(peer, directory, *args, **kwargs):
            if json.loads((directory / "manifest.json").read_text())["review_batch"]["index"] == 2:
                (self.workspace / self.plots[0]).write_bytes(png(99, 0))
            return turn(peer, directory, *args, **kwargs)

        with patch.object(fixtures.Reviewer, "turn", replace_earlier_image):
            key = self.implementation(evidence_paths=self.proof)
            stale = self.wait(key)
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["attempts"][-1]["report"]["verdict"], "approve")
        self.assertEqual(stale["review_progress"]["approved"], 1)
        with self.assertRaises(ValueError):
            self.control(key, "confirm")

    def test_approved_evidence_is_a_downstream_prerequisite(self):
        key = self.submit("proof", capability="code_review", paths=[], evidence_paths=self.proof)["task_id"]
        self.assertEqual(self.wait(key)["status"], "verified")
        self.control(key, "confirm")
        self.data.write_text("replaced")
        other = self.submit("next", depends_on=[key])["task_id"]
        stale = self.wait(other)
        self.assertEqual(stale["status"], "stale")
        self.assertNotIn("launched_at", stale["attempts"][-1])

    def test_prerequisite_replaced_while_first_batch_is_running(self):
        prior = self.submit("prior", capability="code_review", paths=[], evidence_paths=["metrics.csv"])["task_id"]
        self.assertEqual(self.wait(prior)["status"], "verified")
        self.control(prior, "confirm", "Original conclusion")
        turn = fixtures.Reviewer.turn
        ready, release = threading.Event(), threading.Event()

        def hold(peer, directory, *args, **kwargs):
            batch = json.loads((directory / "manifest.json").read_text())["review_batch"]
            if batch["total"] == 2 and batch["index"] == 1:
                ready.set()
                self.assertTrue(release.wait(20))
            return turn(peer, directory, *args, **kwargs)

        with patch.object(fixtures.Reviewer, "turn", hold):
            key = self.submit("child", capability="code_review", paths=[], depends_on=[prior],
                              evidence_paths=["overview-*.png"])["task_id"]
            try:
                self.assertTrue(ready.wait(10))
                self.control(prior, "recheck")
                self.assertEqual(self.wait(prior)["status"], "verified")
                self.control(prior, "confirm", "Different conclusion")
            finally:
                release.set()
            task = self.wait(key)
        self.assertEqual(task["status"], "stale", task.get("error"))
        with self.assertRaises(ValueError):
            self.control(key, "confirm")
        self.control(key, "recheck")
        self.assertEqual(self.wait(key)["status"], "verified")

    def test_new_accepted_conclusion_invalidates_completed_dependent_review(self):
        prior = self.submit("prior", capability="code_review", paths=[], evidence_paths=["metrics.csv"])["task_id"]
        self.wait(prior, "verified")
        self.control(prior, "confirm", "Original conclusion")
        child = self.submit("child", capability="code_review", paths=[], depends_on=[prior],
                            evidence_paths=["overview-*.png"])["task_id"]
        self.wait(child, "verified")
        self.control(child, "confirm")
        self.assertTrue(self.s.call("task_status", {"plan_id": "demo"})["completed"])
        self.control(prior, "recheck")
        self.wait(prior, "verified")
        self.control(prior, "confirm", "Different conclusion")
        self.assertEqual(self.wait(child)["status"], "stale")
        self.assertFalse(self.s.call("task_status", {"plan_id": "demo"})["completed"])
        self.control(child, "recheck")
        self.wait(child, "verified")
        self.control(child, "confirm")
        self.assertTrue(self.s.call("task_status", {"plan_id": "demo"})["completed"])

    def test_only_decisions_wake_parent_and_waiting_edit_can_replan_after_resume(self):
        self.reviewer("""    if manifest.get('review_batch', {}).get('index') == 2 and 'units confirmed' not in prompt:
        result.update(status='needs_input',verdict='incomplete',questions=['Check units.'])""")
        key = self.submit("review", capability="code_review", paths=[], evidence_paths=self.proof)["task_id"]
        first = self.s.call("task_status", {"task_id": key, "wait_seconds": 20})
        self.assertEqual(first["status"], "needs_input")
        [notice] = inbox.take(self.s.live, "hook-prompt")
        self.assertIn("needs_input（2/2組目）", inbox.receipt(notice))
        self.assertNotIn("metrics.csv", str(notice))
        child = self.submit("writer", capability="implementation", task="mode=write", depends_on=[key])["task_id"]
        self.assertFalse(self.wait(child, "waiting")["attempts"])
        self.s.close()
        self.s = self.service(orchestrator=True, routing=str(self.path))
        self.assertEqual(self.wait(child)["next_action"], "replan")
        self.control(child, "replan", "Continue after the review")
        self.assertFalse(self.wait(child, "waiting")["attempts"])
        self.control(key, "reply", "units confirmed")
        self.assertEqual(self.wait(key)["status"], "verified")
        self.assertFalse(self.wait(child, "waiting")["attempts"])
        [done] = [m for m in inbox.take(self.s.live, "hook-prompt") if m["delegation"] == key]
        self.assertIn("verified（2/2組目）", inbox.receipt(done))
        self.control(key, "confirm")
        self.assertEqual(self.wait(child)["status"], "verified")
        self.assertEqual((self.workspace / "README.md").read_text().count("changed by"), 1)

    def test_shutdown_resumes_only_the_unfinished_group_and_explicit_cancel_stays_cancelled(self):
        turn = fixtures.Reviewer.turn
        ready = threading.Event()

        def hold_second(peer, directory, prompt, schema, folder, session_id, timeout, cancelled, **kwargs):
            if json.loads((directory / "manifest.json").read_text())["review_batch"]["index"] == 2:
                ready.set()
                self.assertTrue(cancelled.wait(20))
                raise InterruptedError()
            return turn(peer, directory, prompt, schema, folder, session_id, timeout, cancelled, **kwargs)

        for explicit in (False, True):
            with self.subTest(explicit=explicit), patch.object(fixtures.Reviewer, "turn", hold_second):
                ready.clear()
                key = self.submit(f"close-{explicit}", capability="implementation", task="mode=write",
                                  evidence_paths=self.proof, plan_id=f"plan-{explicit}")["task_id"]
                self.assertTrue(ready.wait(15))
                if explicit:
                    self.control(key, "cancel")
                self.s.close()
            self.s = self.service(orchestrator=True, routing=str(self.path))
            result = self.wait(key)
            self.assertEqual(result["review_progress"]["approved"], 1)
            if explicit:
                self.assertEqual(result["status"], "cancelled")
                with self.assertRaises(ValueError):
                    self.control(key, "retry")
                continue
            self.assertEqual((result["status"], result["next_action"]), ("unknown", "retry"))
            self.assertEqual(result["notice_state"], "retrieved")
            self.assertTrue(result["retryable_now"])
            self.control(key, "retry")
            task = self.wait(key)
            self.assertEqual(task["status"], "verified", task.get("error"))
            self.assertEqual(task["round"], 1)
            self.assertEqual([a.get("review_batch", {}).get("index") for a in task["attempts"]], [None, 1, 2, 2])
            self.assertEqual((self.workspace / "README.md").read_text().count("changed by"), 1)
            # The test writer checks the preimage of each independent edit.
            (self.workspace / "README.md").write_text("hello\n")

    def test_scope_may_cover_generated_artifacts_but_cannot_omit_other_reported_files(self):
        fixtures.Recovery.report_as(self, "result.update(artifacts=['metrics.csv','overview-08.png'])")
        key = self.implementation()
        self.assertEqual(self.wait(key)["status"], "needs_scope")
        with self.assertRaisesRegex(ValueError, "reported artifacts"):
            self.act(key, "scope", evidence_paths=["metrics.csv"])
        self.act(key, "scope", evidence_paths=self.proof)
        task = self.wait(key)
        self.assertEqual(task["status"], "verified")
        self.assertEqual(task["paths"], ["README.md"])
        self.assertEqual(task["review_progress"]["files"], 10)

    def test_unscoped_writer_can_report_only_an_oversized_plot(self):
        (self.workspace / self.plots[-1]).unlink()
        self.binary.write_text(fixtures.SCRIPT.replace("if mode in ('bad-report',", """
if mode == 'plot':
    Path('overview-08.png').write_bytes(Path('overview-00.png').read_bytes() + b'x' * (3 * 1024**2))
    result.update(artifacts=['overview-08.png'])
if mode in ('bad-report',"""))
        key = self.submit("plots", capability="implementation", paths=[], task="mode=plot")["task_id"]
        self.assertEqual(self.wait(key)["status"], "needs_scope")
        with self.assertRaisesRegex(ValueError, "2 MiB"):
            self.act(key, "scope", paths=[self.plots[-1]])
        self.act(key, "scope", evidence_paths=[self.plots[-1]])
        task = self.wait(key)
        self.assertEqual(task["status"], "verified", task.get("error"))
        self.assertEqual(task["paths"], [])
        self.assertEqual(task["attempts"][-1]["report"]["checked_paths"], [self.plots[-1]])
        self.assertEqual(self.control(key, "confirm")["status"], "completed")

    def test_extra_files_are_not_allowed_for_unrelated_operations(self):
        with self.assertRaises(ValueError):
            self.submit("read", evidence_paths=["metrics.csv"])
        key = self.implementation(evidence_paths=["metrics.csv"])
        self.assertEqual(self.wait(key)["status"], "verified")
        for operation in ("repair", "cancel", "confirm", "retry", "reply", "replan"):
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                self.act(key, operation, evidence_paths=self.proof)
        self.assertEqual(self.control(key, "confirm")["status"], "completed")

    def test_slow_evidence_read_does_not_block_status_or_resurrect_a_cancelled_review(self):
        self.reviewer("""    result.update(status='needs_input',verdict='incomplete',questions=['files?'])""")
        key = self.implementation()
        self.assertEqual(self.wait(key)["status"], "needs_input")
        ready, release = threading.Event(), threading.Event()
        prepare = review_materials.prepare

        def slow(*args, **kwargs):
            ready.set()
            self.assertTrue(release.wait(10))
            return prepare(*args, **kwargs)

        with ThreadPoolExecutor(max_workers=2) as threads, patch.object(review_materials, "prepare", slow):
            future = threads.submit(self.act, key, "reply", evidence_paths=self.proof)
            try:
                self.assertTrue(ready.wait(5))
                check = threads.submit(self.s.call, "task_status", {"task_id": key})
                self.assertEqual(check.result(3)["status"], "needs_input")
                self.control(key, "cancel")
            finally:
                release.set()
            with self.assertRaisesRegex(ValueError, "Task changed"):
                future.result(5)
        self.assertEqual(self.wait(key)["status"], "cancelled")

    def test_legacy_service_cannot_dispatch_a_literature_task_as_an_empty_snapshot(self):
        loader = SourceFileLoader("test_legacy_research_client", str(service.CLI))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        client = importlib.util.module_from_spec(spec)
        loader.exec_module(client)
        args = dict(task="Find the paper", capability="literature")
        with patch.object(client, "ensure_service"), patch.object(
            client, "exchange", return_value={"error": "Invalid field in task"}
        ) as exchange, self.assertRaisesRegex(ValueError, "delegate_policy research"):
            client.call("task", args)
        self.assertNotIn("reference_paths", args)
        self.assertEqual(exchange.call_args.args[1]["reference_paths"], [])

    def test_legacy_service_never_silently_discards_reply_paths(self):
        loader = SourceFileLoader("test_review_client", str(service.CLI))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        client = importlib.util.module_from_spec(spec)
        loader.exec_module(client)
        args = dict(task_id="audit", operation="reply", message="review these", paths=self.proof)
        with patch.object(client, "ensure_service"), patch.object(
            client, "exchange", return_value={"error": "Invalid field in control"}
        ) as exchange, self.assertRaisesRegex(ValueError, "review_evidence_limits"):
            client.call("task_control", args)
        self.assertIn("paths", args)
        self.assertNotIn("paths", exchange.call_args.args[1])
        self.assertEqual(exchange.call_args.args[1]["evidence_paths"], self.proof)
