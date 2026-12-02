"""Cross-review fixes from the v1.0.0 review (group G5-review).

Each test pins one finding: the scenario the review described no longer happens.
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

os.environ.setdefault("AGENTRUN_BACKEND", "slurm")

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
        self.tmp = tempfile.TemporaryDirectory(prefix="g5-review ")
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
        small = self.run / "artifacts/note.txt"
        small.write_text("note\n")
        state = self.reply(ident, "answer", include=[str(small)])
        self.assertEqual(state["status"], "running", state)


class EventLineTests(Dialogue):
    """C1-cross-review#1: U+2028, U+2029 and U+0085 in a message keep events readable."""

    def test_line_separators_in_an_answer_keep_events_and_the_viewer_working(self):
        ident = self.start("question")
        self.question(ident)
        self.reply(ident, "answer", answer="split by subject\x85id")
        state = self.reviews.call("events", {"review_id": ident, "after": 0})
        answers = [e for e in state["events"] if e["kind"] == "answer"]
        self.assertEqual(answers[0]["payload"]["answers"][0]["answer"], "split by subject\x85id")
        raw = (self.directory(ident) / "events.jsonl").read_text()
        self.assertNotIn(" ", raw)
        self.assertEqual(len(raw.split("\n")) - 1, self.reviews.rounds[ident]["sequence"])
        shown = review_view.events(self.run, self.reviews.rounds[ident])
        self.assertIn("answer", [record.get("kind") for record in shown])

    def test_older_event_files_with_raw_separators_are_still_read(self):
        path = self.root / "events.jsonl"
        lines = [json.dumps({"sequence": 1, "payload": {"text": "a b\x85c"}}, ensure_ascii=False),
                 json.dumps({"sequence": 2, "payload": None})]
        path.write_text("\n".join(lines) + "\n")
        records = review.read_events(path)
        self.assertEqual([r["sequence"] for r in records], [1, 2])
        self.assertEqual(records[0]["payload"]["text"], "a b\x85c")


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

    def test_untracked_caches_are_not_listed_and_excluded_entries_are_bounded(self):
        """C1-cross-review#11"""
        modules = self.repo / "node_modules/pkg"
        modules.mkdir(parents=True)
        for index in range(50):
            (modules / f"m{index}.js").write_text("x\n")
        for index in range(review_snapshot.MAX_EXCLUDED + 100):
            (self.repo / f".env.{index}").write_text("secret\n")
        manifest = self.capture()
        self.assertFalse([e for e in manifest["excluded"] if "node_modules" in e["path"]])
        self.assertEqual(len(manifest["excluded"]), review_snapshot.MAX_EXCLUDED)
        self.assertEqual(manifest["excluded_unlisted"], {"private/cache": 100})

    def test_status_checks_do_not_rewrite_the_index(self):
        """C1-cross-review#13: the worker's git add/commit never meets our index.lock."""
        manifest = self.capture()
        index = self.repo / ".git/index"
        time.sleep(1.1)
        os.utime(self.repo / "code.py")  # stat change only: a plain git status would refresh the index
        before = index.stat().st_mtime_ns
        roots = (self.repo, self.run / "artifacts", self.run / "reviews")
        review_snapshot.current(manifest, roots)
        self.assertEqual(index.stat().st_mtime_ns, before)
        with patch.object(review_snapshot.subprocess, "run", wraps=subprocess.run) as run:
            review_snapshot.git(self.repo, "status", "--porcelain=v1")
        self.assertIn("--no-optional-locks", run.call_args.args[0])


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
        self.assertIn("+a = 2", patch_text)
        self.assertNotIn("big.csv", patch_text)

    def test_cancel_and_time_limit_stop_the_comparison(self):
        previous, current = self.manifests({"a.py": ("a\n", "b\n")})
        cancelled = threading.Event()
        cancelled.set()
        with self.assertRaises(InterruptedError):
            review_snapshot.compare_snapshots(previous, current, self.old, self.new, cancelled)
        review_snapshot.compare_snapshots(previous, current, self.old, self.new, threading.Event(), seconds=0)
        self.assertIn("time limit", self.changes()["a.py"]["diff_omitted"])


class ApplicabilityTests(Dialogue):
    """C1-cross-review#4: unchanged files are not re-hashed and status does not hold the lock."""

    def test_unchanged_snapshot_is_not_hashed_again_and_changes_are_still_seen(self):
        ident = self.start("approve")
        self.assertEqual(self.wait(ident)["applicability"], "valid")
        later = time.time_ns() + 10 * 10**9  # every file is old enough to be cached
        with patch.object(review_snapshot.time, "time_ns", return_value=later):
            self.reviews.call("status", {"review_id": ident})
            with patch.object(review_snapshot, "read_file", wraps=review_snapshot.read_file) as reads:
                self.assertEqual(self.reviews.call("status", {"review_id": ident})["applicability"], "valid")
            self.assertEqual(reads.call_count, 0)
            (self.repo / "code.py").write_text("value = 2\n")
            self.assertEqual(self.reviews.call("status", {"review_id": ident})["applicability"], "stale")

    def test_status_checks_inputs_outside_the_state_lock(self):
        ident = self.start("approve")
        self.wait(ident)
        entered, release = threading.Event(), threading.Event()
        original = review.Reviews.check_inputs

        def slow(reviews, state):
            entered.set()
            release.wait(10)
            return original(reviews, state)

        with patch.object(review.Reviews, "check_inputs", slow):
            caller = threading.Thread(target=self.reviews.call, args=("status", {"review_id": ident}))
            caller.start()
            self.assertTrue(entered.wait(10))
            acquired = self.reviews.lock.acquire(timeout=2)
            if acquired:
                self.reviews.lock.release()
            release.set()
            caller.join(10)
        self.assertTrue(acquired, "status held the state lock while checking the inputs")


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
        # An approval that skips f1 is rejected as before.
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


class ResumedTimeoutTests(Dialogue):
    """C1-cross-review#8: a time limit on a resumed conversation is not run a second time."""

    def test_timeout_in_a_resumed_conversation_is_not_retried_in_a_new_one(self):
        first = self.start("approve")
        self.assertEqual(self.wait(first)["status"], "success")
        self.reviews.config["active_timeout"] = 0.5
        self.brief.write_text("timeout")
        second = self.reviews.call("recheck", {"review_id": first, "request_id": "recheck-1"})["review_id"]
        self.reviews.tick()
        self.assertTrue(self.reviews.rounds[second]["session_id"])
        state = self.wait(second)
        self.assertEqual(state["status"], "timeout", state)
        kinds = [e["kind"] for e in self.reviews.call("events", {"review_id": second})["events"]]
        self.assertNotIn("new_session", kinds)
        self.assertEqual(len(list((self.directory(second) / "turns").iterdir())), 1)


class LauncherTests(Repository):
    def test_slow_status_keeps_the_start_commit(self):
        """C1-cross-review#9"""
        real = review_launch.git

        def slow(repo, *args, **kwargs):
            if args[0] == "status":
                raise subprocess.TimeoutExpired(["git", "status"], 30)
            return real(repo, *args, **kwargs)

        with patch.object(review_launch, "git", slow):
            baseline = review_launch.worker_start(self.repo)
        self.assertEqual(baseline["head"], self.head)
        self.assertIsNone(baseline["status"])
        self.assertIn("git status failed", baseline["status_error"])
        self.assertNotIn("error", baseline)
        missing = review_launch.worker_start(self.root / "not-a-repository")
        self.assertIsNone(missing["head"])
        self.assertIn("No committed Git repository", missing["error"])

    def test_invalid_active_timeout_neither_stops_the_session_nor_leaves_a_dead_service(self):
        """C1-cross-review#10"""
        self.assertEqual(review_launch.active_timeout("1800"), 1800)
        self.assertEqual(review_launch.active_timeout("0"), 0)
        self.assertIsNone(review_launch.active_timeout(""))
        for value in ("30m", "-1", "1e3"):
            with patch("sys.stderr") as stderr:
                self.assertIsNone(review_launch.active_timeout(value))
            self.assertIn("AGENT_REVIEW_ACTIVE_TIMEOUT", "".join(c.args[0] for c in stderr.write.call_args_list))
        # A configuration the service rejects never leaves the socket the launcher waits for.
        endpoint = self.root / "service/review.sock"
        config = {"run": str(self.run), "repo": str(self.repo), "primary_agent": "claude",
                  "baseline": {"head": self.head}, "active_timeout": -1}
        with self.assertRaisesRegex(ValueError, "Invalid review CLI timeout"):
            review.serve(config, endpoint)
        self.assertFalse(endpoint.exists())

    def test_launcher_with_a_malformed_timeout_still_runs_the_worker(self):
        (self.run / "session.json").write_text('{"mode":"assist","run_id":"g5","session_key":"k"}')
        (self.run / "launch.json").write_text(json.dumps({"review_env": {"AGENT_REVIEW_ACTIVE_TIMEOUT": "30m"}}))
        home = self.root / "home"
        home.mkdir()
        result = subprocess.run(
            [sys.executable, str(RUNTIME / "review_launch.py"), "--agent", "claude", "--run-dir", str(self.run),
             "--workspace", str(self.repo), "--reviewer-store", str(self.root / "store"),
             "--cache-dir", str(self.root / "cache"), "--", sys.executable, "-c", "raise SystemExit(7)"],
            env=dict(os.environ, HOME=str(home)), capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertIn("AGENT_REVIEW_ACTIVE_TIMEOUT='30m'", result.stderr)
        self.assertEqual(json.loads((self.run / "reviews/worker-start.json").read_text())["head"], self.head)


class InputLineTests(unittest.TestCase):
    """C1-cross-review#12: capsule-input numbers lines the way the finding check counts them."""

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
            spec = importlib.util.spec_from_file_location("review_inputs_g5", RUNTIME / "review_inputs.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        return module

    def test_form_feeds_and_unicode_separators_do_not_shift_line_numbers(self):
        content = "a\n\x0c\nb still b\x85too\r\nc\rd\n".encode()
        lines = self.load().text_lines(content)
        self.assertEqual(len(lines), len(content.splitlines()))
        self.assertEqual(lines[2], "b still b\x85too")
        self.assertEqual(lines[-1], "d")
        with self.assertRaises(UnicodeError):
            self.load().text_lines(b"\xff\n")

    def test_reader_tools_number_lines_like_the_check_and_skip_private_names(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "source").mkdir()
            (root / "source/page.tex").write_bytes(b"one\n\x0c\ntwo\nthree\n")
            (root / "source/prod.env").write_text("captured by an older version\n")
            tools = self.load().server(root).tools
            listed = [entry["path"] for entry in tools["list_files"]()["files"]]
            self.assertEqual(listed, ["source/page.tex"])
            content = tools["read_file"]("source/page.tex")
            self.assertEqual(content["total_lines"], len((root / "source/page.tex").read_bytes().splitlines()))
            self.assertIn("4: three", content["content"])
            self.assertEqual(tools["search_text"]("three")["matches"][0]["line"], 4)


class ViewerTests(unittest.TestCase):
    """C1-cross-review#14: agentrun reviews survives records the agent rewrote."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run = Path(self.tmp.name) / "run"
        self.round = self.run / "reviews/thread-aa/review-bb"
        self.round.mkdir(parents=True)

    def state(self, **values):
        state = {"review_id": "review-bb", "review_thread_id": "thread-aa", "directory": "thread-aa/review-bb",
                 "provider": "codex", "status": "success", "round": 1, "created_at": 1.0}
        state.update(values)
        (self.round / "state.json").write_text(json.dumps(state))

    def view(self, *args):
        return subprocess.run([sys.executable, str(RUNTIME / "review_view.py"), str(self.run), *args],
                              capture_output=True, text=True, timeout=30, check=False)

    def test_malformed_state_and_events_are_shown_without_a_traceback(self):
        self.state(created_at="yesterday", round=[1], status=["x"], model_selection="m", provider=3)
        other = self.run / "reviews/thread-cc/review-dd"
        other.mkdir(parents=True)
        (other / "state.json").write_text(json.dumps({"review_id": "review-dd", "review_thread_id": "thread-cc",
                                                      "created_at": 5, "status": "running"}))
        events = [{"sequence": 1, "kind": "review_result", "timestamp": "noon", "payload": ["not", "a", "dict"]},
                  {"sequence": 2, "kind": "question", "timestamp": 2, "payload": {"questions": ["q", 3]}},
                  {"sequence": 3, "kind": "review_result", "timestamp": 3,
                   "payload": {"findings": [1, {"suggestion": 5}], "limitations": "one",
                               "prior_dispositions": "x", "summary": ["s"]}},
                  {"sequence": 4, "kind": "failed", "timestamp": 1e300, "payload": {"error": {"nested": 1}}}]
        (self.round / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")
        listing = self.view()
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertNotIn("Traceback", listing.stderr)
        shown = self.view("1")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn("制約: one", shown.stdout)

    def test_links_in_the_run_folder_are_not_followed(self):
        secret = Path(self.tmp.name) / "outside.txt"
        secret.write_text(json.dumps({"sequence": 1, "kind": "failed", "payload": {"error": "OUTSIDE-SECRET"}}) + "\n")
        self.state()
        (self.round / "events.jsonl").symlink_to(secret)
        shown = self.view("1")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertNotIn("OUTSIDE-SECRET", shown.stdout)
        os.mkfifo(self.round / "fifo")
        (self.round / "events.jsonl").unlink()
        (self.round / "fifo").rename(self.round / "events.jsonl")
        shown = self.view("1")  # a FIFO would block a plain read
        self.assertEqual(shown.returncode, 0, shown.stderr)

    def test_unexpected_errors_become_one_line(self):
        self.state()
        with patch.object(review_view, "load_threads", side_effect=TypeError("broken record")), \
                patch.object(sys, "argv", ["review_view.py", str(self.run)]), patch("sys.stderr") as stderr:
            self.assertEqual(review_view.main(), 1)
        self.assertIn("broken record", "".join(c.args[0] for c in stderr.write.call_args_list))



class InspectionFollowUpTests(Repository):
    """Problems the inspection found in the first round of G5 fixes."""

    def launch(self, *python, env=None):
        (self.run / "session.json").write_text('{"mode":"assist","run_id":"g5","session_key":"k"}')
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        command = [*python, "--agent", "claude", "--run-dir", str(self.run), "--workspace", str(self.repo),
                   "--reviewer-store", str(self.root / "store"), "--cache-dir", str(self.root / "cache"),
                   "--", sys.executable, "-c", "raise SystemExit(7)"]
        return subprocess.run(command, env=dict(os.environ, HOME=str(home), **(env or {})),
                              capture_output=True, text=True, timeout=60, check=False)

    def broken_records(self):
        good = self.run / "reviews/thread-good"
        (good / "review-ok").mkdir(parents=True)
        (good / "thread.json").write_text(json.dumps({"review_thread_id": "thread-good"}))
        (good / "review-ok/state.json").write_text(json.dumps({
            "review_id": "review-ok", "review_thread_id": "thread-good", "status": "success",
            "directory": "thread-good/review-ok"}))
        broken = self.run / "reviews/thread-aa/review-bb"
        broken.mkdir(parents=True)
        (self.run / "reviews/thread-aa/thread.json").write_text("{not json")
        (broken / "state.json").write_text("{not json")
        (self.run / "reviews/thread-cc/review-dd").mkdir(parents=True)
        (self.run / "reviews/thread-cc/thread.json").write_text("[1, 2]")
        (self.run / "reviews/thread-cc/review-dd/state.json").write_text(json.dumps({"review_id": 5}))
        # A round whose thread record is gone, and one left running when the service stopped.
        (self.run / "reviews/thread-good/review-orphan").mkdir()
        (self.run / "reviews/thread-good/review-orphan/state.json").write_text(json.dumps({
            "review_id": "review-orphan", "review_thread_id": "thread-gone", "status": "running"}))
        (self.run / "reviews/requests.json").write_text(json.dumps({"r1": "not an object"}))

    def test_bad_review_records_do_not_stop_the_service(self):
        """Major #1: one unreadable state.json in /runs/reviews used to stop the whole session."""
        self.broken_records()
        reviews = review.Reviews({"run": str(self.run), "repo": str(self.repo), "primary_agent": "claude",
                                  "baseline": {"head": self.head}})
        self.addCleanup(reviews.close)
        self.assertEqual(set(reviews.rounds), {"review-ok"})
        self.assertEqual(set(reviews.threads), {"thread-good"})
        self.assertEqual(reviews.requests, {})
        log = (self.run / "live/review_service.log").read_text()
        for name in ("thread-aa/thread.json", "thread-aa/review-bb/state.json", "thread-cc/thread.json",
                     "review-dd/state.json", "review-orphan/state.json", "requests.json"):
            self.assertIn(name, log)
        self.assertEqual((self.run / "reviews/thread-aa/review-bb/state.json").read_text(), "{not json")

    def test_launcher_runs_the_worker_with_bad_review_records(self):
        self.broken_records()
        result = self.launch(sys.executable, str(RUNTIME / "review_launch.py"))
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("相互監査サービスの起動を確認できませんでした", result.stderr)
        self.assertIn("review-bb/state.json", (self.run / "live/review_service.log").read_text())

    def test_launcher_starts_the_worker_when_the_service_cannot_start(self):
        """The policy: the session starts without reviews, with one Japanese line naming the log."""
        wrapper = (
            "import subprocess, sys\n"
            f"sys.path.insert(0, {str(RUNTIME)!r})\n"
            "import review_launch\n"
            "real = subprocess.Popen\n"
            "def popen(command, *args, **kwargs):\n"
            "    if any(str(part).endswith('review.py') for part in command):\n"
            "        command = [sys.executable, '-c', 'raise SystemExit(3)']\n"
            "    return real(command, *args, **kwargs)\n"
            "review_launch.subprocess.Popen = popen\n"
            "sys.argv = ['review_launch.py', *sys.argv[1:]]\n"
            "sys.exit(review_launch.main())\n")
        result = self.launch(sys.executable, "-c", wrapper)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("相互監査サービスの起動を確認できませんでした", result.stderr)
        self.assertIn("review_service.log", result.stderr)

    def test_agent_review_names_a_missing_service(self):
        environment = dict(os.environ, AGENT_REVIEW_SOCKET=str(self.root / "missing.sock"))
        result = subprocess.run([sys.executable, str(RUNTIME / "agent-review"), "models"], env=environment,
                                capture_output=True, text=True, timeout=30, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not running", result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_repeated_lines_are_diffed_quickly(self):
        """Major #2: few distinct values over 20 000 lines took difflib minutes per file."""
        import random
        generator = random.Random(1)
        old, new = Path(self.tmp.name) / "old", Path(self.tmp.name) / "new"
        previous, current = {"files": []}, {"files": []}
        for name in ("a.csv", "b.csv", "c.csv"):
            for directory, manifest in ((old, previous), (new, current)):
                content = "".join(f"{generator.randrange(101)}\n"
                                  for _ in range(review_snapshot.DIFF_LINES - 1))
                (directory / "source").mkdir(parents=True, exist_ok=True)
                (directory / "source" / name).write_text(content)
                manifest["files"].append({"original": "/workspace/" + name, "path": "source/" + name,
                                          "sha256": review_snapshot.digest(content.encode()),
                                          "size": len(content), "text": True})
        started = time.monotonic()
        review_snapshot.compare_snapshots(previous, current, old, new)
        self.assertLess(time.monotonic() - started, 20)
        changes = json.loads((new / "prior/changes.json").read_text())
        self.assertEqual([c.get("diff_omitted") for c in changes], [None, None, None])
        patch_text = (new / "prior/changes.patch").read_text()
        self.assertIn("--- before//workspace/a.csv\n+++ after//workspace/a.csv\n@@ ", patch_text)
        self.assertNotIn(str(old), patch_text)

    def test_a_running_diff_is_stopped_by_cancel_and_by_the_time_limit(self):
        old, new = Path(self.tmp.name) / "old", Path(self.tmp.name) / "new"
        for directory, content in ((old, "a\n"), (new, "b\n")):
            (directory / "source").mkdir(parents=True)
            (directory / "source/x.py").write_text(content)
        previous = {"files": [{"original": "/workspace/x.py", "path": "source/x.py", "sha256": "1",
                               "size": 2, "text": True}]}
        current = {"files": [{"original": "/workspace/x.py", "path": "source/x.py", "sha256": "2",
                              "size": 2, "text": True}]}
        real = subprocess.Popen

        def slow(command, *args, **kwargs):  # a diff that would run for a minute
            return real(["sleep", "60"], *args, **kwargs)

        cancelled = threading.Event()
        threading.Timer(0.3, cancelled.set).start()
        started = time.monotonic()
        with patch.object(review_snapshot.subprocess, "Popen", slow):
            with self.assertRaises(InterruptedError):
                review_snapshot.compare_snapshots(previous, current, old, new, cancelled)
            self.assertLess(time.monotonic() - started, 5)
            started = time.monotonic()
            review_snapshot.compare_snapshots(previous, current, old, new, threading.Event(), seconds=0.5)
            self.assertLess(time.monotonic() - started, 5)
        changes = json.loads((new / "prior/changes.json").read_text())
        self.assertIn("time limit", changes[0]["diff_omitted"])

    def test_whole_second_file_times_are_never_cached(self):
        """Minor #3: coarse timestamps (or another clock) must not turn a same-size rewrite into valid."""
        path = self.repo / "code.py"
        cache = {}
        later = time.time_ns() + 10 * 10**9
        with patch.object(review_snapshot.time, "time_ns", return_value=later):
            review_snapshot.file_digest(path, cache=cache)
            self.assertIn(str(path), cache)  # nanosecond times: cached as before
            cache.clear()
            whole = (time.time_ns() // 10**9 - 100) * 10**9
            os.utime(path, ns=(whole, whole))
            review_snapshot.file_digest(path, cache=cache)
            self.assertNotIn(str(path), cache)

    def test_credential_folders_are_never_captured_or_listed(self):
        """Minor #4"""
        for name in ("secrets/db_password.txt", "secrets/token", ".kube/config", ".docker/config.json",
                     ".secrets/key"):
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text("secret\n")
        manifest = self.capture()
        captured = {e["original"] for e in manifest["files"]}
        self.assertFalse([name for name in captured if "secret" in name or ".kube" in name or ".docker" in name])
        self.assertFalse([e for e in manifest["excluded"]
                          if any(part in e["path"] for part in ("secrets/", ".kube", ".docker"))])
        for name in ("secrets/db_password.txt", ".kube/config", ".docker/config.json"):
            self.assertTrue(review_snapshot.private(name), name)
            with self.assertRaisesRegex(ValueError, "Private"):
                review_snapshot.check_include(name, self.repo, self.run)
        self.assertFalse(review_snapshot.private("src/secretary.py"))


if __name__ == "__main__":
    unittest.main()
