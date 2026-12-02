"""v1.0.1: cross-review fixes from the v1.0.0 review (group G5-review).

Each test pins one finding: the scenario the review described no longer happens.
Ported from the local-backend branch (tests/test_fix_g5_review.py) to the v1.0.0 layout.
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import test_cross_review as base  # noqa: E402 -- also puts runtime/agentrun on sys.path

import review  # noqa: E402
import review_launch  # noqa: E402
import review_snapshot  # noqa: E402
import review_view  # noqa: E402

RUNTIME = base.RUNTIME


def git(repo, *args, env=None):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          env=env).stdout


class Repository(unittest.TestCase):
    """A committed repository and a run folder with a brief, for capture() and the launcher."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="v101-g5 ")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "config", "user.name", "Test")
        (self.repo / "code.py").write_text("value = 1\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "base")
        self.head = git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.run = self.root / "run"
        (self.run / "artifacts").mkdir(parents=True)
        (self.run / "reviews").mkdir()
        self.brief = self.run / "artifacts/brief.md"
        self.brief.write_text("brief")

    def capture(self, name="input", **extra):
        return review_snapshot.capture(self.repo, self.run, self.run / "reviews" / name, self.head, [],
                                       str(self.brief), {"head": self.head}, **extra)


class Dialogue(unittest.TestCase):
    """The fake two-provider fixture of test_cross_review, without re-running its tests."""

    setUp = base.CrossReviewTests.setUp
    git = base.CrossReviewTests.git
    start = base.CrossReviewTests.start
    wait = base.CrossReviewTests.wait
    directory = base.CrossReviewTests.directory
    inputs = base.CrossReviewTests.inputs

    def question(self, ident):
        state = self.wait(ident)
        self.assertEqual(state["status"], "waiting_reply", state)
        return state

    def reply(self, ident, request_id, answer="subject-wise split", include=()):
        return self.reviews.call("reply", {
            "review_id": ident, "request_id": request_id,
            "message": {"answers": [{"question_id": "q1", "answer": answer, "evidence": ["source/code.py"]}],
                        "include": list(include)}})


class ReplyLimitTests(Dialogue):
    """C1-cross-review#0: a snapshot over 32 MiB no longer blocks every reply."""

    def test_reply_to_a_large_snapshot_is_accepted_and_only_included_files_are_limited(self):
        (self.repo / "data.bin").write_bytes(os.urandom(40 * 1024 * 1024))
        self.git("add", "data.bin")
        self.git("commit", "-qm", "data")
        self.config["baseline"]["head"] = self.git("rev-parse", "HEAD")
        ident = self.start("question")
        self.question(ident)
        self.assertGreater(sum(e.get("size", 0) for e in self.reviews.rounds[ident]["manifest"]["files"]),
                           32 * 1024 * 1024)
        big = self.run / "artifacts/big.bin"
        big.write_bytes(b"x" * (review.SUPPLEMENT_LIMIT + 1))
        with self.assertRaisesRegex(ValueError, "earlier replies count too"):
            self.reply(ident, "too-big", include=[str(big)])
        self.assertEqual(self.reviews.rounds[ident]["status"], "waiting_reply")
        small = self.run / "artifacts/note.txt"
        small.write_text("note\n")
        state = self.reply(ident, "answer", include=[str(small)])
        self.assertEqual(state["status"], "running", state)
        self.assertEqual(self.wait(ident)["status"], "success")


class EventLineTests(Dialogue):
    """C1-cross-review#1: U+2028, U+2029 and U+0085 in a message keep events readable."""

    def test_line_separators_in_an_answer_keep_events_and_the_viewer_working(self):
        ident = self.start("question")
        self.question(ident)
        answer = "split by subject and by\x85id"
        self.reply(ident, "answer", answer=answer)
        state = self.reviews.call("events", {"review_id": ident, "after": 0})
        answers = [e for e in state["events"] if e["kind"] == "answer"]
        self.assertEqual(answers[0]["payload"]["answers"][0]["answer"], answer)
        raw = (self.directory(ident) / "events.jsonl").read_text()
        for character in (" ", " ", "\x85"):
            self.assertNotIn(character, raw)
        self.assertEqual(len(raw.split("\n")) - 1, self.reviews.rounds[ident]["sequence"])
        self.assertEqual(len(raw.splitlines()), self.reviews.rounds[ident]["sequence"])
        shown = review_view.events(self.run, self.reviews.rounds[ident])
        self.assertIn("answer", [record.get("kind") for record in shown])
        self.assertEqual(self.wait(ident)["status"], "success")

    def test_older_event_files_with_raw_separators_are_still_read(self):
        """events.jsonl written by v1.0.0 may hold the characters unescaped."""
        path = self.root / "events.jsonl"
        lines = [json.dumps({"sequence": 1, "kind": "answer", "payload": {"text": "a b\x85c"}},
                            ensure_ascii=False),
                 json.dumps({"sequence": 2, "kind": "review_result", "payload": None})]
        path.write_text("\n".join(lines) + "\n")
        records = review.read_events(path)
        self.assertEqual([r["sequence"] for r in records], [1, 2])
        self.assertEqual(records[0]["payload"]["text"], "a b\x85c")
        directory = self.run / "reviews/review-old"
        directory.mkdir(parents=True)
        (directory / "events.jsonl").write_text(path.read_text())
        shown = review_view.events(self.run, {"review_id": "review-old"})
        self.assertEqual([r["kind"] for r in shown], ["answer", "review_result"])


class CaptureTests(Repository):
    def test_submodule_and_nested_repository_are_excluded_instead_of_failing(self):
        """C1-cross-review#2"""
        nested = self.repo / "nested"
        nested.mkdir()
        git(nested, "init", "-q")
        (nested / "inner.txt").write_text("inner\n")
        git(nested, "add", ".")
        git(nested, "-c", "user.email=t@example.invalid", "-c", "user.name=T", "commit", "-qm", "inner")
        clone = self.repo / "cloned"
        subprocess.run(["git", "clone", "-q", str(nested), str(clone)], check=True, capture_output=True)
        git(self.repo, "add", "nested")  # tracked as a gitlink (an embedded repository)
        manifest = self.capture()
        reasons = {Path(e["path"]).name: e["reason"] for e in manifest["excluded"]}
        self.assertIn("not a regular file", reasons["nested"])
        self.assertIn("not a regular file", reasons["cloned"])
        self.assertIn(str(self.repo / "code.py"), [e["original"] for e in manifest["files"]])

    def test_explicit_directory_is_still_rejected_with_its_path(self):
        with self.assertRaisesRegex(ValueError, "not a regular file: .*artifacts"):
            review_snapshot.read_file(self.run / "artifacts", (self.run,))

    def test_non_utf8_file_names_neither_stop_the_launcher_nor_the_capture(self):
        """C1-cross-review#3"""
        name = os.fsdecode(b"caf\xe9.txt")
        (self.repo / name).write_text("tracked\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "latin-1 name")
        self.head = git(self.repo, "rev-parse", "HEAD").decode().strip()
        (self.repo / name).write_text("changed\n")
        (self.repo / os.fsdecode(b"new-\xff.txt")).write_text("untracked\n")
        baseline = review_launch.worker_start(self.repo)
        self.assertEqual(baseline["head"], self.head)
        self.assertIn("caf\\xe9.txt", baseline["status"])
        json.dumps(baseline, ensure_ascii=False).encode()
        manifest = self.capture()
        excluded = {e["path"]: e["reason"] for e in manifest["excluded"]}
        self.assertEqual(excluded[str(self.repo / "caf\\xe9.txt")], "file name is not UTF-8")
        self.assertEqual(excluded[str(self.repo / "new-\\xff.txt")], "file name is not UTF-8")
        self.assertTrue((self.run / "reviews/input/manifest.json").is_file())
        roots = (self.repo, self.run / "artifacts", self.run / "reviews")
        self.assertTrue(review_snapshot.current(manifest, roots))

    def test_launcher_baseline_without_git_does_not_raise(self):
        """C1-cross-review#3: a missing git binary is a run without a commit, not a crash."""
        with patch.object(review_snapshot.subprocess, "run", side_effect=FileNotFoundError("git")):
            baseline = review_launch.worker_start(self.repo)
        self.assertIsNone(baseline["head"])
        self.assertIn("error", baseline)

    def test_common_credential_files_are_never_captured(self):
        """C1-cross-review#5"""
        secrets = [".netrc", ".git-credentials", ".npmrc", ".pypirc", "id_rsa", "id_ed25519",
                   "credentials.json", "service-account.json", "gcp-credentials-prod.json", "cert.p12",
                   "store.pfx", "secrets.yaml", "prod.env", ".envrc", ".env", ".env.local", "server.key"]
        for name in secrets:
            (self.repo / name).write_text("secret\n")
        (self.repo / "id_rsa.pub").write_text("ssh-rsa AAAA public\n")
        manifest = self.capture()
        captured = {Path(e["original"]).name for e in manifest["files"]}
        self.assertFalse(captured & set(secrets), captured & set(secrets))
        self.assertIn("id_rsa.pub", captured)
        excluded = {Path(e["path"]).name for e in manifest["excluded"] if e["reason"] == "private/cache"}
        self.assertEqual(excluded, set(secrets))
        copies = b"".join(p.read_bytes() for p in (self.run / "reviews/input").rglob("*") if p.is_file())
        self.assertNotIn(b"secret\n", copies)
        with self.assertRaisesRegex(ValueError, "Private"):
            review_snapshot.check_include(".netrc", self.repo, self.run)

    def test_credential_folders_are_never_captured(self):
        for name in ("secrets/db_password.txt", "secrets/token", ".kube/config", ".docker/config.json",
                     ".secrets/key"):
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text("secret\n")
        manifest = self.capture()
        captured = {e["original"] for e in manifest["files"]}
        self.assertFalse([name for name in captured if "secret" in name or ".kube" in name or ".docker" in name])
        for name in ("secrets/db_password.txt", ".kube/config", ".docker/config.json"):
            self.assertTrue(review_snapshot.private(name), name)
            with self.assertRaisesRegex(ValueError, "Private"):
                review_snapshot.check_include(name, self.repo, self.run)
        self.assertFalse(review_snapshot.private("src/secretary.py"))
        self.assertFalse(review_snapshot.private("src/keys.py"))


class CompareTests(unittest.TestCase):
    """C1-cross-review#6: the recheck diff is bounded and can be cancelled."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old, self.new = Path(self.tmp.name) / "old", Path(self.tmp.name) / "new"

    def manifests(self, files):
        previous, current = {"files": []}, {"files": []}
        for name, (before, after) in files.items():
            for directory, manifest, content in ((self.old, previous, before), (self.new, current, after)):
                path = directory / "source" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
                manifest["files"].append({"original": "/workspace/" + name, "path": "source/" + name,
                                          "sha256": review_snapshot.digest(content.encode()),
                                          "size": len(content.encode()), "text": True})
        return previous, current

    def changes(self):
        return {Path(c["original"]).name: c for c in
                json.loads((self.new / "prior/changes.json").read_text())}

    def test_huge_text_changes_are_listed_without_a_line_diff(self):
        lines = review_snapshot.DIFF_LINES + 1
        previous, current = self.manifests({
            "big.csv": ("".join(f"{i},a\n" for i in range(lines)), "".join(f"{i},b\n" for i in range(lines))),
            "small.py": ("a = 1\n", "a = 2\n"),
        })
        started = time.monotonic()
        review_snapshot.compare_snapshots(previous, current, self.old, self.new)
        self.assertLess(time.monotonic() - started, 10)
        changes = self.changes()
        self.assertIn("line diff limit", changes["big.csv"]["diff_omitted"])
        self.assertNotIn("diff_omitted", changes["small.py"])
        patch_text = (self.new / "prior/changes.patch").read_text()
        self.assertIn("--- before//workspace/small.py\n+++ after//workspace/small.py\n", patch_text)
        self.assertIn("-a = 1\n+a = 2", patch_text)
        self.assertNotIn("big.csv", patch_text)

    def test_added_and_removed_files_are_diffed_against_nothing(self):
        previous, current = self.manifests({"kept.py": ("x = 1\n", "x = 2\n")})
        (self.new / "source/new.py").write_text("fresh\n")
        current["files"].append({"original": "/workspace/new.py", "path": "source/new.py",
                                 "sha256": review_snapshot.digest(b"fresh\n"), "size": 6, "text": True})
        (self.old / "source/gone.py").write_text("old\n")
        previous["files"].append({"original": "/workspace/gone.py", "path": "source/gone.py",
                                  "sha256": review_snapshot.digest(b"old\n"), "size": 4, "text": True})
        review_snapshot.compare_snapshots(previous, current, self.old, self.new)
        patch_text = (self.new / "prior/changes.patch").read_text()
        self.assertIn("+++ after//workspace/new.py\n@@ -0,0 +1 @@\n+fresh\n", patch_text)
        self.assertIn("--- before//workspace/gone.py\n+++ after//workspace/gone.py\n@@ -1 +0,0 @@\n-old\n",
                      patch_text)
        self.assertEqual(set(self.changes()), {"kept.py", "new.py", "gone.py"})

    def test_cancel_and_time_limit_stop_the_comparison(self):
        previous, current = self.manifests({"a.py": ("a\n", "b\n")})
        cancelled = threading.Event()
        cancelled.set()
        with self.assertRaises(InterruptedError):
            review_snapshot.compare_snapshots(previous, current, self.old, self.new, cancelled)
        review_snapshot.compare_snapshots(previous, current, self.old, self.new, threading.Event(), seconds=0)
        self.assertIn("time limit", self.changes()["a.py"]["diff_omitted"])

    def test_repeated_lines_are_diffed_quickly(self):
        """Few distinct values over 20 000 lines took difflib minutes per file."""
        import random
        generator = random.Random(1)
        files = {}
        for name in ("a.csv", "b.csv", "c.csv"):
            files[name] = tuple("".join(f"{generator.randrange(101)}\n"
                                        for _ in range(review_snapshot.DIFF_LINES - 1)) for _ in range(2))
        previous, current = self.manifests(files)
        started = time.monotonic()
        review_snapshot.compare_snapshots(previous, current, self.old, self.new)
        self.assertLess(time.monotonic() - started, 20)
        changes = json.loads((self.new / "prior/changes.json").read_text())
        self.assertEqual([c.get("diff_omitted") for c in changes], [None, None, None])
        patch_text = (self.new / "prior/changes.patch").read_text()
        self.assertIn("--- before//workspace/a.csv\n+++ after//workspace/a.csv\n@@ ", patch_text)
        self.assertNotIn(str(self.old), patch_text)

    def test_a_running_diff_is_stopped_by_cancel_and_by_the_time_limit(self):
        previous, current = self.manifests({"x.py": ("a\n", "b\n")})
        real = subprocess.Popen

        def slow(command, *args, **kwargs):  # a diff that would run for a minute
            return real(["sleep", "60"], *args, **kwargs)

        cancelled = threading.Event()
        timer = threading.Timer(0.3, cancelled.set)
        timer.start()
        self.addCleanup(timer.cancel)
        started = time.monotonic()
        with patch.object(review_snapshot.subprocess, "Popen", slow):
            with self.assertRaises(InterruptedError):
                review_snapshot.compare_snapshots(previous, current, self.old, self.new, cancelled)
            self.assertLess(time.monotonic() - started, 5)
            started = time.monotonic()
            review_snapshot.compare_snapshots(previous, current, self.old, self.new, threading.Event(),
                                              seconds=0.5)
            self.assertLess(time.monotonic() - started, 5)
        self.assertIn("time limit", self.changes()["x.py"]["diff_omitted"])


class FailedRoundTests(Dialogue):
    """C1-cross-review#7: open findings survive a failed or cancelled round."""

    def recheck(self, ident, request_id, responses=None):
        params = {"review_id": ident, "request_id": request_id}
        if responses is not None:
            params["response"] = {"responses": responses}
        result = self.reviews.call("recheck", params)
        self.reviews.tick()
        return result["review_id"]

    def test_findings_of_the_last_result_are_carried_past_a_failed_round(self):
        first = self.start("finding")
        self.assertEqual(self.wait(first)["verdict"], "request_changes")
        self.brief.write_text("exit")
        second = self.recheck(first, "recheck-1", [{"finding_id": "f1", "action": "fixed", "reason": "done"}])
        self.assertEqual(self.wait(second)["status"], "failed")
        self.brief.write_text("approve")
        third = self.recheck(second, "recheck-2")  # the responses given for f1 still apply
        state = self.reviews.rounds[third]
        self.assertEqual(self.reviews.prior_ids(state), ["f1"])
        self.assertEqual(self.reviews.rounds[third]["prior_response"]["responses"][0]["finding_id"], "f1")
        result = self.wait(third)
        self.assertEqual(result["status"], "success", result)
        prior = json.loads((self.inputs(third) / "prior/review.json").read_text())
        self.assertEqual(prior["result_review_id"], first)
        self.assertEqual([f["finding_id"] for f in prior["result"]["findings"]], ["f1"])
        findings = json.loads(Path(result["findings_path"]).read_text())
        self.assertEqual([d["finding_id"] for d in findings["prior_dispositions"]], ["f1"])
        # An approval that skips f1 is rejected, as after a round that had a result.
        bad = dict(findings, prior_dispositions=[])
        bad = {key: bad[key] for key in review.MESSAGE_SCHEMA["required"]}
        with self.assertRaisesRegex(ValueError, "Missing/duplicate previous finding dispositions"):
            self.reviews.validate_result(state, bad)

    def test_wrong_responses_after_a_failed_round_name_the_round_with_the_findings(self):
        first = self.start("finding")
        self.wait(first)
        self.brief.write_text("exit")
        second = self.recheck(first, "recheck-1", [{"finding_id": "f1", "action": "fixed", "reason": "done"}])
        self.wait(second)
        with self.assertRaisesRegex(ValueError, "latest round with a result, " + first):
            self.recheck(second, "recheck-2", [{"finding_id": "other", "action": "fixed", "reason": "x"}])

    def test_round_without_any_earlier_result_still_needs_no_responses(self):
        first = self.start("exit")
        self.assertEqual(self.wait(first)["status"], "failed")
        self.brief.write_text("approve")
        # As in v1.0.0: with no earlier result there is nothing to answer, so no responses are needed.
        second = self.recheck(first, "recheck-1")
        self.assertEqual(self.reviews.prior_ids(self.reviews.rounds[second]), [])
        self.assertEqual(self.wait(second)["status"], "success")


class InputListingTests(unittest.TestCase):
    """C1-cross-review#5: an input captured by v1.0.0 may hold a name that is private now."""

    def load(self):
        # review_inputs needs the mcp package only to serve; stand-ins are enough for its helpers.
        stubs = {name: types.ModuleType(name) for name in ("mcp", "mcp.server", "mcp.server.fastmcp", "mcp.types")}

        class FastMCP:
            def __init__(self, *args, **kwargs):
                self.tools = {}

            def tool(self, **kwargs):
                def register(function):
                    self.tools[function.__name__] = function
                    return function
                return register

        stubs["mcp.server.fastmcp"].FastMCP = FastMCP
        stubs["mcp.server.fastmcp"].Image = object
        stubs["mcp.types"].ToolAnnotations = lambda **kwargs: kwargs
        with patch.dict(sys.modules, stubs):
            spec = importlib.util.spec_from_file_location("review_inputs_v101", RUNTIME / "review_inputs.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        return module

    def test_listing_skips_names_that_are_private_now_instead_of_failing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "source").mkdir()
            (root / "source/code.py").write_text("three\n")
            (root / "source/credentials.json").write_text("captured by an older version\n")
            tools = self.load().server(root).tools
            listed = [entry["path"] for entry in tools["list_files"]()["files"]]
            self.assertEqual(listed, ["source/code.py"])
            self.assertEqual(tools["search_text"]("three")["matches"][0]["path"], "source/code.py")
            with self.assertRaisesRegex(ValueError, "private"):
                tools["read_file"]("source/credentials.json")


if __name__ == "__main__":
    unittest.main()
