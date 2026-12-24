"""Exercise grants through the actual task coordinator, preflight and MCP server, without remote models."""
import asyncio
import importlib.util
import json
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from test_orchestrate import Configured, Reviewer

# isort: split

import input_grants
import research_data
import research_web
import routing
import task_pool
from review_snapshot import canonical, digest

CITATION = "https://doi.org/10.1234/example"


def sample_search(packet):
    return {"results": [{"url": CITATION, "title": "Example"}]}


@unittest.skipUnless(importlib.util.find_spec("mcp"), "Run with uv --with mcp==1.26.0 for MCP lifecycle tests")
class Research(Configured):
    def setUp(self):
        import review_inputs

        super().setUp()
        self.data = self.root / "dataset"
        self.data.mkdir()
        self.file = self.data / "split.tsv"
        self.file.write_text("name\tcount\nsensitive-unpublished\t3\n")
        self.launch = self.runs / "launch.json"
        self.launch.write_text(json.dumps({"binds": [f"/private/hidden:{self.data}/:ro", "/other:/runs:ro"]}))
        self.readers = []
        test = self
        original = Reviewer.turn

        def turn(peer, directory, prompt, schema, *args, **kwargs):
            if not peer.input_grants and "ask-input" in prompt:
                return dict(status="needs_input", summary="Need data", questions=["Show split"],
                            commands_run=[], artifacts=[], notes=""), str(uuid.uuid4()), .2
            if not peer.input_grants:
                return original(peer, directory, prompt, schema, *args, **kwargs)
            server = review_inputs.server(directory, peer.input_grants)
            names = {tool.name for tool in asyncio.run(server.list_tools())}
            test.assertFalse(peer.input_access["shell_enabled"])
            test.assertIn("capsule-input", prompt)
            test.assertNotIn("/private/hidden", prompt)
            test.assertNotIn("sensitive-unpublished", prompt)
            test.readers.append((peer.provider, names, prompt))
            if "web_search" in names:
                test.assertFalse({"list_data", "read_data"} & names)
                test.assertFalse((directory / "source").exists())
                test.assertEqual(json.loads((directory / "manifest.json").read_text()), {})
                if "no-tools" not in prompt:
                    with patch.object(research_web, "_run", side_effect=sample_search):
                        result = asyncio.run(server.call_tool("web_search", {"query": "example"}))
                        test.assertIn(CITATION, str(result))
            elif "skip-dataset" not in prompt:
                test.assertFalse({"web_search", "web_fetch"} & names)
                test.assertTrue({"list_data", "read_data"} <= names)
                result = asyncio.run(server.call_tool("read_data", {"path": str(test.file)}))
                test.assertIn("sensitive-unpublished", str(result))
                if "change-before-publication" in prompt:
                    test.file.write_text("changed")
            report = dict(status="done", summary="Checked", questions=[])
            if "bad-enum" in prompt:
                report["status"] = "sensitive-unpublished"
            if prompt.startswith("Propose scoped"):
                revalidation = "Revalidate the existing edits" in prompt
                expected = "replaced" if revalidation else "uncommitted\n"
                if (directory / "reference").is_dir():
                    test.assertEqual((directory / "reference/notes.txt").read_text(), expected)
                report.update(edits=[] if revalidation else [dict(path="README.md", old="hello", new="updated")])
            else:
                report.update(commands_run=[], artifacts=[], notes="")
            return report, str(uuid.uuid4()), .2

        self.enterContext(patch.object(Reviewer, "turn", turn))

    def lookup(self, request, **options):
        task = self.submit(request, capability="literature", paths=[], **options)
        self.assertEqual(task["workspace_mode"], "public_research")
        return self.wait(task["task_id"])

    def test_three_parents_by_three_specialists_from_public_citation_to_review(self):
        import inbox
        from test_orchestrate import MODELS, Matrix

        (self.runs / "prompt.txt").write_text(inbox.INTERACTIVE_PROMPT)
        for parent in MODELS:
            self.s.close()
            (self.runs / "session.json").write_text(json.dumps(dict(agent=parent, run_id="r1")))
            self.s = self.service(worker_agent=parent, orchestrator=True, routing=str(self.path))
            Matrix.parent(self, parent)
            for child, model in MODELS.items():
                with self.subTest(parent=parent, child=child):
                    self.policy["profiles"]["primary"] = dict(agent=child, model=model)
                    self.update()
                    plan = parent + "-" + child
                    target = self.workspace / "README.md"
                    target.write_text("hello\n")
                    paper = self.lookup("lit-" + plan, task="Public citations", plan_id=plan)
                    self.assertEqual(paper["status"], "verified", paper.get("error"))
                    self.assertEqual(self.control(paper["task_id"], "confirm", CITATION)["status"], "completed")
                    dataset = self.submit("data-" + plan, plan_id=plan, paths=[], reference_paths=[str(self.file)],
                                          depends_on=[paper["task_id"]])["task_id"]
                    result = self.wait(dataset)
                    self.assertEqual(result["status"], "verified", result.get("error"))
                    self.assertIn(CITATION, self.readers[-1][2])
                    self.assertEqual(self.control(dataset, "confirm", "TSV format")["status"], "completed")
                    task = self.submit("writer-" + plan, plan_id=plan, capability="implementation", parallel=True,
                                       reference_paths=["notes.txt", str(self.file)], depends_on=[dataset])["task_id"]
                    result = self.wait(task)
                    self.assertEqual(result["status"], "verified", result.get("error"))
                    self.assertEqual([provider for provider, _, _ in self.readers[-3:]], [child] * 3)
                    self.assertIn("TSV format", self.readers[-1][2])
                    self.assertEqual([a["phase"] for a in result["attempts"]], ["work", "review"])
                    self.assertFalse(result["attempts"][-1].get("input_access", {}).get("additional_tools"))
                    self.assertNotIn("sensitive-unpublished", json.dumps(result))
                    self.assertEqual(self.control(task, "confirm")["status"], "completed")
                    self.assertEqual(target.read_text(), "updated\n")

    def test_public_lookup_each_provider_then_confirm_and_consume(self):
        for profile in ("primary", "writer", "other"):
            result = self.lookup(profile, override=profile, reason="Different public source", task="Find papers")
            self.assertEqual(result["status"], "verified", result.get("error"))
            self.assertEqual(result["public_lookups"], {"searches": 1, "fetches": 0})
            self.assertIn(CITATION, result["attempts"][-1]["web_sources"]["sources"])
            self.assertEqual(self.control(result["task_id"], "confirm", CITATION)["status"], "completed")
        self.assertEqual({p[0] for p in self.readers}, {"claude", "antigravity", "codex"})
        dep = self.submit("local", depends_on=[result["task_id"]], reference_paths=[str(self.file)])
        self.assertEqual(self.wait(dep["task_id"])["status"], "verified")
        self.assertIn(CITATION, self.readers[-1][-1])

    def test_cli_mcp_round_trip_reuses_receipts_and_adds_inputs_before_confirmation(self):
        import delegate_mcp
        import test_delegate_service as fixtures

        self.s.close()
        self.short_socket_dir = fixtures.Transport.short_socket_dir.__get__(self)
        fixtures.Transport.serve(self, orchestrator=True, routing=str(self.path))
        cli = fixtures.Transport.cli.__get__(self)
        with patch.object(delegate_mcp.client, "RUNTIME", self.socket_dir):
            self.assertEqual(delegate_mcp.delegate_policy()["research"],
                             json.loads(cli("policy").stdout)["research"])
            first = json.loads(cli("task", "--plan-id", "demo", "--task", "Lookup", "--capability",
                                   "literature").stdout)
            repeated = delegate_mcp.delegate_task("Lookup", "literature", plan_id="demo")
            self.assertEqual(repeated["task_id"], first["task_id"])
            self.assertTrue(repeated["repeated"])
            public = first["task_id"]
            delegate_mcp.delegate_task_wait([public], timeout=20)
            self.assertEqual(delegate_mcp.delegate_task_result(public)["public_lookups"]["searches"], 1)
            cli("task-control", public, "confirm", "--message", CITATION)
            request = delegate_mcp.delegate_task("ask-input", "investigation", paths=["README.md"],
                                                  depends_on=[public], plan_id="demo")
            key = request["task_id"]
            delegate_mcp.delegate_task_wait([key], timeout=20)
            self.assertEqual(delegate_mcp.delegate_task_result(key)["status"], "needs_input")
            delegate_mcp.delegate_task_control(key, "reply", "File selected", reference_paths=[str(self.file)])
            again = cli("task-control", key, "reply", "--message", "File selected", "--reference", str(self.file))
            self.assertTrue(json.loads(again.stdout)["repeated"])
            delegate_mcp.delegate_task_wait([key], timeout=20)
            result = json.loads(cli("task-result", key).stdout)
            self.assertEqual(result["status"], "verified", result.get("error"))
            self.assertEqual(result["observations"]["data_files"], 1)
            self.assertNotIn("sensitive-unpublished", json.dumps(result))
            self.assertEqual(delegate_mcp.delegate_task_control(key, "confirm", "Verified")["status"], "completed")

            missing = delegate_mcp.delegate_task("Check the schema", "investigation", paths=["README.md"],
                                                reference_paths=[str(self.data / "moved")], plan_id="demo")
            key = missing["task_id"]
            delegate_mcp.delegate_task_wait([key], timeout=20)
            self.assertEqual(delegate_mcp.delegate_task_result(key)["status"], "failed")
            cli("task-control", key, "replan", "--clear-references", "--message", "Use the README alone")
            delegate_mcp.delegate_task_wait([key], timeout=20)
            result = delegate_mcp.delegate_task_result(key)
            self.assertEqual(result["status"], "verified", result.get("error"))
            self.assertNotIn("references", result)

    def test_distinguish_optional_mount_selection_from_inspection(self):
        key = self.submit("optional", task="skip-dataset", reference_paths=[str(self.file)])["task_id"]
        result = self.wait(key)
        self.assertEqual(result["status"], "verified", result.get("error"))
        self.assertEqual(result["references"]["data"], 1)
        self.assertEqual(result["observations"], {"data_files": 0, "data_directories": 0})
        self.assertIn("No optional mounted data was inspected", result["warning"])

    def test_no_private_evidence_or_dependencies_and_no_verification_without_sources(self):
        for options in (dict(paths=["README.md"]), dict(paths=[], reference_paths=[str(self.file)]),
                        dict(paths=[], reference_paths=["notes.txt"]), dict(paths=[], evidence_paths=["README.md"])):
            with self.assertRaises(ValueError):
                self.submit("bad", capability="literature", **options)
        first = self.submit("local")
        with self.assertRaisesRegex(ValueError, "public briefs"):
            self.lookup("bad", depends_on=[first["task_id"]])
        result = self.lookup("without", task="no-tools")
        self.assertEqual((result["status"], result.get("error_kind")), ("failed", "no_public_sources"))
        self.assertEqual(result["attempts"][-1]["report"]["summary"], "Checked")
        self.policy["execution"]["web_research"] = False
        self.update()
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.lookup("revoked")

    def test_research_can_finish_and_be_confirmed_while_a_writer_has_a_lease(self):
        writer = self.submit("writer", capability="implementation", task="mode=write-hang")
        self.wait(writer["task_id"], "running", launched=True)
        result = self.lookup("public", task="Search public sources")
        self.assertEqual(result["status"], "verified", result.get("error"))
        self.assertNotEqual(result["next_action"], "defer_verification")
        self.assertEqual(self.control(result["task_id"], "confirm", CITATION)["status"], "completed")
        data = self.submit("mounted", paths=[], reference_paths=[str(self.file)])
        current = self.wait(data["task_id"])
        self.assertEqual(current["workspace_mode"], "mounted_data")
        self.assertEqual(current["observations"]["data_files"], 1)
        self.assertNotEqual(current["next_action"], "defer_verification")
        self.assertEqual(self.control(data["task_id"], "confirm")["status"], "completed")
        self.assertEqual(self.s.call("task_status", {"task_id": writer["task_id"]})["status"], "running")
        self.control(writer["task_id"], "cancel")
        self.wait(writer["task_id"])

    def test_independent_workspace_edit_inputs_and_audit_do_not_inherit_data_tools(self):
        key = self.submit("parallel", capability="implementation", parallel=True,
                          reference_paths=["notes.txt", str(self.file)])["task_id"]
        result = self.wait(key)
        self.assertEqual(result["status"], "verified", result.get("error"))
        self.assertEqual(len(self.readers), 1)
        self.assertEqual(result["paths"], ["README.md"])
        self.assertEqual((self.workspace / "README.md").read_text(), "updated\n")
        self.assertEqual((self.workspace / "notes.txt").read_text(), "uncommitted\n")
        self.assertEqual(result["attempts"][-1]["phase"], "review")
        self.assertNotIn("sensitive-unpublished", self.s.coordinator.path.read_text())
        (self.workspace / "notes.txt").write_text("replaced")
        stale = self.control(key, "confirm")
        self.assertEqual((stale["status"], stale["next_action"]), ("stale", "replan"))
        with self.assertRaisesRegex(ValueError, "Replan"):
            self.control(key, "recheck")
        self.control(key, "replan", "Review the new references and keep sound edits")
        self.assertEqual(self.wait(key)["status"], "verified")
        self.assertEqual(self.control(key, "confirm")["status"], "completed")
        self.assertTrue(self.control(key, "confirm")["repeated"])
        self.assertEqual((self.workspace / "README.md").read_text(), "updated\n")

    def test_old_confirmation_receipt_replays_after_upgrade(self):
        key = self.submit("old")["task_id"]
        self.assertEqual(self.wait(key)["status"], "verified")
        args = dict(task_id=key, operation="confirm", message="Verified with older service")
        legacy = "auto-" + digest(canonical(["task_control", args]))
        first = self.s.call("task_control", dict(args, request_id=legacy))
        self.assertEqual(first["status"], "completed")
        self.assertTrue(self.s.call("task_control", args)["repeated"])

    def test_new_generation_can_reuse_the_same_confirmation_message(self):
        key = self.submit("input", reference_paths=["notes.txt"])["task_id"]
        result = self.wait(key)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["observations"]["workspace_files"], 1)
        (self.workspace / "notes.txt").write_text("second version\n")
        self.assertEqual(self.control(key, "confirm")["status"], "stale")
        self.control(key, "replan", "Reinspect changes")
        self.assertEqual(self.wait(key)["status"], "verified")
        self.assertEqual(self.control(key, "confirm")["status"], "completed")
        self.assertTrue(self.control(key, "confirm")["repeated"])

    def test_joint_changes_revalidate_current_target_and_references_before_audit(self):
        key = self.submit("joint", capability="implementation", parallel=True,
                          reference_paths=["notes.txt", str(self.file)])["task_id"]
        self.assertEqual(self.wait(key)["status"], "verified")
        target = self.workspace / "README.md"
        target.write_text("updated\nparent contribution\n")
        (self.workspace / "notes.txt").write_text("replaced")
        stale = self.control(key, "confirm")
        self.assertEqual(stale["next_action"], "replan")
        self.control(key, "replan", "I checked the updated target. Revalidate both.")
        result = self.wait(key)
        self.assertEqual(result["status"], "verified", result.get("error"))
        self.assertEqual([a["phase"] for a in result["attempts"]], ["work", "review", "work", "review"])
        self.assertEqual(self.control(key, "confirm")["status"], "completed")
        self.assertEqual(target.read_text(), "updated\nparent contribution\n")

    def test_add_reference_to_reply_and_keep_metadata_private(self):
        key = self.submit("input", task="ask-input")["task_id"]
        self.assertEqual(self.wait(key)["status"], "needs_input")
        self.s.call("task_control", dict(task_id=key, operation="reply", message="See data",
                                        reference_paths=[str(self.file)]))
        result = self.wait(key)
        self.assertEqual((result["status"], len(result["attempts"])), ("verified", 2))
        self.assertEqual(result["paths"], ["README.md"])
        self.assertNotIn("support", result)
        self.assertNotIn("accessed", json.dumps(result))
        self.assertNotIn("private/hidden", json.dumps(result))
        self.assertEqual(result["observations"]["data_files"], 1)

    def test_investigation_mounted_alias_on_reply_and_replan(self):
        key = self.submit("alias", task="ask-input")["task_id"]
        self.assertEqual(self.wait(key)["status"], "needs_input")
        args = dict(task_id=key, operation="reply", message="More data", paths=[str(self.file)])
        self.s.call("task_control", args)
        # CLI clients before and after the alias normalize to a single receipt.
        self.assertTrue(self.s.call("task_control", dict(task_id=key, operation="reply",
                        message="More data", reference_paths=[str(self.file)]))["repeated"])
        self.assertEqual(self.wait(key)["status"], "verified")
        self.file.write_text("name\tcount\nsensitive-unpublished\t5\n")
        self.assertEqual(self.control(key, "confirm")["status"], "stale")
        self.s.call("task_control", dict(task_id=key, operation="replan", message="Refresh the dataset",
                                         paths=[str(self.file)]))
        result = self.wait(key)
        self.assertEqual(result["workspace_mode"], "mounted_data")
        self.assertEqual(result["status"], "verified", result.get("error"))
        self.assertIn("sampling", result["warning"])
        self.assertEqual(self.control(key, "confirm")["status"], "completed")

    def test_mounted_dataset_after_citation_still_requires_an_observation(self):
        source = self.lookup("source")["task_id"]
        self.assertEqual(self.control(source, "confirm", "See DOI 10.1234/example")["status"], "completed")
        for token in ("skip-dataset", "read-dataset"):
            key = self.submit(token, paths=[str(self.file)], task=token, depends_on=[source])["task_id"]
            result = self.wait(key)
            self.assertEqual(result["workspace_mode"], "mounted_data")
            if token == "skip-dataset":
                self.assertEqual(result["error_kind"], "no_data_observed")
            else:
                self.assertEqual(result["status"], "verified", result.get("error"))
                self.assertIn("10.1234/example", self.readers[-1][-1])
                self.assertEqual(self.control(key, "confirm")["status"], "completed")

    def test_local_dependency_does_not_replace_data_inspection(self):
        source = self.submit("local")["task_id"]
        self.assertEqual(self.wait(source)["status"], "verified")
        self.assertEqual(self.control(source, "confirm")["status"], "completed")
        key = self.submit("data", paths=[str(self.file)], task="skip-dataset", depends_on=[source])["task_id"]
        self.assertEqual(self.wait(key)["error_kind"], "no_data_observed")

    def test_empty_data_lookup_and_untrusted_malformed_report_are_not_proof(self):
        for token, kind in (("skip-dataset", "no_data_observed"), ("bad-enum", "invalid_output")):
            key = self.submit(token, task=token, paths=[str(self.file)])["task_id"]
            result = self.wait(key)
            self.assertEqual((result["status"], result["error_kind"]), ("failed", kind))
            self.assertNotIn("sensitive-unpublished", json.dumps(result))

    def test_dataset_change_prevents_publication(self):
        key = self.submit("parallel", capability="implementation", parallel=True,
                          task="change-before-publication", reference_paths=[str(self.file)])["task_id"]
        result = self.wait(key)
        self.assertEqual(result["status"], "stale", result.get("error"))
        self.assertEqual((self.workspace / "README.md").read_text(), "hello\n")
        self.assertEqual(len(result["attempts"]), 1)

    def test_mounted_reads_all_providers_explicit_investigation_paths_and_revocation(self):
        description = self.s.call("policy", {})["research"]
        self.assertEqual(description["data_mounts"], [str(self.data)])
        for profile in ("writer", "other", "primary"):
            task = self.submit(profile, override=profile, reason="Read format", paths=[str(self.file)])
            result = self.wait(task["task_id"])
            self.assertEqual(result["status"], "verified", result.get("error"))
            self.assertEqual(result["paths"], [])
            self.assertEqual(result["references"]["data"], 1)
            self.assertNotIn("sensitive-unpublished", json.dumps(result))
        self.launch.write_text('{"binds":[]}')
        self.assertEqual(self.control(task["task_id"], "confirm")["status"], "stale")

    def test_data_changed_after_confirmation_cannot_authorize_later_task(self):
        key = self.submit("input", reference_paths=[str(self.file)])["task_id"]
        self.assertEqual(self.wait(key)["status"], "verified")
        self.assertEqual(self.control(key, "confirm")["status"], "completed")
        self.file.write_text("name\tcount\nsensitive-unpublished\t4\n")
        next_task = self.submit("dependent", depends_on=[key], capability="implementation", parallel=True)
        self.assertEqual(self.wait(next_task["task_id"])["status"], "stale")
        self.assertEqual((self.workspace / "README.md").read_text(), "hello\n")

    def test_slow_external_recheck_does_not_block_other_tasks_or_use_cached_results(self):
        key = self.submit("slow", paths=[str(self.file)])["task_id"]
        self.assertEqual(self.wait(key)["status"], "verified")
        entered, release = threading.Event(), threading.Event()
        original = research_data.matches

        def slow(*args):
            entered.set()
            self.assertTrue(release.wait(15))
            return original(*args)

        with patch.object(research_data, "matches", side_effect=slow) as check, \
                ThreadPoolExecutor(max_workers=2) as threads:
            approval = threads.submit(self.control, key, "confirm")
            try:
                self.assertTrue(entered.wait(5))
                status = threads.submit(self.s.call, "task_status", dict(task_id=key)).result(3)
                self.assertEqual(status["status"], "verified")
                pending = threads.submit(self.submit, "separate", capability="literature", paths=[]).result(3)
                self.file.write_text("changed after sampling")
            finally:
                release.set()
            self.assertEqual(approval.result(5)["status"], "stale")
            self.assertEqual(check.call_count, 1)
            self.assertEqual(self.wait(pending["task_id"])["status"], "verified")

    def test_refuses_unmounted_private_paths_and_audit_grants(self):
        for path in (str(self.root / "other"), "../project", str(self.data / ".env"), "/etc/passwd",
                     str(self.data) + "/../dataset/split.tsv", "/workspace/README.md"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.submit("bad", reference_paths=[path])
        with self.assertRaisesRegex(ValueError, "evidence_paths"):
            self.submit("bad", capability="code_review", reference_paths=[str(self.file)])
        self.assertFalse(self.s.coordinator.tasks)

    def test_compatible_older_policy_does_not_reenable_a_disabled_rule(self):
        self.assertTrue(self.s.call("policy", {})["research"]["literature_available"])
        next(r for r in self.policy["rules"] if r["id"] == "literature")["enabled"] = False
        self.update()
        self.assertFalse(self.s.call("policy", {})["research"]["literature_available"])
        self.policy["classification"].pop("literature")
        self.policy["rules"] = [r for r in self.policy["rules"] if r["id"] != "literature"]
        self.policy["execution"].pop("web_research", None)
        self.update()
        self.assertEqual(routing.Policy(self.path).resolve("literature")["agent"], "claude")
        self.policy["rules"][-1]["enabled"] = False
        self.update()
        with self.assertRaises(ValueError):
            routing.Policy(self.path).resolve("literature")


class IndependentScheduling(unittest.TestCase):
    def test_only_public_jobs_can_pass_a_waiting_writer(self):
        pool = task_pool.TaskPool()
        started, release = {}, threading.Event()
        self.addCleanup(release.set)

        def add(key, access, independent=False):
            started[key] = threading.Event()
            def run(stop):
                started[key].set()
                release.wait(5)
            pool.submit(key, {"access": access}, 3, run, lambda *args: None, independent=independent)

        add("read", "read")
        add("writer", "write")
        add("other", "read")
        add("lookup", "read", True)
        self.assertTrue(started["lookup"].wait(2))
        self.assertFalse(started["writer"].is_set())
        self.assertFalse(started["other"].is_set())
        with self.assertRaises(ValueError):
            add("blocked", "write", True)
        release.set()
        self.assertTrue(started["other"].wait(2))

    def test_invalid_grant_does_not_register_a_server(self):
        from pathlib import Path
        for content in (b'{"version":1,"web":true,"data":{}}', b'{"version":1,"web":false}',
                        b'{"version":1,"web":true,"other":true}'):
            with self.assertRaises(ValueError):
                input_grants.register(None, Path("/a/one"), Path("/a/input"), raw=content)
