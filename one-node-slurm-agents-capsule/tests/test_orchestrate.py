"""Synthetic providers drive the actual CLI adapters, hooks, model selection and service."""
import json
import time
import threading
import unittest

from test_cross_review import FAKE as READER
from test_delegate_service import FAKE as WRITER, Fixture
from shared_lease import PROBE, parent_hook
from shared_turn import run_turn

MODELS = {"codex": "gpt-test", "claude": "opus", "antigravity": "fake-flash-low"}
# Share protocol emulation with the two existing suites. The reader never receives the writer conversation.
CATALOG = READER[READER.index("home=Path"):READER.index("assert os.environ['AGENTRUN_ROLE']")]
READER_SCRIPT = READER[:READER.index("repair=prompt")] + r"""
ident=str(uuid.uuid4())
mode='read'
manifest=json.loads(Path('manifest.json').read_text())
result=dict(status='done',summary=provider+' observed '+Path('source/README.md').read_text(),
            questions=[],commands_run=[],artifacts=[],notes='')
if 'target_id' in manifest:
    assert Path('before/README.md').read_text() == 'hello\n'
    problem = 'mode=write finding' in prompt and 'fixed' not in prompt
    result=dict(status='done', summary='review', target_id=manifest['target_id'],questions=[],
                verdict='request_changes' if problem else 'approve',
                checked_paths=list(manifest['after']['hashes']),
                findings=['README.md:1 fix'] if problem else [])
""" + READER[READER.index("if provider=='codex':\n    path=home"):READER.index("with (home/'calls.jsonl'")]
SCRIPT = WRITER.replace("if '--help' in args:", f"""
if os.environ['AGENTRUN_ROLE']=='reviewer':
    exec({READER_SCRIPT!r})
    sys.exit(0)
{CATALOG}
if '--help' in args:""")


class Team(Fixture):
    def setUp(self):
        super().setUp()
        self.binary.write_text(SCRIPT)
        payload = dict(tool_name="Bash", tool_input={"command": PROBE})
        parent_hook(payload, True, self.runs)
        parent_hook(payload, False, self.runs)


class SharedTurns(Team):
    def test_reader_and_writer(self):
        service = self.service()
        for role in ("read", "write"):
            record = {}
            result = run_turn(service, dict(agent="claude", model="opus", access=role),
                              dict(task="mode=write", acceptance="", timeout=10, paths=["README.md"]),
                              threading.Event(), record.update)
            self.assertEqual(result["status"], "done")
            self.assertEqual(record["before"] == record["after"], role == "read")
        self.assertEqual((self.workspace / "notes.txt").read_text(), "uncommitted\n")
        self.assertIn("changed by claude", (self.workspace / "README.md").read_text())


class Tasks(Team):
    def setUp(self):
        super().setUp()
        from routing import HOST_FILE
        self.policy = json.loads(HOST_FILE.read_text())
        self.policy["enabled"] = True
        self.policy["profiles"] = {key: dict(agent=agent, model=MODELS[agent]) for key, agent in
                                   (("primary", "claude"), ("writer", "antigravity"), ("other", "codex"))}
        self.path = self.root / "routing.json"
        self.update()
        self.s = self.service(orchestrator=True, routing=str(self.path))

    def update(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.policy))
        tmp.replace(self.path)

    def submit(self, name, **kwargs):
        args = dict(plan_id="demo", task="investigate", capability="investigation",
                    paths=["README.md"], request_id=name)
        return self.s.call("task", args | kwargs)

    def wait(self, key, status=None, timeout=30):
        from orchestrate import LIVE
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = self.s.call("task_result", dict(task_id=key))
            if result["status"] == status or (not status and result["status"] not in LIVE):
                return result
            time.sleep(.02)
        self.fail(str(result)[:2000])

    def control(self, key, op, text="Checked against acceptance criteria"):
        return self.s.call("task_control", dict(task_id=key, operation=op, message=text))

    def test_dependencies_idempotency_policy_and_recovery(self):
        digest = self.s.call("policy", {})["policy_digest"]
        self.assertEqual(self.submit("small", capability="implementation", size="small")["executor"], "parent")
        key = self.submit("one")["task_id"]
        self.assertTrue(self.submit("one")["repeated"])
        with self.assertRaisesRegex(ValueError, "different content"):
            self.submit("one", task="changed")
        with self.assertRaisesRegex(ValueError, "Unknown task"):
            self.submit("two", depends_on=["missing"])
        second = self.submit("two", depends_on=[key])
        self.assertEqual(second["status"], "waiting")
        cancelled = self.submit("three", depends_on=[key], required=False)["task_id"]
        self.control(cancelled, "cancel")
        self.assertFalse(self.wait(cancelled)["attempts"])
        self.policy["profiles"]["primary"] = dict(agent="antigravity", model=MODELS["antigravity"])
        self.update()
        with self.assertRaisesRegex(ValueError, "Reclassify"):
            self.submit("four", policy_digest=digest)
        self.assertEqual(self.wait(key)["status"], "verified")
        self.control(key, "confirm")
        old = self.wait(second["task_id"])
        self.assertEqual(old["attempts"][0]["route"]["agent"], "claude")
        self.assertEqual(old["status"], "verified", old)
        self.control(second["task_id"], "confirm")
        self.assertTrue(self.s.call("task_status", {"plan_id": "demo"})["completed"])
        reload = self.submit("four")
        self.assertEqual(reload["resolved_profile"]["agent"], "antigravity")
        self.assertEqual(self.wait(reload["task_id"])["status"], "verified")
        self.s.close()
        self.s = self.service(orchestrator=True, routing=str(self.path))
        self.assertEqual(self.submit("one")["status"], "completed")
        events = (self.runs / "orchestration/events.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(line)["seq"] for line in events], list(range(1, len(events)+1)))
        self.assertNotIn("SECRET-TEXT", str(self.notices()))

    def test_question_and_individual_stop(self):
        key = self.submit("q", capability="documentation", language="ja", task="mode=needs-input")["task_id"]
        report = self.wait(key)
        self.assertEqual(report["status"], "needs_input", report)
        self.control(key, "reply", "mode=write")
        self.assertEqual(self.wait(key)["status"], "verified")
        hanging = self.submit("w", capability="documentation", language="ja", task="mode=write-hang")["task_id"]
        self.wait(hanging, "running")
        queued = self.submit("z")["task_id"]
        self.control(queued, "cancel")
        self.assertEqual(self.wait(queued)["attempts"], [])
        self.control(hanging, "cancel")
        self.assertEqual(self.wait(hanging)["status"], "cancelled")
        self.assertEqual((self.workspace / "notes.txt").read_text(), "uncommitted\n")

    def test_invalid_disabled_and_revoked(self):
        key = self.submit("first")["task_id"]
        second = self.submit("next", depends_on=[key])["task_id"]
        self.assertEqual(self.wait(key)["status"], "verified")
        self.policy["enabled"] = False
        self.update()
        self.control(key, "confirm")
        self.assertEqual(self.wait(second)["status"], "failed")
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.submit("disabled")
        self.path.write_text("{")
        with self.assertRaises(ValueError):
            self.submit("invalid")
        with self.assertRaises(ValueError):
            self.start(self.s, "claude")

    def test_same_provider_review_repair_and_limit(self):
        key = self.submit("code", capability="implementation", task="mode=write finding")["task_id"]
        first = self.wait(key)
        self.assertEqual(first["status"], "changes_requested", first)
        with self.assertRaises(ValueError):
            self.control(key, "confirm")
        self.control(key, "repair", "fixed mode=write")
        second = self.wait(key)
        self.assertEqual(second["status"], "verified", second)
        self.assertEqual(second["round"], 2)
        self.assertEqual(len(set(a["session_id"] for a in second["attempts"])), 4)
        self.assertEqual(len(set(a["route"]["agent"] for a in second["attempts"])), 1)
        self.control(key, "confirm")
        with self.assertRaises(ValueError):
            self.control(key, "recheck")

    def test_stale_and_hot_reload_auditor_only(self):
        key = self.submit("code", capability="implementation", task="mode=write")["task_id"]
        self.wait(key, "running")
        self.policy["rules"][3]["profile"] = "writer"
        self.update()
        done = self.wait(key)
        self.assertEqual(done["status"], "verified", done)
        self.assertEqual([a["route"]["agent"] for a in done["attempts"]], ["claude", "antigravity"])
        (self.workspace / "README.md").write_text("external edit\n")
        self.assertEqual(self.control(key, "confirm")["status"], "stale")
        self.control(key, "recheck", "Include the external change")
        self.assertEqual(self.wait(key)["status"], "verified")
        self.assertEqual(self.control(key, "confirm")["status"], "completed")
