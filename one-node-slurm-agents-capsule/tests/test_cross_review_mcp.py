"""Real MCP stdio framing and CLI interoperation, with fake provider processes."""

import asyncio
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import patch

import test_cross_review as fixtures


class ServiceTests(unittest.TestCase):
    """A real review service on a socket, with fake provider processes."""

    interactive = False

    def setUp(self):
        self.fixture = fixtures.CrossReviewTests(
            "test_idempotency_and_stale_question_rejection"
        )
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        if self.interactive:
            import inbox
            (self.fixture.run / "live").mkdir()
            (self.fixture.run / "prompt.txt").write_text(inbox.INTERACTIVE_PROMPT)
        self.endpoint = self.fixture.root / "service.sock"
        config = self.fixture.root / "service.json"
        config.write_text(json.dumps(self.fixture.config))
        self.service = subprocess.Popen(
            [
                sys.executable,
                str(fixtures.RUNTIME / "review.py"),
                str(config),
                str(self.endpoint),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(self.stop_service)
        deadline = time.monotonic() + 5
        while not self.endpoint.exists():
            if self.service.poll() is not None or time.monotonic() > deadline:
                self.fail("Review service failed to start")
            time.sleep(0.02)
        self.env = dict(os.environ, AGENT_REVIEW_SOCKET=str(self.endpoint))
        if self.interactive:
            self.env.update(AGENTRUN_DIR=str(self.fixture.run), AGENTRUN_ROLE="orchestrator")

    def stop_service(self):
        self.service.terminate()
        try:
            self.service.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.service.kill()
            self.service.wait(timeout=2)
        self.service.stderr.close()

    def cli(self, *args):
        result = subprocess.run(
            [sys.executable, str(fixtures.RUNTIME / "agent-review"), *args],
            env=self.env,
            capture_output=True,
            text=True,
            # Generous: inside the Docker cluster this runs right after the heavy cluster tests.
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)


class CLIReviewTests(ServiceTests):
    def test_the_cli_waits_and_answers_without_message_ids_or_files(self):
        started = self.cli("run", "--request-id", "start", "--brief", str(self.fixture.brief), "--reviewers", "codex")
        ident = started["review_id"]
        waiting = self.cli("wait", ident, "--timeout", "25")[0]
        self.assertEqual(waiting["status"], "waiting_reply", waiting)
        self.assertEqual([q["question_id"] for q in waiting["question"]["questions"]], ["q1"])
        self.assertIn("agent-review reply " + ident, waiting["next"])
        answered = self.cli("reply", ident, "--request-id", "answer", "--wait",
                            "--message", '{"answers":[{"question_id":"q1","answer":"subject-wise"}]}')
        self.assertEqual(answered["status"], "success", answered)
        done = self.cli("wait", ident)[0]
        self.assertEqual(done["status"], "success")
        self.assertIn("agent-review recheck " + ident, done["next"])


class InteractiveReviewTests(ServiceTests):
    interactive = True

    def test_interactive_run_wait_and_reply_keep_the_round_and_result(self):
        question = self.cli("run", "--request-id", "start", "--brief", str(self.fixture.brief),
                            "--reviewers", "codex", "--wait")
        self.assertEqual(question["status"], "waiting_reply", question)
        ident = question["review_id"]
        self.assertEqual(self.cli("wait", ident)[0]["status"], "waiting_reply")
        result = self.cli("reply", ident, "--request-id", "answer", "--wait",
                          "--message", '{"answers":[{"question_id":"q1","answer":"subject-wise"}]}')
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(result["review_id"], ident)


class CLIWaitWarningTests(unittest.TestCase):
    """The CLI run against a stubbed socket call, no service."""

    def test_run_wait_keeps_the_start_warning(self):
        loader = SourceFileLoader("agent_review_client", str(fixtures.RUNTIME / "agent-review"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        client = importlib.util.module_from_spec(spec)
        loader.exec_module(client)
        warning = "in_place delegation d-20261208-101500-aaaaaa is running"
        answers = {
            "run": {"review_id": "r1", "status": "running", "cursor": 0, "warning": warning},
            "events": {"review_id": "r1", "status": "success", "cursor": 3},
        }
        client.call = lambda action, params, timeout=30: dict(answers[action])
        brief = Path(tempfile.mkdtemp()) / "brief.md"
        self.addCleanup(shutil.rmtree, str(brief.parent))
        brief.write_text("Review.\n")
        for answer in (answers["run"], {"reviews": [answers["run"]]}):
            answers["run"] = answer
            out = io.StringIO()
            argv = ["agent-review", "run", "--request-id", "s1", "--brief", str(brief), "--one-shot", "--wait"]
            with patch.object(sys, "argv", argv), redirect_stdout(out):
                client.main()
            result = json.loads(out.getvalue())
            state = result["reviews"][0] if "reviews" in answer else result
            self.assertEqual(state["status"], "success", result)
            self.assertEqual(state.get("warning"), warning, result)

    def test_a_wait_that_ends_at_its_timeout_says_to_wait_again(self):
        loader = SourceFileLoader("agent_review_client", str(fixtures.RUNTIME / "agent-review"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        client = importlib.util.module_from_spec(spec)
        loader.exec_module(client)
        for status in ("prepared", "running"):
            with self.subTest(status=status):
                self.assertEqual(client.summary({"review_id": "review-1", "status": status})["next"],
                                 "still running: agent-review wait review-1 --timeout 540 again")

    def test_interactive_second_reviewer_can_wake_the_parent_first(self):
        import parent_wait

        loader = SourceFileLoader("agent_review_client", str(fixtures.RUNTIME / "agent-review"))
        client = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(client)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        live = Path(temp.name)
        first, second = ("review-" + c * 32 for c in "ab")
        states = [{"review_id": key, "status": "running", "cursor": 1} for key in (first, second)]
        for state in states:
            parent_wait.publish(live, state["review_id"], "running")

        def events(action, params):
            self.assertEqual((action, params["wait_seconds"]), ("events", 0))
            status = next(i["status"] for i in parent_wait.work(live) if i["id"] == params["review_id"])
            return {"review_id": params["review_id"], "status": status}

        client.call = events
        question = threading.Timer(.1, parent_wait.publish, (live, second, "waiting_reply"))
        question.start()
        self.addCleanup(question.join)
        started = time.monotonic()
        with patch.object(parent_wait, "HEARTBEAT", 5), patch.object(parent_wait, "CHECK_SECONDS", .02):
            results = client.await_reviews(states, live)
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual([s["status"] for s in results], ["running", "waiting_reply"])
        self.assertIn("wait-any", client.summary(results[0])["next"])


@unittest.skipUnless(
    importlib.util.find_spec("mcp"), "Run with uv --with mcp==1.26.0 for real MCP tests"
)
class MCPReviewTests(ServiceTests):
    def test_real_stdio_mcp_and_cli_share_one_conversation(self):
        async def scenario():
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client

            params = StdioServerParameters(
                command=sys.executable,
                args=[str(fixtures.RUNTIME / "review_mcp.py")],
                env=self.env,
            )
            async with stdio_client(params) as (reader, writer):  # noqa: SIM117 -- named streams initialize the nested session
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    listing = await session.list_tools()
                    self.assertEqual(
                        {t.name for t in listing.tools},
                        {
                            "review_start",
                            "review_reply",
                            "review_recheck",
                            "review_retry",
                            "review_models",
                            "review_status",
                            "review_events",
                            "review_cancel",
                            "review_extend",
                        },
                    )

                    async def tool(name, **kwargs):
                        result = await session.call_tool(name, kwargs)
                        self.assertFalse(result.isError, result)
                        return result.structuredContent or json.loads(
                            result.content[0].text
                        )

                    first = await tool(
                        "review_start",
                        request_id="start-mcp",
                        brief=str(self.fixture.brief),
                    )
                    ident = first["review_id"]
                    cursor = first["cursor"]
                    for _ in range(15):
                        state = await tool(
                            "review_events",
                            review_id=ident,
                            after=cursor,
                            wait_seconds=1,
                        )
                        cursor = state["cursor"]
                        if state["status"] in fixtures.review.TERMINAL | {
                            "waiting_reply"
                        }:
                            break
                    self.assertEqual(state["status"], "waiting_reply", state)
                    message = {
                        "answers": [
                            {
                                "question_id": "q1",
                                "answer": "Subject-wise",
                                "evidence": ["source/code.py"],
                            }
                        ],
                        "questions": [],
                        "include": [],
                    }
                    path = self.fixture.run / "artifacts/answer.json"
                    path.write_text(json.dumps(message))
                    self.cli(
                        "reply",
                        ident,
                        "--request-id",
                        "answer-cli",
                        "--reply-to",
                        state["question"]["message_id"],
                        "--message-file",
                        str(path),
                    )
                    for _ in range(15):
                        state = await tool(
                            "review_events",
                            review_id=ident,
                            after=state["cursor"],
                            wait_seconds=1,
                        )
                        if state["status"] in fixtures.review.TERMINAL:
                            break
                    self.assertEqual(state["status"], "success", state)
                    self.assertEqual(
                        self.cli("status", ident)["session_id"], state["session_id"]
                    )
                    self.assertEqual(state["verdict"], "approve")
                    duplicate = await tool(
                        "review_start",
                        request_id="start-mcp",
                        brief=str(self.fixture.brief),
                    )
                    self.assertEqual(duplicate["review_id"], ident)
                    # Each reviewer lists its own catalog; Antigravity joins Codex in one request.
                    catalogs = await tool("review_models")
                    self.assertEqual([entry["provider"] for entry in catalogs["reviewers"]], ["codex", "antigravity"])
                    self.fixture.brief.write_text("approve")
                    group = await tool("review_start", request_id="start-two", brief=str(self.fixture.brief),
                                       one_shot=True, reviewers=["codex", "antigravity"],
                                       models={"antigravity": "fake-flash-low"})
                    for item in group["reviews"]:
                        state = item
                        for _ in range(15):
                            state = await tool("review_events", review_id=item["review_id"], after=state["cursor"],
                                               wait_seconds=1)
                            if state["status"] in fixtures.review.TERMINAL:
                                break
                        self.assertEqual(state["verdict"], "approve", state)

        asyncio.run(scenario())
        listing = self.cli("models", "--reviewers", "codex")
        self.assertEqual([m["id"] for m in listing["reviewers"][0]["models"]], ["gpt-test"])
        chosen = self.cli("run", "--request-id", "cli-model", "--brief", str(self.fixture.brief),
                          "--reviewers", "codex,antigravity", "--model", "codex=gpt-test", "--effort", "codex=low",
                          "--one-shot", "--wait")
        states = {state["provider"]: state for state in chosen["reviews"]}
        self.assertEqual(states["codex"]["model_used"], "gpt-test", chosen)
        self.assertEqual(states["antigravity"]["verdict"], "approve", chosen)



if __name__ == "__main__":
    unittest.main()
