"""End-to-end parent activity during delegated work, including interruption and replanning."""
import importlib.util
import json
import subprocess
import sys
import threading
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime/agentrun"))
from agent_cli import Delegate, ProviderError, Reviewer
from shared_lease import parent_hook, parent_state
from test_orchestrate import Configured


class ParentConcurrency(Configured):
    @contextmanager
    def parent_command(self, command="run foreground test"):
        event = {"tool_name": "Bash", "tool_input": {"command": command}, "session_id": "parent", "tool_use_id": "call"}
        parent_hook(event, True, self.runs)
        try:
            yield
        finally:
            parent_hook(event, False, self.runs)

    @contextmanager
    def hold_provider(self, provider=Reviewer):
        """Block at the real provider boundary, after the inputs and hooks are ready."""
        entered, release = threading.Event(), threading.Event()
        original = provider.turn

        def paused(*args, **kwargs):
            entered.set()
            if not release.wait(20):
                raise TimeoutError("Parent failed to release provider")
            return original(*args, **kwargs)

        with patch.object(provider, "turn", paused):
            try:
                yield lambda: self.assertTrue(entered.wait(20), "Provider was not launched")
            finally:
                release.set()

    def test_parent_command_outlives_provider_and_stale_report_is_reusable(self):
        target = self.workspace / "README.md"
        shell = self.enterContext(ExitStack())
        with self.hold_provider() as started:
            first = self.submit("inspect")["task_id"]
            second = self.submit("follow", depends_on=[first])["task_id"]
            started()
            shell.enter_context(self.parent_command())
            target.write_text("edited during the investigation")
        report = self.wait(first)
        self.assertEqual(report["status"], "verified")
        self.assertTrue(report["attempts"][0]["validation_deferred"])
        self.assertEqual(report["attempts"][0]["report"]["summary"], "claude observed hello\n")
        with self.assertRaisesRegex(ValueError, "lease"):
            self.control(first, "confirm")
        self.assertIn("active", parent_state(self.runs))
        # The service did not clear the parent's lease at provider exit.
        shell.close()
        stale = self.control(first, "confirm")
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["next_action"], "replan")
        self.assertEqual(self.wait(second, "waiting")["attempts"], [])
        self.control(first, "replan", "Read the new input")
        task = self.wait(first)
        self.assertIn("edited during", task["attempts"][1]["report"]["summary"])
        self.assertIn("hello", task["attempts"][0]["report"]["summary"])
        self.control(first, "confirm", "Verified new input")
        self.assertEqual(self.wait(second)["status"], "verified")
        self.control(second, "confirm")
        self.assertTrue(self.s.call("task_status", {"plan_id": "demo"})["completed"])

    def test_stale_without_refresh_budget_does_not_strand_dependents(self):
        self.policy["execution"].update(max_replans=0, max_review_rounds=1)
        self.update()
        for capability in ("investigation", "implementation"):
            with self.subTest(capability=capability):
                path = self.workspace / "README.md"
                path.write_text("hello\n")
                key = self.submit(capability, capability=capability, task="mode=write")["task_id"]
                child = self.submit("follow-" + capability, depends_on=[key])["task_id"]
                self.assertEqual(self.wait(key)["status"], "verified")
                path.write_text("changed after verification\n")
                stale = self.control(key, "confirm")
                self.assertEqual(stale["status"], "stale")
                self.assertIsNone(stale["next_action"])
                self.assertIn("No further", stale["recovery"])
                self.assertEqual(self.wait(child)["status"], "dependency_failed")
                plan = self.s.call("plan", {"plan_id": "demo"})
                self.assertGreater(plan["ended_unaccepted"], 0)
                self.assertEqual(plan["pending_reviews"], 0)

    def test_content_changes_and_newly_unsafe_paths_preserve_the_report(self):
        path = self.workspace / "README.md"
        for index, operation in enumerate(("change", "directory", "ignored")):
            with self.subTest(operation=operation), self.hold_provider() as started:
                key = self.submit("io" + str(index))["task_id"]
                started()
                with self.parent_command():
                    if operation == "change":
                        path.write_text("modified")
                    elif operation == "directory":
                        path.unlink()
                        path.mkdir()
                    else:
                        (self.workspace / ".gitignore").write_text("README.md\n")
                        subprocess.run(["git", "rm", "--cached", "-f", "--", "README.md"],
                                       cwd=self.workspace, check=True, capture_output=True)
            result = self.wait(key)
            self.assertEqual(result["status"], "stale")
            self.assertIn("hello", result["attempts"][-1]["report"]["summary"])
            with self.assertRaises(ValueError):
                self.control(key, "confirm")
            if path.is_dir():
                path.rmdir()
            path.write_text("hello\n")

    def test_unrelated_commit_does_not_expire_a_read_only_capture(self):
        with self.hold_provider() as started:
            key = self.submit("read")["task_id"]
            started()
            with self.parent_command():
                subprocess.run(["git", "-c", "user.email=test@example.org", "-c", "user.name=test",
                                "commit", "--allow-empty", "-qm", "unrelated"], cwd=self.workspace, check=True)
        self.assertEqual(self.wait(key)["status"], "verified")
        self.assertEqual(self.control(key, "confirm")["status"], "completed")

    def test_review_keeps_the_original_implementation_and_rechecks_only_its_audit(self):
        with self.hold_provider() as started:
            key = self.submit("review", task="mode=write", capability="implementation")["task_id"]
            started()
            with self.parent_command():
                (self.workspace / "README.md").write_text("change made by parent\n")
        task = self.wait(key)
        self.assertEqual(task["status"], "stale")
        self.assertEqual(task["next_action"], "recheck")
        self.assertEqual(task["attempts"][-1]["report"]["verdict"], "approve")
        with self.assertRaises(ValueError):
            self.control(key, "replan")
        self.control(key, "recheck")
        result = self.wait(key)
        self.assertEqual(result["status"], "verified")
        self.assertEqual([a["phase"] for a in result["attempts"]], ["work", "review", "review"])
        self.assertEqual(self.control(key, "confirm")["status"], "completed")

    def test_parent_edits_during_a_proposal_never_get_overwritten(self):
        with self.hold_provider() as started:
            key = self.submit("edit", parallel=True, capability="implementation")["task_id"]
            started()
            self.assertEqual(self.s.call("read", {"path": "README.md"})["content"], "hello\n")
            with self.parent_command():
                (self.workspace / "README.md").write_text("written by parent\n")
        task = self.wait(key)
        self.assertEqual(task["status"], "stale")
        self.assertNotIn("publishing", task["attempts"][0])
        self.assertIn("edited", task["attempts"][0]["report"]["edits"][0]["new"])
        self.assertEqual((self.workspace / "README.md").read_text(), "written by parent\n")
        self.assertEqual(self.control(key, "replan", "Use revised baseline")["task_id"], key)
        result = self.wait(key)
        self.assertEqual(result["status"], "verified", result.get("error"))
        self.assertEqual(result["attempts"][1]["report"]["status"], "done")
        self.assertEqual((self.workspace / "README.md").read_text(), "written by parent\nedited\n")
        self.assertEqual(self.control(key, "confirm")["status"], "completed")

    def test_unreadable_review_path_does_not_quarantine_unrelated_investigations(self):
        docs = self.workspace / "docs"
        docs.mkdir()
        (docs / "part.md").write_text("initial")
        key = self.submit("review-path", task="mode=write", capability="implementation",
                          paths=["README.md", "docs/part.md"])["task_id"]
        self.assertEqual(self.wait(key)["status"], "verified")
        previous = docs.rename(self.workspace / "saved")
        docs.write_text("now a file")
        self.assertEqual(self.control(key, "confirm")["status"], "stale")
        with self.assertRaisesRegex(ValueError, "review inputs"):
            self.control(key, "recheck")
        self.assertFalse(self.s.call("policy", {})["quarantined"])
        follow = self.submit("unrelated")["task_id"]
        self.assertEqual(self.wait(follow)["status"], "verified")
        docs.unlink()
        previous.rename(docs)
        self.control(key, "recheck")
        self.assertEqual(self.wait(key)["status"], "verified")
        self.assertEqual(self.control(key, "confirm", "Restored the original paths")["status"], "completed")

    def test_retracted_approval_prevents_publication_even_after_the_bytes_are_restored(self):
        dep = self.submit("dep", paths=["README.md", "notes.txt"])["task_id"]
        self.wait(dep, "verified")
        self.control(dep, "confirm")
        with self.hold_provider() as started:
            key = self.submit("scoped", capability="implementation", parallel=True, depends_on=[dep])["task_id"]
            started()
            notes = self.workspace / "notes.txt"
            notes.write_text("different")
            self.control(dep, "replan", "Update the conclusion")
            notes.write_text("uncommitted\n")
        task = self.wait(key)
        self.assertEqual(task["status"], "stale")
        self.assertNotIn("publishing", task["attempts"][0])
        self.assertEqual((self.workspace / "README.md").read_text(), "hello\n")
        self.assertEqual(self.wait(dep)["status"], "verified")

    def test_confirm_checks_prerequisites_and_wait_follows_multiple_levels(self):
        first = self.submit("d1", paths=["README.md", "notes.txt"])["task_id"]
        middle = self.submit("d2", depends_on=[first])["task_id"]
        last = self.submit("d3", depends_on=[middle])["task_id"]
        self.wait(first, "verified")
        result = self.s.call("task_wait", {"task_ids": [last], "timeout": 1})
        self.assertEqual(result["attention_ids"], [first])
        self.assertFalse(result["timed_out"])
        self.control(first, "confirm")
        self.wait(middle, "verified")
        (self.workspace / "notes.txt").write_text("changed")
        self.assertEqual(self.control(middle, "confirm")["status"], "stale")
        self.assertEqual(self.s.call("task_wait", {"task_ids": [last], "timeout": 1})["attention_ids"], [middle])
        self.control(first, "replan")
        self.control(middle, "replan")
        self.wait(first, "verified")
        self.control(first, "confirm", "Confirmed revised prerequisite")
        self.wait(middle, "verified")
        self.control(middle, "confirm", "Confirmed revised findings")
        self.assertEqual(self.wait(last)["status"], "verified")

    def test_a_direct_writer_defers_real_file_checks_and_dependency_hints_until_release(self):
        import os

        import inbox
        import parent_context
        import parent_wait

        (self.runs / "prompt.txt").write_text(inbox.INTERACTIVE_PROMPT)
        self.s.call("plan", {"plan_id": "demo", "goal": "Check chapter files"})
        read = self.submit("chapter")["task_id"]
        self.wait(read, "verified")
        follow = self.submit("follow", depends_on=[read])["task_id"]
        with patch.dict(os.environ, AGENTRUN_ROLE="orchestrator"), patch.object(
                parent_context, "_policy", self.s.coordinator.policy):
            with self.hold_provider(Delegate) as started:
                writer = self.submit("writer", capability="implementation", task="mode=write",
                                     plan_id="independent")["task_id"]
                started()
                with self.assertRaisesRegex(ValueError, "busy"):
                    self.s.call("read", {"path": "README.md"})
                self.assertIn("deferred", parent_context._overview(self.runs))
                self.assertIsNone(parent_context.before_finish(self.runs, {}, parked=True))
                self.assertFalse(parent_wait.snapshot(self.s.live)[1])
                status = self.s.call("task_status", {"task_id": read})
                self.assertEqual(status["status"], "verified")
                self.assertEqual(status["waiting_for"], "workspace")
                for item in (status, self.s.call("task_result", {"task_id": read}),
                             self.s.call("task_wait", {"task_ids": [read], "timeout": 1})["tasks"][0],
                             self.s.call("plan", {"plan_id": "demo"})["tasks"][0]):
                    self.assertEqual(item["next_action"], "defer_verification")
                with self.assertRaisesRegex(ValueError, "busy"):
                    self.control(read, "confirm")
            self.wait(writer, "verified")
            self.assertIn("changed", self.s.call("read", {"path": "README.md"})["content"])
            self.assertEqual(self.s.call("task_status", {"task_id": read})["next_action"], "confirm")
            self.assertIn(read, parent_context.before_finish(self.runs, {}, parked=True))
            self.assertIsNone(parent_context.before_finish(self.runs, {}, parked=True))
            self.assertEqual([item["id"] for item in parent_wait.snapshot(self.s.live)[1]], [follow])
            self.assertEqual(self.control(read, "confirm")["status"], "stale")
            self.assertIsNone(parent_context.before_finish(self.runs, {}, parked=True))

    def test_only_run_local_reads_are_available_during_direct_edit(self):
        folder = self.runs / "live/processes"
        folder.mkdir(exist_ok=True)
        log = "/runs/live/processes/cell64.log"
        record = folder / "cell64.json"
        record.write_text(json.dumps({"name": "cell64", "exit_code": 1, "log": log, "seen": False}))
        (folder / "cell64.log").write_text("error\n")
        with self.hold_provider(Delegate) as started:
            key = self.submit("writer", capability="implementation", task="mode=write")["task_id"]
            started()
            for action, args in (("list", {}), ("search", {"query": "hello"}),
                                 ("read", {"path": "README.md"}), ("read_artifact", {"path": "train.log"})):
                with self.assertRaisesRegex(ValueError, "busy"):
                    self.s.call(action, args)
            with self.assertRaisesRegex(ValueError, "busy"), self.parent_command("cat README.md"):
                self.fail()
            result = self.s.call("process", {"name": "cell64"})
            self.assertEqual(result["exit_code"], 1)
            self.assertEqual(result["content"], "error\n")
            self.assertEqual(self.s.call("read_artifact", {"path": log}), result)
            self.assertFalse(json.loads(record.read_text())["seen"])
        self.assertEqual(self.wait(key)["status"], "verified")

    def test_new_parent_cli_can_inspect_an_older_run_without_restarting_it(self):
        from importlib.machinery import SourceFileLoader

        from shared_lease import gate
        from test_delegate_service import CLI

        loader = SourceFileLoader("updated_parent_client", str(CLI))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        client = importlib.util.module_from_spec(spec)
        loader.exec_module(client)
        client.RUNTIME = self.root / "client"
        client.RUNTIME.mkdir()
        config = {"runs": str(self.runs), "workspace": str(self.workspace), "orchestrator": True}
        client.PATHS.update(config)
        (client.RUNTIME / "config.json").write_text(json.dumps(config))
        (self.runs / "launch.json").write_text('{"role":"orchestrator"}')
        process = self.runs / "live/processes"
        process.mkdir(exist_ok=True)
        (process / "cell64.json").write_text(
            '{"name":"cell64","exit_code":1,"log":"/runs/live/processes/cell64.log"}')
        (process / "cell64.log").write_text("failure")
        policy = self.s.call("policy", {})
        actions = policy.pop("available_actions")
        caller = {"AGENTRUN_ROLE": "orchestrator"}

        def previous(action, params, timeout):
            if action == "policy":
                return {"result": policy.copy()}
            return {"error": "Unknown delegation action: " + action}

        self.enterContext(patch.object(client, "ensure_service"))
        self.enterContext(patch.object(client, "exchange", previous))
        self.enterContext(patch.object(client, "service_environment", return_value=caller))
        self.assertIn("process", client.call("policy", {})["legacy_parent_actions"])
        marker = self.runs / "orchestration/owner-read-d-test"
        marker.touch()
        with gate(self.runs, False):
            self.assertIn("README.md", [e["path"] for e in client.call("list", {})["entries"]])
            self.assertEqual(client.call("search", {"query": "hello"})["matches"][0]["path"], "README.md")
        marker.unlink()
        self.assertFalse(any(marker.parent.glob("reader-service-*")))
        with gate(self.runs, True):
            self.assertEqual(client.call("process", {"name": "cell64"})["content"], "failure")
            with self.assertRaisesRegex(ValueError, "busy"):
                client.call("list", {})
        with gate(self.runs, False, name="native-reads"), self.assertRaisesRegex(ValueError, "busy"):
            client.call("search", {"query": "hello"})
        with self.parent_command(), self.assertRaisesRegex(ValueError, "busy"):
            client.call("list", {})
        with patch.object(client, "exchange", return_value={"error": "Permission denied"}), self.assertRaisesRegex(
                ValueError, "Permission denied"):
            client.call("process", {"name": "cell64"})
        for mutation in ({"quarantined": True}, {"hooks_ready": False}, {"available_actions": actions}):
            with patch.dict(policy, mutation), self.assertRaisesRegex(ValueError, "verify"):
                client.call("list", {})
        with patch.dict(caller, AGENTRUN_ROLE="worker"), self.assertRaisesRegex(ValueError, "Unknown delegation"):
            client.call("list", {})
        with patch.dict(client.PATHS, workspace=str(self.root)), self.assertRaisesRegex(ValueError, "verify"):
            client.call("list", {})
        (self.runs / "launch.json").write_text('{"role":"worker"}')
        with self.assertRaisesRegex(ValueError, "verify"):
            client.call("process", {"name": "cell64"})

    def test_missing_snapshot_marker_cannot_hide_uncertain_cleanup(self):
        def fail(ident):
            (self.runs / "orchestration" / ("snapshot-" + ident)).unlink()
            raise ProviderError("ownership_unknown", "could not stop provider")

        with patch("shared_turn.sweep", side_effect=fail):
            key = self.submit("owner")["task_id"]
            self.assertTrue(self.wait(key)["quarantined"])
        with self.assertRaises(ValueError), self.parent_command():
            self.fail()
        self.s.close()
        with patch("orchestrate.sweep", side_effect=ProviderError("ownership_unknown", "still active")):
            self.s = self.service(orchestrator=True, routing=str(self.path))
        with self.assertRaises(ValueError), self.parent_command():
            self.fail()
        self.s.close()
        self.s = self.service(orchestrator=True, routing=str(self.path))
        with self.parent_command():
            pass
        self.assertEqual(self.wait(key)["status"], "unknown")
        self.control(key, "replan")
        self.assertEqual(self.wait(key)["status"], "verified")

    def test_transitive_read_prerequisite_is_checked_before_launch(self):
        first = self.submit("base", paths=["README.md", "notes.txt"])["task_id"]
        self.wait(first, "verified")
        self.control(first, "confirm")
        middle = self.submit("intermediate", depends_on=[first])["task_id"]
        self.wait(middle, "verified")
        self.control(middle, "confirm")
        (self.workspace / "notes.txt").write_text("no longer the original input")
        last = self.submit("join", depends_on=[middle])["task_id"]
        result = self.wait(last)
        self.assertEqual(result["status"], "stale")
        self.assertNotIn("launched_at", result["attempts"][0])
        self.assertFalse(self.s.call("task_status", {"plan_id": "demo"})["completed"])

    def test_scoped_question_does_not_wait_for_a_lease_and_busy_proposal_survives(self):
        import shared_turn
        from shared_lease import WorkspaceBusy

        lease = shared_turn.child_lease
        provider_turn = Reviewer.turn

        def unavailable(*args, **kwargs):
            if kwargs.get("scoped"):
                raise WorkspaceBusy("busy")
            return lease(*args, **kwargs)

        def question(*args, **kwargs):
            report, session, elapsed = provider_turn(*args, **kwargs)
            report.update(status="needs_input", questions=["Clarify?"], edits=[])
            return report, session, elapsed

        with patch("shared_turn.child_lease", unavailable):
            with patch.object(Reviewer, "turn", question):
                key = self.submit("question", capability="implementation", parallel=True)["task_id"]
                task = self.wait(key)
                self.assertEqual(task["status"], "needs_input")
                self.assertEqual(task["attempts"][0]["report"]["questions"], ["Clarify?"])
            self.control(key, "reply", "Add the line")
            task = self.wait(key)
            self.assertEqual(task["error_kind"], "publication_busy")
            self.assertIn("edited", task["attempts"][1]["report"]["edits"][0]["new"])
        self.assertEqual((self.workspace / "README.md").read_text(), "hello\n")
        self.assertFalse((self.s.store / "orchestration/blobs").exists())

    def test_quarantine_immediately_before_publication_prevents_writes(self):
        import scoped_edits
        publish = scoped_edits.publish

        def quarantine(*args):
            self.s.coordinator.pool.quarantine = True
            return publish(*args)

        with patch.object(scoped_edits, "publish", quarantine):
            key = self.submit("proposal", capability="implementation", parallel=True)["task_id"]
            task = self.wait(key)
        self.assertEqual(task["error_kind"], "workspace_quarantined")
        self.assertEqual(task["status"], "failed")
        self.assertNotIn("publishing", task["attempts"][0])
        self.assertIn("edits", task["attempts"][0]["report"])
        self.assertEqual((self.workspace / "README.md").read_text(), "hello\n")

    def test_long_search_does_not_block_status_or_other_reads(self):
        from concurrent.futures import ThreadPoolExecutor

        import parent_discovery
        original = parent_discovery.search_files
        entered, release = threading.Event(), threading.Event()

        def search(*args, **kwargs):
            entered.set()
            if not release.wait(10):
                raise TimeoutError()
            return original(*args, **kwargs)

        with patch.object(parent_discovery, "search_files", search), ThreadPoolExecutor(3) as pool:
            job = pool.submit(self.s.call, "search", {"query": "hello"})
            try:
                self.assertTrue(entered.wait(3))
                status = pool.submit(self.s.call, "task_status", {})
                read = pool.submit(self.s.call, "read", {"path": "README.md"})
                self.assertEqual(status.result(timeout=3)["tasks"], [])
                self.assertEqual(read.result(timeout=3)["content"], "hello\n")
            finally:
                release.set()
            self.assertEqual(job.result(timeout=3)["matches"][0]["path"], "README.md")
        self.assertFalse(list((self.runs / "orchestration").glob("reader-*")))

    def test_parent_paging_is_independent_of_task_budget_and_checks_contents(self):
        target = self.workspace / "train.py"
        target.write_text("a" * (3 * 1024 * 1024 - 1) + "🧪後続")
        first = self.s.call("read", {"path": "train.py"})
        self.assertEqual(first["next_offset"], 32768)
        cursor = {"path": "train.py", "sha256": first["sha256"], "offset": 3 * 1024 * 1024 - 1}
        self.assertEqual(self.s.call("read", cursor)["content"], "🧪後続")
        target.write_text("changed")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.s.call("read", cursor)
        inner = self.workspace / "inner"
        subprocess.run(["git", "init", "-q", str(inner)], check=True)
        (inner / "train.log").write_text("private")
        for action in ("read", "read_artifact"):
            with self.assertRaises(ValueError):
                self.s.call(action, {"path": "inner/train.log"})

    def test_oversized_or_empty_directory_never_starts_or_installs_a_provider(self):
        from shared_workspace import READ_BYTES
        docs = self.workspace / "docs"
        docs.mkdir()
        with patch.object(self.s, "binary", side_effect=AssertionError("provider requested")) as binary:
            for key in ("empty", "large"):
                if key == "large":
                    with (docs / "large.pdf").open("wb") as stream:
                        stream.truncate(READ_BYTES + 1)
                job = self.submit(key, paths=["docs"])["task_id"]
                result = self.wait(job)
                self.assertEqual(result["status"], "failed")
                self.assertIn("delegate_list", result["error"])
                self.assertNotIn("process_id", result["attempts"][0])
            binary.assert_not_called()

    def test_question_before_publication_uses_the_actual_before_image_on_reply(self):
        turn = Reviewer.turn

        def question(*args, **kwargs):
            report, session, elapsed = turn(*args, **kwargs)
            report.update(status="needs_input", questions=["Use revised text?"], edits=[])
            return report, session, elapsed

        with patch.object(Reviewer, "turn", question):
            key = self.submit("question", capability="implementation", parallel=True)["task_id"]
            self.assertEqual(self.wait(key)["status"], "needs_input")
        (self.workspace / "README.md").write_text("written by parent\n")
        self.control(key, "reply", "Use revised baseline")
        result = self.wait(key)
        self.assertEqual(result["status"], "verified", result.get("error"))
        self.assertEqual(result["original"], result["attempts"][1]["before"])
        self.assertNotEqual(result["original"], result["attempts"][0]["before"])
        self.assertEqual(self.control(key, "confirm")["status"], "completed")

    def test_cleanup_matches_the_interrupted_run_and_directory_only(self):
        from shared_turn import recover_home

        with self.hold_provider() as started:
            key = self.submit("interrupted")["task_id"]
            started()
            state = self.s.coordinator.path
            saved = json.loads(state.read_bytes())
            attempt = saved["tasks"][key]["attempts"][-1]
            self.assertNotIn("temporary_home", self.wait(key, "running")["attempts"][-1])
            home = attempt["temporary_home"]
            name = home["name"]
            private = self.worker_home / name
            self.assertTrue((private / "input/source/README.md").exists())
        self.wait(key)
        self.s.close()
        self.assertFalse(private.exists())
        # Re-create the recorded crash state without touching the user's HOME.
        private.mkdir()
        untouched = self.worker_home / ".team-unrelated"
        untouched.mkdir()
        (untouched / "keep").touch()
        (private / "link").symlink_to(untouched)
        info = private.stat()
        home.update(dev=info.st_dev, ino=info.st_ino)
        previous = attempt["run_id"]
        attempt["run_id"] = "different"
        recover_home(self.s, attempt["process_id"], attempt)
        self.assertTrue(private.exists())
        attempt["run_id"] = previous
        home["ino"] += 1
        with self.assertRaises(ValueError):
            recover_home(self.s, attempt["process_id"], attempt)
        self.assertTrue(private.exists())
        home["ino"] -= 1
        state.write_text(json.dumps(saved))
        with patch("orchestrate.sweep", side_effect=ProviderError("ownership_unknown", "still active")):
            self.s = self.service(orchestrator=True, routing=str(self.path))
        self.assertTrue(private.exists())
        self.s.close()
        self.s = self.service(orchestrator=True, routing=str(self.path))
        self.assertFalse(private.exists())
        self.assertTrue((untouched / "keep").is_file())
        self.assertEqual(self.wait(key)["status"], "unknown")

    def test_direct_writer_does_not_replace_a_more_recent_parent_login(self):
        # Only synthetic fixture credentials are used.
        turn = Delegate.turn
        parent = self.worker_home / ".claude/.credentials.json"
        current = '{"synthetic":"new parent"}'

        def refresh(peer, *args, **kwargs):
            parent.write_text(current)
            (peer.home / ".claude/.credentials.json").write_text('{"synthetic":"old child"}')
            peer.sync_credentials()
            self.assertEqual(parent.read_text(), current)
            return turn(peer, *args, **kwargs)

        with patch.object(Delegate, "turn", refresh):
            key = self.submit("login", capability="implementation", task="mode=write")["task_id"]
            result = self.wait(key)
        self.assertEqual(result["status"], "verified", result.get("error"))
        self.assertEqual(parent.read_text(), current)

    def test_reused_catalog_peer_adopts_the_login_that_won_a_refresh_race(self):
        peer = self.s.installer("claude")
        name = ".claude/.credentials.json"
        current = '{"synthetic":"recent parent"}'
        (self.worker_home / name).write_text(current)
        (peer.home / name).write_text('{"synthetic":"outdated catalog"}')
        peer.sync_credentials()
        self.assertEqual((self.worker_home / name).read_text(), current)
        peer.ensure(threading.Event())
        self.assertEqual((peer.home / name).read_text(), current)

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "The real stdio server needs mcp==1.26.0")
    def test_stdio_parent_tools_while_a_captured_investigation_runs(self):
        import asyncio

        import test_delegate_service as fixtures
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from orchestrate import Coordinator

        self.s.close()
        self.short_socket_dir = fixtures.Transport.short_socket_dir.__get__(self)
        fixtures.Transport.serve(self, orchestrator=True, routing=str(self.path))
        docs = self.workspace / "docs/benchmark-plan-tex"
        docs.mkdir(parents=True)
        (docs / "methods.tex").write_text("測定時間\n")
        proc = self.runs / "live/processes"
        proc.mkdir(exist_ok=True)
        log = "/runs/live/processes/cell64.log"
        (proc / "cell64.json").write_text(json.dumps({"name": "cell64", "log": log, "exit_code": 1}))
        (proc / "cell64.log").write_text("異常終了\n")
        import inbox
        (self.runs / "prompt.txt").write_text(inbox.INTERACTIVE_PROMPT)
        paths = self.root / "delegate-paths.json"
        paths.write_text(json.dumps({"runs": str(self.runs)}))
        params = StdioServerParameters(command=sys.executable, args=[str(fixtures.RUNTIME / "delegate_mcp.py")],
                                       env={"AGENTRUN_ROLE": "orchestrator",
                                            "AGENTRUN_DELEGATE_PATHS": str(paths),
                                            "AGENTRUN_DELEGATE_RUNTIME": str(self.socket_dir)})
        waiting = threading.Event()
        catalog, release = threading.Event(), threading.Event()
        request = Coordinator.call

        def refresh(service, args):
            self.assertTrue(args["refresh"])
            catalog.set()
            self.assertTrue(release.wait(10), "Parent could not work while the catalog was refreshing")
            return {"agents": []}

        def observe(coordinator, action, args):
            if action == "task_wait":
                waiting.set()
            return request(coordinator, action, args)

        async def exercise():
            async with (stdio_client(params) as (reader, writer),
                        ClientSession(reader, writer) as session):
                await session.initialize()
                names = {tool.name for tool in (await session.list_tools()).tools}
                self.assertTrue({"delegate_list", "delegate_search", "delegate_process", "delegate_wait_any"} <= names)

                async def call(action, **args):
                    reply = await session.call_tool(f"delegate_{action}", args)
                    self.assertFalse(reply.isError, reply.content)
                    return json.loads(reply.content[0].text)

                refreshing = asyncio.create_task(call("agents", refresh=True))
                try:
                    self.assertTrue(await asyncio.to_thread(catalog.wait, 5))
                    self.assertTrue((await call("policy"))["hooks_ready"])
                    self.assertFalse(refreshing.done())
                finally:
                    release.set()
                self.assertEqual((await refreshing)["agents"], [])

                with self.hold_provider() as started:
                    job = await call("task", capability="investigation", task="Look at chapters",
                                     paths=["README.md", "docs/benchmark-plan-tex"])
                    started()
                    key = job["task_id"]
                    # The same MCP session must still process tools during a long wait.
                    pending = asyncio.create_task(call("task_wait", task_ids=[key], timeout=10))
                    changes = asyncio.create_task(call("wait_any", timeout=10))
                    self.assertTrue(await asyncio.to_thread(waiting.wait, 5))
                    chapter = "docs/benchmark-plan-tex/methods.tex"
                    entries = await call("list", path="docs", recursive=True)
                    self.assertEqual(entries["entries"][0]["path"], chapter)
                    hits = await call("search", path="docs", query="時間")
                    self.assertEqual(hits["matches"][0]["path"], chapter)
                    result = await call("process", name="cell64")
                    self.assertEqual(result["exit_code"], 1)
                    self.assertEqual(result, await call("read_artifact", path=log))
                    self.assertFalse(pending.done(), "MCP blocked parent calls until task_wait timed out")
                    self.assertFalse(changes.done(), "Cross-service wait returned during an active task")
                    inbox.put(self.runs / "live", "process", "cell64 ended", process="cell64", exit_code=1)
                    self.assertTrue((await changes)["inbox_pending"])
                    self.assertFalse(pending.done())
                    inbox.take(self.runs / "live", "hook-midturn")
                waited = await pending
                self.assertFalse(waited["timed_out"])
                self.assertEqual(waited["attention_ids"], [key])
                self.assertEqual((await call("wait_any"))["attention"][0]["id"], key)
                self.assertEqual((await call("task_result", task_id=key))["status"], "verified")
                self.assertFalse((await call("wait_any"))["attention"])
                confirmed = await call("task_control", task_id=key, operation="confirm", message="Checked inputs")
                self.assertEqual(confirmed["status"], "completed")

        with patch.object(Coordinator, "call", observe), patch.object(fixtures.delegate.Delegations, "agents", refresh):
            asyncio.run(exercise())
