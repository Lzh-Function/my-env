"""Synthetic providers drive the actual CLI adapters, hooks, model selection and service."""
import importlib.util
import json
import time
import threading
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_cross_review import FAKE as READER
from test_delegate_service import FAKE as WRITER, ROOT, RUNTIME, Fixture
from agent_cli import Reviewer
from shared_lease import PROBE, parent_hook
from shared_turn import run_turn

MODELS = {"codex": "gpt-test", "claude": "opus", "antigravity": "fake-flash-low"}
# Share protocol emulation with the two existing suites. The reader never receives the writer conversation.
CATALOG = READER[READER.index("home=Path"):READER.index("assert os.environ['AGENTRUN_ROLE']")]
READER_SCRIPT = READER[:READER.index("repair=prompt")] + r"""
ident=str(uuid.uuid4())
mode='read'
if (home/'sandbox-unavailable').exists():
    assert provider=='codex'
    assert 'approval_policy="never"' in args
    assert 'features.shell_tool=false' in args
    assert 'mcp_servers.capsule-input.required=true' in args
    assert 'Shell unavailable' in prompt and 'capsule-input MCP' in prompt
if 'parallel-probe' in prompt:
    import time
    folder=Path(os.environ['AGENTRUN_DIR']).parents[2]
    (folder/("arrived-"+provider)).touch()
    deadline=time.monotonic()+10
    while len(list(folder.glob("arrived-*")))!=2:
        assert time.monotonic()<deadline, "investigations failed to overlap"
        time.sleep(.05)
if 'rate-probe' in prompt and provider=='claude':
    print('quota exceeded',file=sys.stderr)
    sys.exit(1)
manifest=json.loads(Path('manifest.json').read_text())
if prompt.startswith("Propose scoped text edits"):
    name=next(iter(manifest['hashes']))
    assert all(p.relative_to("source").as_posix() in manifest["hashes"] for p in Path("source").rglob("*") if p.is_file())
    old=(Path('source')/name).read_text() if manifest["hashes"][name] else ""
    if "overlap-edit" in prompt:
        import time
        folder=Path(os.environ["AGENTRUN_DIR"]).parents[2]
        (folder/("editing-"+ident)).touch()
        deadline=time.monotonic()+8
        while len(list(folder.glob("editing-*"))) < 2:
            assert time.monotonic()<deadline, "parallel edits did not overlap"
            time.sleep(.02)
    result=dict(status="done",summary=provider+" edited "+name,questions=[],
                edits=[dict(path="notes.txt" if "wrong-target" in prompt else name,
                            old=old,new=old+"edited\n")])
elif 'target_id' in manifest:
    if 'README.md' in manifest.get('unchanged', []):
        assert not Path('before/README.md').exists()
    elif 'README.md' in manifest['before']['hashes'] and 'README.md' not in manifest['before'].get('uncaptured', []):
        expected = 'written by parent\n' if 'Use revised baseline' in prompt else 'hello\n'
        assert Path('before/README.md').read_text() == expected
    problem = 'mode=write finding' in prompt and 'fixed' not in prompt
    result=dict(status='done', summary='review', target_id=manifest['target_id'],questions=[],
                verdict='request_changes' if problem else 'approve',
                checked_paths=list(manifest['after']['hashes']),
                findings=['README.md:1 fix'] if problem else [])
    if 'scope-mismatch' in prompt and 'check again' not in prompt:
        result['checked_paths']=['source/README.md']
    if 'conflicting-approval' in prompt:
        result['findings'] = ['README.md:1 unresolved']
    if 'long-review' in prompt:
        result['summary'] = '監査結果' * 30000
else:
    result=dict(status='done',summary=provider+' observed '+Path('source/README.md').read_text(),
                questions=[],commands_run=[],artifacts=[],notes='')
""" + READER[READER.index("if provider=='codex':\n    path=home"):READER.index("with (home/'calls.jsonl'")]
SCRIPT = WRITER.replace("if '--help' in args:", f"""
if os.environ['AGENTRUN_ROLE']=='reviewer':
    exec({READER_SCRIPT!r})
    sys.exit(0)
{CATALOG}
if '--help' in args:""")


SCRIPT = SCRIPT.replace("if mode in ('write', 'write-hang'):", """
if 'join-probe' in prompt:
    assert 'claude observed' in prompt and 'antigravity observed' in prompt
if mode=='manual':
    assert provider=='antigravity' and 'implementation verified' in prompt
    Path('MANUAL.ja.md').write_text('通知の重複を防止します。')
if mode in ('write', 'write-hang'):""")


class NativeLogin(unittest.TestCase):
    def test_missing_or_expired_claude_login_stops_before_the_parent_probe(self):
        import native_orchestration as native
        with tempfile.TemporaryDirectory() as tmp, patch.object(native, "probe") as probe, \
                patch.object(native, "HOME", Path(tmp)):
            path = Path(tmp) / ".claude/.credentials.json"
            path.parent.mkdir()
            for data in (None, b"invalid", b"[]", b"{}", b'{"claudeAiOauth":{"accessToken":"secret","expiresAt":0}}',
                         b'{"claudeAiOauth":{"accessToken":"","expiresAt":9999999999999}}'):
                if data is not None:
                    path.write_bytes(data)
                for parent, child in (("antigravity", "claude"), ("claude", "codex"), ("codex", None)):
                    with self.assertRaisesRegex(SystemExit, "claude auth login") as error:
                        native.matrix({"worker_agent": parent}, MODELS, {}, child)
                    self.assertNotIn("secret", str(error.exception))
            probe.assert_not_called()
            probe.side_effect = RuntimeError("stop at probe")
            with self.assertRaisesRegex(RuntimeError, "stop at probe"):
                native.matrix({"worker_agent": "codex"}, MODELS, {}, "antigravity")
            path.write_text('{"claudeAiOauth":{"accessToken":"synthetic","expiresAt":9999999999999}}')
            with self.assertRaisesRegex(RuntimeError, "stop at probe"):
                native.matrix({"worker_agent": "antigravity"}, MODELS, {}, "claude")
            self.assertEqual(probe.call_count, 2)

    def test_authentication_failure_does_not_replay_an_unknown_write(self):
        from orchestrate import recovery
        for kind in ("authentication", "missing_authentication"):
            advice = recovery(dict(status="unknown", route={"access": "write"}, error_kind=kind))
            self.assertIn("Check live changes", advice)
            self.assertIn("Do not resubmit automatically", advice)
            self.assertIn("credentials", advice)


class Team(Fixture):
    def setUp(self):
        super().setUp()
        self.binary.write_text(SCRIPT)
        payload = dict(tool_name="Bash", tool_input={"command": PROBE})
        parent_hook(payload, True, self.runs)
        parent_hook(payload, False, self.runs)


class SharedTurns(Team):
    def test_artifact_reads_are_unavailable_to_worker_sessions(self):
        (self.workspace / "train.log").write_text("elapsed=123")
        with self.assertRaisesRegex(ValueError, "Unknown delegation action"):
            self.service().call("read_artifact", {"path": "train.log"})

    def test_reader_and_writer(self):
        service = self.service()
        for role in ("read", "write"):
            record = {}
            result = run_turn(service, dict(agent="claude", model="opus", access=role),
                              dict(task="mode=write", acceptance="", timeout=10, paths=["README.md"]),
                              threading.Event(), record.update)
            self.assertEqual(result["status"], "done")
            if role == "read":
                self.assertTrue(record["before"]["captured"])
                self.assertNotIn("after", record)
            else:
                self.assertNotEqual(record["before"], record["after"])
        self.assertEqual((self.workspace / "notes.txt").read_text(), "uncommitted\n")
        self.assertIn("changed by claude", (self.workspace / "README.md").read_text())


class Configured(Team):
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

    def wait(self, key, status=None, timeout=30, *, launched=False):
        from orchestrate import LIVE
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = self.s.call("task_result", dict(task_id=key))
            if result["status"] == status or (not status and result["status"] not in LIVE):
                if not launched or result["attempts"][-1].get("launched_at"):
                    return result
            time.sleep(.02)
        self.fail(str(result)[:2000])

    def control(self, key, op, text="Checked against acceptance criteria"):
        return self.s.call("task_control", dict(task_id=key, operation=op, message=text))


class Tasks(Configured):
    def test_stale_or_blocked_relays_do_not_recommend_ending_the_turn(self):
        import background_watch
        import inbox
        for primary in ("codex", "antigravity"):
            with patch.dict(self.s.config, worker_agent=primary), patch.dict(os.environ, AGENTRUN_TERMINAL_RELAY="1"), \
                    inbox.listener(self.s.live, inbox.WATCH_LOCK), inbox.listener(self.s.live, inbox.RELAY_LOCK):
                background_watch.Watch(self.s.live).check()
                for age, reason in ((0, "turn_pending"), (0, "ready"), (91, "ready"), (1, "screen_unavailable"),
                                    (1, "input_pending"), (1, "disabled"), (0, "invalid")):
                    inbox.write_json(self.s.live / inbox.RELAY_STATUS, {"at": time.time() - age, "reason": reason})
                    self.assertEqual(self.s.coordinator.wait_action(),
                                     "await_notice" if not age and reason != "invalid" else "task_wait")
            inbox.write_json(self.s.live / inbox.RELAY_STATUS, {"at": time.time(), "reason": "ready"})
            with patch.dict(self.s.config, worker_agent=primary):
                self.assertIsNone(self.s.call("policy", {})["idle_delivery"])
                self.assertEqual(self.s.coordinator.wait_action(), "task_wait")

    def test_session_log_hook_while_children_hold_workspace(self):
        from shared_lease import child_lease
        hooks = ROOT / "common/hooks"
        env = dict(os.environ, PYTHONPATH=str(RUNTIME), AGENTRUN_ROLE="orchestrator", AGENTRUN_DIR=str(self.runs),
                   AGENTRUN_SESSION_LOG_INTERVAL="1", SLURM_JOB_ID="100")

        def hook(script, **payload):
            result = subprocess.run([sys.executable, str(hooks / script)], input=json.dumps(payload), env=env,
                                    text=True, capture_output=True, check=True, timeout=10)
            return result.stdout

        log = self.s.live / "session_log.md"
        with child_lease(self.runs, False, threading.Event()), child_lease(self.runs, False, threading.Event()):
            (self.s.live / ".session_log_clock.json").write_text('{"anchor":1,"idle":false}')
            progress = hook("update_run_status.py", hook_event_name="PostToolUse", tool_name="Bash")
            self.assertIn("agent-delegate session-log --progress", progress)
            stop = hook("session_log.py", hook_event_name="Stop", session_id="parent")
            self.assertIn("agent-delegate session-log '", stop)
            self.assertNotIn("session_log.md", stop + progress)
            self.assertEqual(hook("session_log.py", hook_event_name="Stop", stop_hook_active=True), "")
            hook("block_dangerous_command.py", hook_event_name="PreToolUse", tool_name="Bash",
                 tool_input={"command": "agent-delegate session-log --progress '調査を依頼'"})
            self.s.call("session_log", dict(summary="調査を依頼", progress=True))
        with child_lease(self.runs, True, threading.Event()):
            self.s.call("session_log", dict(summary="調査を確認"))
            for args in (dict(summary="2\nlines"), dict(summary="x", path="README.md"), dict(summary="x"*161)):
                with self.assertRaises(ValueError):
                    self.s.call("session_log", args)
        lines = log.read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].endswith(" （途中）調査を依頼"))
        self.assertTrue(lines[1].endswith(" 調査を確認"))
        log.unlink()
        for link in (os.symlink, os.link):
            link(self.workspace / "README.md", log)
            with self.assertRaises(ValueError):
                self.s.call("session_log", dict(summary="no"))
            log.unlink()
        self.assertEqual((self.workspace / "README.md").read_text(), "hello\n")
        self.assertFalse(self.s.coordinator.pool.quarantine)

    def test_notification_and_wait_for_any_task_without_polling(self):
        import fcntl
        from concurrent.futures import ThreadPoolExecutor

        import background_watch
        import inbox
        inbox.write_json(self.s.live / inbox.RELAY_STATUS, {"reason": "turn_pending", "at": time.time()})
        with patch.dict(os.environ, AGENTRUN_TERMINAL_RELAY="1"), inbox.listener(self.s.live, inbox.WATCH_LOCK):
            background_watch.Watch(self.s.live).check()
            self.assertEqual(self.s.coordinator.wait_action(), "task_wait")  # no native Claude listener
            self.assertIsNone(self.s.call("policy", {})["idle_delivery"])
            with os.fdopen(inbox.wake_lock(self.s.live, create=True), "wb") as listener:
                fcntl.flock(listener, fcntl.LOCK_EX)
                self.assertIsNone(self.s.call("policy", {})["idle_delivery"])  # no heartbeat
                inbox.write_json(self.s.live / inbox.WAKE_STATUS, time.time())
                self.assertEqual(self.s.call("policy", {})["idle_delivery"], "claude_hook")
                first = self.submit("writer", capability="documentation", language="ja", task="mode=write-hang")
                self.assertEqual(first["next_action"], "await_notice")
                with patch.dict(os.environ, AGENTRUN_TERMINAL_RELAY="0"):
                    self.assertEqual(self.s.coordinator.wait_action(), "task_wait")
            self.assertEqual(self.s.coordinator.wait_action(), "task_wait")
        inbox.write_json(self.s.live / inbox.RELAY_STATUS, {"reason": "disabled", "at": time.time()})
        second = self.submit("queued")
        self.assertEqual(second["next_action"], "task_wait")
        ids = [first["task_id"], second["task_id"]]
        params = dict(task_ids=ids, timeout=10)
        with ThreadPoolExecutor(max_workers=1) as pool:
            waiting = pool.submit(self.s.call, "task_wait", params)
            self.assertFalse(waiting.done())
            self.control(ids[1], "cancel")
            answer = waiting.result(timeout=5)
        self.assertFalse(answer["timed_out"])
        self.assertEqual(answer["tasks"][1]["status"], "cancelled")
        self.assertTrue(any(m.get("delegation") == ids[1] and m.get("outcome") == "cancelled"
                            for m in map(inbox.read, inbox.pending(self.s.live))))
        self.assertFalse(self.s.call("task_wait", params)["timed_out"])
        self.assertTrue(self.s.call("task_wait", dict(task_ids=ids[:1], timeout=1))["timed_out"])
        self.control(ids[0], "cancel")
        for bad in (dict(task_ids=[]), dict(task_ids=ids*2), dict(timeout=0), dict(timeout=541), dict(timeout=True)):
            with self.assertRaises(ValueError):
                self.s.call("task_wait", params | bad)

    def test_large_japanese_report_survives_restart_and_pages_without_another_turn(self):
        import task_report
        import inbox
        from review_snapshot import canonical, digest
        self.binary.write_text(SCRIPT.replace("summary=provider+", 'summary="実測🧪"*60000+provider+'))
        key = self.submit("long")["task_id"]
        result = self.wait(key)
        self.assertEqual(result["status"], "verified", result.get("error"))
        self.assertTrue(inbox.pending(self.runs / "live"))
        attempt = result["attempts"][0]
        self.assertTrue(attempt["report"]["truncated"])
        ref = attempt["report_ref"]
        self.assertEqual(ref["report_attempt"], 1)
        self.assertGreater(ref["bytes"], 65536)
        self.assertLess(self.s.coordinator.path.stat().st_size, task_report.INLINE)
        self.s.close()
        self.s = self.service(orchestrator=True, routing=str(self.path))
        parts, offset = [], 0
        while offset is not None:
            page = self.s.call("task_result", dict(task_id=key, report_attempt=1, offset=offset))
            self.assertEqual(page["sha256"], ref["sha256"])
            parts.append(page["content"])
            offset = page["next_offset"]
        raw = "".join(parts)
        self.assertEqual(digest(raw.encode()), ref["sha256"])
        self.assertEqual(json.loads(raw)["summary"], "実測🧪"*60000 + "claude observed hello\n")
        self.assertEqual(canonical(json.loads(raw)), raw.encode())
        self.assertEqual(self.s.call("task_status", dict(task_id=key))["attempt"], 1)
        for number, offset in ((0, 0), (True, 0), (2, 0), (1, -1), (1, len(raw) + 1), (1, False)):
            with self.assertRaises(ValueError):
                self.s.call("task_result", dict(task_id=key, report_attempt=number, offset=offset))
        path = self.s.store / "orchestration/reports" / ref["sha256"]
        path.write_bytes(b"x" * ref["bytes"])
        with self.assertRaisesRegex(ValueError, "damaged"):
            self.s.call("task_result", dict(task_id=key, report_attempt=1))
        path.unlink()
        path.symlink_to(self.workspace / "README.md")
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.s.call("task_result", dict(task_id=key, report_attempt=1))

    def test_report_byte_boundary_and_schema_are_independent(self):
        import task_report
        from delegate import REPORT_SCHEMA
        from agent_cli import ProviderError
        from review_snapshot import canonical
        from review_schema import validate
        report = dict(status="done", summary="測定", notes="", artifacts=[], commands_run=[], questions=[])
        report["notes"] = "a" * (8 * 1024 * 1024 - len(canonical(report)))
        task_report.check(report, REPORT_SCHEMA)
        with self.assertRaisesRegex(ValueError, "string too long"):
            validate(report, REPORT_SCHEMA)
        report["notes"] += "a"
        with self.assertRaisesRegex(ProviderError, "8 MiB"):
            task_report.check(report, REPORT_SCHEMA)
        report["notes"] = ""
        report["questions"] = "not a list"
        with self.assertRaisesRegex(ValueError, "array"):
            task_report.check(report, REPORT_SCHEMA)

    def test_unready_parent_is_refused_before_receipt_and_can_reuse_request(self):
        (self.runs / "orchestration/parent.json").unlink()
        policy = self.s.call("policy", {})
        self.assertFalse(policy["hooks_ready"])
        self.assertIn(PROBE, policy["hook_setup"])
        self.assertEqual(self.submit("local", capability="conversation")["executor"], "parent")
        with self.assertRaisesRegex(ValueError, PROBE) as error:
            self.submit("first")
        self.assertEqual(error.exception.kind, "hooks_not_ready")
        self.assertEqual(self.s.call("task_status", {})["tasks"], [])
        self.assertEqual(self.s.coordinator.data["requests"], {})
        payload = dict(tool_name="Bash", tool_input={"command": PROBE + "; agent-delegate policy"})
        parent_hook(payload, True, self.runs)
        with self.assertRaises(ValueError):
            self.submit("first")
        parent_hook(payload, False, self.runs)
        key = self.submit("first")["task_id"]
        self.assertEqual(self.wait(key)["status"], "verified")

    def test_parent_read_pages_and_protects_private_inputs(self):
        (self.workspace / "long").write_text("文" * 33000)
        (self.workspace / "link").symlink_to("README.md")
        (self.workspace / ".gitignore").write_text("ignored\n")
        (self.workspace / "ignored").write_text("ignore me")
        for path in ("link", "../outside", ".env", "ignored", "absent", "/etc/passwd"):
            with self.assertRaises(ValueError, msg=path):
                self.s.call("read", {"path": path})
        first = self.s.call("read", {"path": "long"})
        second = self.s.call("read", {"path": "long", "offset": first["next_offset"]})
        self.assertIsNone(second["next_offset"])
        self.assertEqual(first["sha256"], second["sha256"])
        self.assertEqual(first["content"] + second["content"], "文" * 33000)
        self.assertFalse(self.s.coordinator.pool.quarantine)

    def test_artifact_is_parent_only_and_never_becomes_evidence(self):
        from review_snapshot import digest
        from shared_workspace import evidence
        name = "benchmark/results/t1-raw-20261210/logs/train.log"
        log = self.workspace / name
        log.parent.mkdir(parents=True)
        (self.workspace / ".gitignore").write_text("benchmark/results/\n")
        text = "測定🧪" * 19000 + "\nelapsed=123.456"
        log.write_text(text)
        with self.assertRaisesRegex(ValueError, "delegate_read_artifact"):
            self.s.call("read", dict(path=name))
        with self.assertRaises(ValueError):
            self.s.call("read", dict(path=name, allow_ignored=True))
        first = self.s.call("read_artifact", dict(path=name))
        self.assertTrue(first["parent_only"])
        self.assertEqual(first["sha256"], digest(text.encode()))
        self.assertEqual(first["bytes"], len(text.encode()))
        self.assertEqual(first["next_offset"], 32768)
        cursor = dict(path=name, offset=first["next_offset"], sha256=first["sha256"])
        second = self.s.call("read_artifact", cursor)
        self.assertEqual(first["content"] + second["content"], text)
        self.assertIsNone(second["next_offset"])
        self.assertFalse(self.s.coordinator.path.exists())  # no task record for a parent read
        log.write_text(text + "\nmore")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.s.call("read_artifact", cursor)
        for bad in ({"offset": 2}, {"offset": -1}, {"tail": True}, {"offset": False},
                    {"tail": 0}, {"tail": 32769}, {"tail": 1, "offset": 2}, {"paths": [name]}):
            with self.subTest(args=bad), self.assertRaises(ValueError):
                self.s.call("read_artifact", dict(path=name, **bad))
        with self.assertRaisesRegex(ValueError, "Ignored files"):
            evidence(self.workspace, [name])
        job = self.submit("ignored", paths=[name])
        failed = self.wait(job["task_id"])
        self.assertEqual(failed["status"], "failed")
        self.assertNotIn("launched_at", failed["attempts"][0])
        self.assertNotIn("elapsed=123.456", json.dumps(failed))
        self.assertNotIn("elapsed=123.456", self.s.coordinator.path.read_text())
        log.write_text("x" * (3 * 1024 * 1024) + "測定終了")
        last = self.s.call("read_artifact", dict(path=name, tail=4))
        self.assertEqual(last["content"], "測定終了")
        self.assertIsNone(last["next_offset"])

    def test_artifact_read_refuses_writers_and_unsafe_state(self):
        from shared_lease import child_lease
        args = {"path": "train.log"}
        (self.workspace / "train.log").write_text("elapsed=17")
        with child_lease(self.runs, True, threading.Event()), self.assertRaisesRegex(ValueError, "busy"):
            self.s.call("read_artifact", args)
        marker = self.runs / "orchestration/owner-d-test"
        marker.touch()
        with self.assertRaisesRegex(ValueError, "busy"):
            self.s.call("read_artifact", args)
        marker.unlink()
        self.s.coordinator.pool.quarantine = True
        with self.assertRaisesRegex(ValueError, "uncertain"):
            self.s.call("read_artifact", args)

    def codex_readers(self, marker):
        self.policy["profiles"]["primary"] = dict(agent="codex", model=MODELS["codex"], effort="high")
        self.update()
        prepare = Reviewer.prepare_input_transport

        def simulate(peer, directory, cancelled):
            (peer.home / marker).touch()
            prepare(peer, directory, cancelled)

        return patch.object(Reviewer, "prepare_input_transport", simulate)

    def test_three_codex_investigations_share_with_parent_without_nested_mounts(self):
        (self.workspace / ".gitignore").write_text("*.log\n")
        (self.workspace / "run.log").write_text("only parent sees this")
        arrived = threading.Barrier(4, timeout=25)
        release = threading.Event()
        turn = Reviewer.turn

        def wait_for_parent(peer, *args, **kwargs):
            arrived.wait()
            if not release.wait(10):
                raise TimeoutError("Parent read did not finish")
            return turn(peer, *args, **kwargs)

        with self.codex_readers("sandbox-unavailable"), patch.object(Reviewer, "turn", wait_for_parent):
            # Accept a redundant --parallel on a reader without granting edit access.
            jobs = [self.submit(f"i{i}", parallel=i == 2)["task_id"] for i in range(3)]
            try:
                arrived.wait()
                self.assertEqual(self.s.call("read", {"path": "README.md"})["content"], "hello\n")
                result = self.s.call("read_artifact", {"path": "run.log"})
                self.assertEqual(result["content"], "only parent sees this")
                self.assertFalse(any(self.s.worker_home.glob(".team-*/input/source/run.log")))
                parent_hook(dict(tool_name="Read", tool_input={"file_path": "README.md"}), True, self.runs)
                parent_hook(dict(tool_name="Read", tool_input={"file_path": "README.md"}), False, self.runs)
                shell = dict(tool_name="Bash", tool_input={"command": "touch x"})
                parent_hook(shell, True, self.runs)
                (self.workspace / "x").touch()
                parent_hook(shell, False, self.runs)
            finally:
                release.set()
            results = [self.wait(key) for key in jobs]
        for result in results:
            self.assertEqual(result["status"], "verified", result.get("error"))
            self.assertEqual(result["workspace_mode"], "captured_files")
            self.assertFalse(result["input_access"]["shell_sandbox_available"])
            self.assertEqual(result["input_access"]["transport"], "capsule-input MCP")
        self.assertEqual(len({r["attempts"][0]["session_id"] for r in results}), 3)

    def test_nested_mount_failure_keeps_edits_and_their_independent_audits(self):
        with self.codex_readers("sandbox-unavailable"):
            for parallel in (False, True):
                if parallel:
                    (self.workspace / "README.md").write_text("hello\n")
                receipt = self.submit("edit" + str(parallel), capability="implementation",
                                      parallel=parallel, task="mode=write")
                self.assertEqual(receipt["workspace_mode"], "scoped_edits" if parallel else "shared_workspace")
                result = self.wait(receipt["task_id"])
                self.assertEqual(result["status"], "verified", result.get("error"))
                work, review = result["attempts"]
                self.assertEqual(review["report"]["verdict"], "approve")
                self.assertFalse(review["input_access"]["shell_sandbox_available"])
                if parallel:
                    self.assertFalse(work["input_access"]["shell_sandbox_available"])

    def test_unsafe_sandbox_blocks_review_and_retry_never_repeats_the_edit(self):
        with self.codex_readers("sandbox-policy-broken"):
            key = self.submit("unsafe", capability="implementation", task="mode=write")["task_id"]
            failed = self.wait(key)
            self.assertEqual(failed["error_kind"], "sandbox_probe_failed")
            self.assertNotIn("launched_at", failed["attempts"][1])
            summary = self.s.call("task_status", {"task_id": key})
            self.assertFalse(summary["retryable_now"])
            self.assertIn("Edits are live", summary["recovery"])
        self.control(key, "retry", "Fixed the sandbox")
        result = self.wait(key)
        self.assertEqual(result["status"], "verified", result.get("error"))
        self.assertEqual([a["phase"] for a in result["attempts"]], ["work", "review", "review"])

    def test_parallel_scoped_writers_and_reviews(self):
        import scoped_edits

        both_publishing = threading.Barrier(2, timeout=8)
        publish = scoped_edits.publish

        def simultaneous(*args):
            both_publishing.wait()
            return publish(*args)

        self.enterContext(patch.object(scoped_edits, "publish", simultaneous))
        self.policy["profiles"]["primary"]["by_size"] = {"large": {"effort": "high"}}
        self.update()
        left, right = [self.submit("edit-" + size, task="overlap-edit", capability="implementation",
                                   size=size, parallel=True, paths=[path])["task_id"]
                       for path, size in [("README.md", "standard"), ("src/new.py", "large")]]
        attempts = []
        for key in (left, right):
            item = self.wait(key)
            self.assertEqual(item["status"], "verified", item.get("error"))
            write, review = item["attempts"]
            self.assertNotEqual(write["session_id"], review["session_id"])
            self.assertEqual(review["route"]["effort"], "high")
            attempts.append(write)
            self.control(key, "confirm")
        self.assertLess(max(a["launched_at"] for a in attempts), min(a["ended_at"] for a in attempts))
        self.assertEqual(attempts[1]["route"]["effort"], "high")
        self.assertEqual((self.workspace / "README.md").read_text(), "hello\nedited\n")
        self.assertEqual((self.workspace / "src/new.py").read_text(), "edited\n")
        self.assertEqual((self.workspace / "notes.txt").read_text(), "uncommitted\n")
        self.assertTrue(self.s.call("task_status", dict(plan_id="demo"))["completed"])

    def test_parallel_rejects_unsafe_proposals(self):
        for paths in ([], ["nested", "nested/file"], ["file", "FILE"], [".gitignore"]):
            with self.assertRaises(ValueError):
                self.submit("bad", parallel=True, capability="implementation", paths=paths)
        key = self.submit("wrong", task="wrong-target", capability="implementation", parallel=True)["task_id"]
        self.assertEqual(self.wait(key)["status"], "failed")
        self.assertEqual((self.workspace / "notes.txt").read_text(), "uncommitted\n")
        self.assertEqual((self.workspace / "README.md").read_text(), "hello\n")

    def test_replan_graph_and_preserve_contract(self):
        left = self.submit("left")["task_id"]
        right = self.submit("right")["task_id"]
        key = self.submit("next", depends_on=[left])["task_id"]
        child = self.submit("last", depends_on=[key])["task_id"]
        different = self.submit("other", plan_id="other")["task_id"]
        request = dict(task_id=key, operation="replan", message="Compare the two conclusions",
                       override="other", size="large", effort="high", depends_on=[left, right],
                       task="Compare evidence", request_id="revision")
        for deps in ([child], [key], [different], [right, right]):
            with self.assertRaises(ValueError):
                self.s.call("task_control", dict(request, depends_on=deps))
        updated = self.s.call("task_control", request)
        self.assertEqual(updated["revision"], 1)
        self.assertTrue(self.s.call("task_control", request)["repeated"])
        self.assertEqual(updated["resolved_profile"]["agent"], "codex")
        self.assertEqual(updated["resolved_profile"]["effort"], "high")
        self.assertEqual(self.wait(left)["status"], "verified")
        self.control(left, "confirm")
        self.assertEqual(self.wait(key, "waiting")["attempts"], [])
        self.assertEqual(self.wait(right)["status"], "verified")
        self.control(right, "confirm")
        self.assertEqual(self.wait(key)["status"], "verified")
        self.control(key, "confirm")
        self.assertEqual(self.wait(child)["status"], "verified")
        with self.assertRaises(ValueError):
            self.control(key, "replan")

    def test_findings_switch_the_implementer_without_resetting_audit(self):
        key = self.submit("issue", task="mode=write finding", capability="implementation")["task_id"]
        self.assertEqual(self.wait(key)["status"], "changes_requested")
        args = dict(task_id=key, operation="replan", override="other", message="fixed mode=write")
        with self.assertRaises(ValueError):
            self.s.call("task_control", dict(args, paths=["different"]))
        self.s.call("task_control", args)
        done = self.wait(key)
        self.assertEqual(done["status"], "verified", done.get("error"))
        self.assertEqual(done["round"], 2)
        self.assertEqual([a["route"]["agent"] for a in done["attempts"]],
                         ["claude", "claude", "codex", "claude"])
        self.assertEqual(done["attempts"][2]["route"]["size"], "large")
        self.assertEqual(self.control(key, "confirm")["status"], "completed")

    def test_replan_budget_and_dependency_recovery(self):
        self.policy["execution"]["max_replans"] = 1
        self.update()
        gate = self.submit("gate")["task_id"]
        first = self.submit("first", depends_on=[gate])["task_id"]
        later = self.submit("later", depends_on=[gate])["task_id"]
        updated = dict(operation="replan", task_id=first, depends_on=[later], message="Need later evidence")
        self.s.call("task_control", updated)
        self.assertTrue(self.s.call("task_control", updated)["repeated"])
        with self.assertRaisesRegex(ValueError, "limit"):
            self.s.call("task_control", dict(updated, request_id="fresh"))
        self.control(gate, "cancel")
        self.assertEqual(self.wait(first)["status"], "dependency_failed")
        self.assertEqual(self.wait(later)["status"], "dependency_failed")
        self.s.call("task_control", dict(updated, task_id=later, depends_on=[]))
        self.assertEqual(self.wait(later)["status"], "verified")

    def test_status_waits_for_review_and_emits_observation_events(self):
        key = self.submit("wait", capability="implementation", task="mode=write")["task_id"]
        for args in (dict(wait_seconds=1), dict(task_id=key, wait_seconds=21),
                     dict(task_id=key, wait_seconds=True)):
            with self.assertRaises(ValueError):
                self.s.call("task_status", args)
        final = self.s.call("task_status", dict(task_id=key, wait_seconds=20))
        self.assertEqual(final["status"], "verified", final)
        events = [json.loads(line) for line in (self.runs / "orchestration/events.jsonl").read_text().splitlines()]
        self.assertEqual([(e["phase"], e["capability"], e["agent"], e["access"]) for e in events
                          if e["status"] in ("running", "reviewing")],
                         [("work", "implementation", "claude", "write"),
                          ("review", "code_review", "claude", "read")])
        self.assertTrue(all(e["task_id"] == key and e["parent_run_id"] == "r1" for e in events))
        self.assertNotIn("mode=write", str(events))
        self.assertNotIn("README.md", str(events))
        self.assertNotIn("SECRET-TEXT", str(events))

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
        self.wait(hanging, "running", launched=True)
        with self.assertRaisesRegex(ValueError, "busy"):
            self.s.call("read", {"path": "README.md"})
        with self.assertRaisesRegex(ValueError, "busy"):
            self.s.call("read_artifact", {"path": "run.log"})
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

    def test_default_review_limit_is_saved_at_submission_and_counts_the_first_review(self):
        key = self.submit("default", capability="implementation", task="mode=write finding")["task_id"]
        first = self.wait(key)
        self.assertEqual((first["round"], first["status"]), (1, "changes_requested"))
        self.policy["execution"]["max_review_rounds"] = 1
        self.update()
        self.assertEqual(self.s.call("policy", {})["limits"]["max_review_rounds"], 1)
        self.s.close()
        self.s = self.service(orchestrator=True, routing=str(self.path))
        self.assertEqual(self.wait(key)["limits"]["max_review_rounds"], 5)
        for number in range(2, 6):
            self.control(key, "repair", f"mode=write attempt {number}")
            task = self.wait(key)
            self.assertEqual(task["round"], number)
            self.assertEqual(task["status"], "changes_requested" if number < 5 else "blocked")
        self.assertEqual(task["error_kind"], "review_limit")
        with self.assertRaisesRegex(ValueError, "No review round"):
            self.control(key, "repair", "Try again")
        (self.workspace / "README.md").write_text("hello\n")
        next_key = self.submit("new", capability="implementation", task="mode=write finding")["task_id"]
        new = self.wait(next_key)
        self.assertEqual(new["limits"]["max_review_rounds"], 1)
        self.assertEqual((new["round"], new["status"], new["error_kind"]), (1, "blocked", "review_limit"))

    def test_same_provider_review_repair_and_limit(self):
        self.policy["execution"]["max_review_rounds"] = 2
        self.update()
        key = self.submit("code", capability="implementation", task="mode=write finding long-review")["task_id"]
        first = self.wait(key)
        self.assertEqual(first["status"], "changes_requested", first)
        self.assertEqual(first["attempts"][1]["report_ref"]["report_attempt"], 2)
        with self.assertRaises(ValueError):
            self.control(key, "confirm")
        self.control(key, "repair", "fixed mode=write")
        second = self.wait(key)
        self.assertEqual(second["status"], "verified", second)
        self.assertEqual(second["round"], 2)
        self.assertEqual(second["attempts"][3]["report_ref"]["report_attempt"], 4)
        original = self.s.call("task_result", dict(task_id=key, report_attempt=2))
        self.assertIn("README.md:1 fix", original["content"])
        self.assertEqual(len(set(a["session_id"] for a in second["attempts"])), 4)
        self.assertEqual(len(set(a["route"]["agent"] for a in second["attempts"])), 1)
        self.control(key, "confirm")
        with self.assertRaises(ValueError):
            self.control(key, "recheck")

    def test_approval_with_findings_cannot_be_confirmed_even_with_full_coverage(self):
        key = self.submit("conflict", capability="implementation", task="mode=write conflicting-approval")["task_id"]
        first = self.wait(key)
        self.assertEqual((first["status"], first["error_kind"]), ("changes_requested", "unresolved_findings"))
        with self.assertRaises(ValueError):
            self.control(key, "confirm")

    def test_approval_with_wrong_paths_requires_a_recheck_without_repeating_the_edit(self):
        key = self.submit("scope", capability="implementation", task="mode=write scope-mismatch")["task_id"]
        first = self.wait(key)
        self.assertEqual((first["status"], first["error_kind"]), ("changes_requested", "review_coverage"))
        status = self.s.call("task_status", dict(task_id=key))
        self.assertEqual(status["next_action"], "recheck")
        self.assertIn("Do not repeat the edits", status["recovery"])
        with self.assertRaises(ValueError):
            self.control(key, "confirm")
        self.control(key, "recheck", "check again using workspace-relative paths")
        second = self.wait(key)
        self.assertEqual(second["status"], "verified")
        self.assertEqual([a["phase"] for a in second["attempts"]], ["work", "review", "review"])
        self.assertEqual(self.control(key, "confirm")["status"], "completed")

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
        self.assertEqual(self.control(key, "confirm", "Checked revised inputs")["status"], "completed")


class Recovery(Configured):
    def check_now(self):
        with self.s.coordinator.pool.lock:
            self.s.coordinator.notices.next_check = 0
            self.s.coordinator.check_notices()

    def test_read_report_does_not_become_unread_when_confirm_finds_changed_inputs(self):
        import inbox
        import parent_wait
        key = self.submit("stale-review", capability="implementation", task="mode=write")["task_id"]
        self.s.call("task_wait", {"task_ids": [key], "timeout": 20})
        [first] = inbox.take(self.s.live, "hook-midturn")
        inbox.track_receipts(self.s.live, [first])
        self.assertEqual(self.wait(key)["status"], "verified")
        (self.workspace / "README.md").write_text("external edit\n")
        stale = self.control(key, "confirm")
        self.assertEqual((stale["status"], stale["next_action"], stale["notice_state"]),
                         ("stale", "recheck", "retrieved"))
        [changed] = inbox.take(self.s.live, "hook-midturn")
        self.assertIn("（計画 demo）（状態のみ）", inbox.receipt(changed))
        self.assertTrue(changed["informational"])
        self.assertNotIn("結果未取得", inbox.receipt(changed))
        inbox.track_receipts(self.s.live, [changed])
        self.assertFalse(inbox.check_receipts(self.s.live, "Continuing the integration."))
        self.assertNotIn("visible", inbox.notification_progress(self.s.live)[first["id"]])
        self.assertFalse(parent_wait.snapshot(self.s.live)[1])
        self.s.close()
        self.s = self.service(orchestrator=True, routing=str(self.path))
        with patch("task_notice.RESULT_GRACE", 0):
            self.check_now()
            self.assertFalse(inbox.pending(self.s.live))
            self.assertFalse(parent_wait.snapshot(self.s.live)[1])
            self.control(key, "recheck", "Audit the changed input")
            self.s.call("task_wait", {"task_ids": [key], "timeout": 20})
            [new] = inbox.take(self.s.live, "hook-midturn")
            self.assertEqual(new["outcome"], "verified")
            self.assertFalse(new["informational"])
            inbox.track_receipts(self.s.live, [new])
            self.assertEqual(inbox.check_receipts(self.s.live, ""), [inbox.receipt(new)])
            self.check_now()
            [again] = inbox.take(self.s.live, "hook-stop")
            self.assertEqual(again["notice_of"], new["id"])
            self.assertIn("結果未取得", inbox.receipt(again))

    def test_terminal_stale_without_retrieval_stays_inspectable_without_any_wait_or_reminder(self):
        import inbox
        import parent_wait
        self.policy["execution"].update(max_replans=0)
        self.update()
        key = self.submit("terminal")["task_id"]
        self.s.call("task_wait", {"task_ids": [key], "timeout": 20})
        (self.workspace / "README.md").write_text("new input\n")
        stale = self.control(key, "confirm")
        self.assertEqual(stale["notice_state"], "informational")
        self.assertIsNone(stale["next_action"])
        [changed] = inbox.take(self.s.live, "hook-stop")
        self.assertEqual(changed["outcome"], "stale")
        inbox.track_receipts(self.s.live, [changed])
        with patch("task_notice.RESULT_GRACE", 0):
            for _ in range(3):
                self.check_now()
                self.assertFalse(inbox.pending(self.s.live))
                self.assertEqual(parent_wait.stop_action(self.s.live), (None, 0))
                self.assertFalse(inbox.check_receipts(self.s.live, ""))
        self.assertNotIn("read", inbox.notification_progress(self.s.live)[changed["id"]])
        self.assertFalse(self.s.call("task_status", {"plan_id": "demo"})["completed"])
        result = self.wait(key)
        self.assertEqual(result["status"], "stale")
        self.assertEqual(result["notice_state"], "retrieved")
        self.assertIn("observed", result["attempts"][0]["report"]["summary"])

    def test_upgrade_of_old_stale_receipts_quiets_the_wait_without_fabricating_a_read(self):
        import inbox
        import parent_wait
        keys = []
        for i, limit in enumerate((0, 3)):
            self.policy["execution"].update(max_replans=limit)
            self.update()
            key = self.submit("old-" + str(i))["task_id"]
            self.wait(key, "verified")
            (self.workspace / "README.md").write_text("revision " + str(i))
            self.assertEqual(self.control(key, "confirm")["status"], "stale")
            keys.append(key)
        inbox.take(self.s.live, "hook-stop")
        self.s.close()
        # Old services stored a posted or reminded receipt for the stale decision.
        # There is no longer proof that the report was retrieved before confirmation.
        store = self.s.store / "orchestration"
        ledger = store / "tasks.json"
        data = json.loads(ledger.read_text())
        for key, state in zip(keys, ("posted", "reminded")):
            task = data["tasks"][key]
            task.pop("retrieved_attempt")
            task.pop("notice_informational")
            receipt = store / "notices" / (key + ".json")
            receipt.write_text(json.dumps(dict(json.loads(receipt.read_text()), status=state)))
            parent_wait.publish(self.s.live, key, "stale")
        ledger.write_text(json.dumps(data))
        self.s = self.service(orchestrator=True, routing=str(self.path))
        with patch("task_notice.RESULT_GRACE", 0):
            self.check_now()
        self.assertFalse(inbox.pending(self.s.live))
        self.assertEqual(parent_wait.stop_action(self.s.live), (None, 0))
        for key, action in zip(keys, (None, "replan")):
            record = self.s.call("task_status", {"task_id": key})
            self.assertEqual(record["notice_state"], "informational")
            self.assertEqual(record["next_action"], action)
            self.assertEqual(record["status"], "stale")
            self.assertEqual(record["attempt"], 1)

    def test_confirmation_before_first_delivery_keeps_one_public_line_without_an_obsolete_instruction(self):
        import inbox
        for accepted in (False, True):
            key = self.submit("early-" + str(accepted))["task_id"]
            self.wait(key, "verified")
            if accepted:
                self.control(key, "confirm")
            [first] = inbox.take(self.s.live, "hook-midturn")
            self.assertIn(key + " verified（計画 demo）（状態のみ）", inbox.receipt(first))
            self.assertNotIn("delegate_task_result", first["text"])
            self.assertEqual("Already confirmed" in first["text"], accepted)
            inbox.track_receipts(self.s.live, [first])
            self.assertFalse(inbox.check_receipts(self.s.live, ""))
            self.assertNotIn("visible", inbox.notification_progress(self.s.live)[first["id"]])

    def test_read_after_reminder_queued_retires_only_that_reminder_before_handoff(self):
        import history_delivery
        import inbox
        key = self.submit("race")["task_id"]
        self.s.call("task_wait", {"task_ids": [key], "timeout": 20})
        [first] = inbox.take(self.s.live, "hook-midturn")
        inbox.track_receipts(self.s.live, [first])
        with patch("task_notice.RESULT_GRACE", 0):
            self.check_now()
        [queued] = inbox.pending(self.s.live)
        self.wait(key, "verified")
        user = inbox.put(self.s.live, "user", "continue")
        self.assertEqual([item["id"] for item in inbox.take(self.s.live, "hook-stop")], [user["id"]])
        self.assertFalse(inbox.check_receipts(self.s.live, ""))
        progress = inbox.notification_progress(self.s.live)
        self.assertIn("read", progress[first["id"]])
        self.assertNotIn("handoff", progress[queued.stem])
        rows = {item["id"]: item for item in history_delivery.snapshot(self.runs, set())}
        self.assertEqual(rows[queued.stem]["state"], "retired")
        self.assertIn("（計画 demo）", rows[first["id"]]["receipt"])
        self.assertNotIn("visible_at", rows[first["id"]])

    def test_second_review_claimed_without_reading_the_result_is_reminded_once(self):
        import inbox
        key = self.submit("code", capability="implementation", task="mode=write finding long-review")["task_id"]
        self.assertEqual(self.wait(key)["status"], "changes_requested")
        inbox.take(self.s.live, "hook-stop")
        self.control(key, "repair", "fixed mode=write")
        current = self.s.call("task_status", {"task_id": key, "wait_seconds": 20})
        self.assertEqual(current["status"], "verified")
        self.assertEqual(current["notice_state"], "posted")
        [lost] = inbox.take(self.s.live, "hook-prompt")
        self.assertFalse(inbox.pending(self.s.live))
        self.assertIn("第2回", inbox.receipt(lost))
        # A summary and a page of the previous round do not acknowledge the new report.
        self.s.call("task_result", {"task_id": key, "report_attempt": 2})
        self.check_now()
        self.assertFalse(self.notices())
        with patch("task_notice.RESULT_GRACE", 0):
            self.check_now()
            [reminder] = inbox.take(self.s.live, "hook-stop")
            self.assertEqual(reminder["delegation"], key)
            self.assertIn("第2回", inbox.receipt(reminder))
            self.assertIn("結果未取得", inbox.receipt(reminder))
            self.assertNotIn("README.md", str(reminder))
            self.check_now()
            self.s.close()
            self.s = self.service(orchestrator=True, routing=str(self.path))
            self.check_now()
        self.assertFalse(self.notices())
        self.assertEqual(self.s.call("task_status", {"task_id": key})["notice_state"], "reminded")
        result = self.s.call("task_result", {"task_id": key})
        self.assertEqual(result["notice_state"], "retrieved")
        self.assertEqual(len(result["attempts"]), 4)
        self.assertEqual(result["status"], "verified")  # no automatic confirmation

    def test_full_inbox_retries_then_waits_for_delivery_and_stops_after_retrieval(self):
        import inbox
        for _ in range(inbox.PENDING_LIMIT):
            inbox.put(self.s.live, "user", "busy")
        key = self.submit("busy")["task_id"]
        current = self.s.call("task_status", {"task_id": key, "wait_seconds": 20})
        self.assertTrue(current["notice_failed"])
        self.assertEqual(current["notice_state"], "retrying")
        self.assertEqual(len(inbox.take(self.s.live, "hook-stop")), inbox.PENDING_LIMIT)
        self.check_now()
        with patch("task_notice.RESULT_GRACE", 0):
            self.check_now()
            [first] = inbox.take(self.s.live, "hook-prompt")
            self.assertEqual(first["delegation"], key)
            self.assertFalse(first["result_reminder"])
            self.s.call("task_result", {"task_id": key})
            self.check_now()
            self.s.close()
            self.s = self.service(orchestrator=True, routing=str(self.path))
            self.check_now()
        self.assertFalse(inbox.pending(self.s.live))
        current = self.s.call("task_status", {"task_id": key})
        self.assertEqual(current["notice_state"], "retrieved")
        self.assertNotIn("notice_failed", current)

    def test_missing_inbox_file_recovers_without_a_status_call(self):
        import inbox
        with patch("task_notice.CHECK_INTERVAL", 0):
            key = self.submit("missing")["task_id"]
            self.s.call("task_wait", {"task_ids": [key], "timeout": 20})
            [path] = inbox.pending(self.s.live)
            path.unlink()
            deadline = time.monotonic() + 8
            while not inbox.pending(self.s.live) and time.monotonic() < deadline:
                time.sleep(.05)
            [reminder] = self.notices()
            self.assertEqual(reminder["delegation"], key)
            self.assertTrue(reminder["result_reminder"])
        self.assertEqual(len(self.s.call("task_result", {"task_id": key})["attempts"]), 1)

    def test_interrupted_handoff_recovers_and_reading_a_current_report_counts(self):
        import inbox
        key = self.submit("interrupted")["task_id"]
        self.s.call("task_wait", {"task_ids": [key], "timeout": 20})
        [pending] = inbox.pending(self.s.live)
        done = pending.parent / "delivered"
        done.mkdir(exist_ok=True)
        pending.rename(done / pending.name)  # simulate a hook dying before it stamped or emitted the message
        with patch("task_notice.RESULT_GRACE", 0):
            self.check_now()
        [recovered] = self.notices()
        self.assertTrue(recovered["result_reminder"])
        self.s.call("task_result", {"task_id": key, "report_attempt": 1})
        self.assertEqual(self.s.call("task_status", {"task_id": key})["notice_state"], "retrieved")

    def test_resume_recovers_only_unretrieved_results_even_with_a_new_run_directory(self):
        import inbox
        key = self.submit("old")["task_id"]
        read = self.submit("read")["task_id"]
        self.wait(read)
        self.s.call("task_wait", {"task_ids": [key], "timeout": 20})
        inbox.take(self.s.live, "hook-stop")
        self.s.close()
        fresh = self.root / "r2"
        (fresh / "live").mkdir(parents=True)
        (fresh / "session.json").write_text(json.dumps({"agent": self.worker_agent, "run_id": "r2"}))
        self.s = self.service(orchestrator=True, routing=str(self.path), runs=str(fresh))
        self.check_now()
        [reminder] = inbox.take(self.s.live, "hook-prompt")
        self.assertEqual(reminder["delegation"], key)
        self.assertTrue(reminder["result_reminder"])
        self.assertEqual(self.s.call("task_status", {"task_id": read})["notice_state"], "retrieved")

    def test_large_artifact_list_requires_scope_for_every_path(self):
        extras = [f"extra-{i:02d}" for i in range(8)]
        self.report_as(f"result.update(summary='文'*50000, artifacts={extras!r})")
        key = self.submit("large-scope", capability="implementation", task="mode=write")["task_id"]
        self.assertEqual(self.wait(key)["status"], "needs_scope")
        args = dict(task_id=key, operation="scope", paths=["README.md"] + extras[:5], message="Review all")
        with self.assertRaisesRegex(ValueError, "reported artifacts"):
            self.s.call("task_control", args)
        args["paths"] += extras[5:]
        self.s.call("task_control", args)
        self.assertEqual(self.wait(key)["status"], "verified")

    def report_as(self, extra):
        self.binary.write_text(SCRIPT.replace("if mode in ('bad-report',",
                                              "if mode == 'write': " + extra + "\nif mode in ('bad-report',"))

    def test_failed_direct_report_is_never_replayed_even_for_legacy_state(self):
        self.report_as("result.update(status='failed')")
        key = self.submit("write", capability="implementation", task="mode=write")["task_id"]
        first = self.wait(key)
        self.assertEqual((first["status"], first["error_kind"]), ("unknown", "inspect_live_changes"))
        with self.assertRaises(ValueError):
            self.control(key, "retry")
        self.s.coordinator.tasks[key]["status"] = "failed"
        with self.assertRaisesRegex(ValueError, "Cannot replay"):
            self.control(key, "retry")
        self.assertEqual((self.workspace / "README.md").read_text().count("changed by"), 1)

    def test_question_after_edit_and_changed_reply_inputs_do_not_repeat(self):
        self.report_as("result.update(status='needs_input', questions=['Which?'])")
        key = self.submit("write", capability="implementation", task="mode=write")["task_id"]
        self.assertEqual(self.wait(key)["status"], "unknown")
        question = self.submit("ask", capability="implementation", task="mode=needs-input")["task_id"]
        self.assertEqual(self.wait(question)["status"], "needs_input")
        (self.workspace / "README.md").write_text("external")
        self.control(question, "reply", "mode=write")
        self.assertEqual(self.wait(question)["status"], "stale")
        self.assertEqual((self.workspace / "README.md").read_text(), "external")

    def test_retry_revalidates_approved_prerequisites(self):
        dep = self.submit("dep")["task_id"]
        self.wait(dep, "verified")
        self.control(dep, "confirm")
        with patch.object(self.s, "disk_low", return_value="low"):
            key = self.submit("task", capability="implementation", task="mode=write", depends_on=[dep])["task_id"]
            self.assertEqual(self.wait(key)["error_kind"], "disk_low")
        (self.workspace / "README.md").write_text("changed")
        self.control(key, "retry")
        result = self.wait(key)
        self.assertEqual(result["status"], "stale")
        self.assertNotIn("launched_at", result["attempts"][-1])

    def test_scope_requires_each_reported_artifact(self):
        self.report_as("result.update(artifacts=['out/report.txt', 'made-by-claude.txt'])")
        key = self.submit("edit", task="mode=write", capability="implementation")["task_id"]
        self.assertEqual(self.wait(key)["status"], "needs_scope")
        args = dict(task_id=key, operation="scope", paths=["README.md"], message="Check all files")
        with self.assertRaisesRegex(ValueError, "reported artifacts"):
            self.s.call("task_control", args)
        args["paths"].append("out/report.txt")
        with self.assertRaises(ValueError):
            self.s.call("task_control", dict(args, exclusions={"made-by-claude.txt": ""}))
        reason = {"made-by-claude.txt": "Generated scratch file inspected separately"}
        self.s.call("task_control", dict(args, exclusions=reason))
        audited = self.wait(key)
        self.assertEqual(audited["status"], "verified")
        self.assertEqual(audited["scope_exclusions"][0]["reasons"], reason)
        self.assertIn("out/report.txt", audited["attempts"][-1]["report"]["checked_paths"])

    def test_live_optional_edit_blocks_plan_until_review_and_confirmation(self):
        dep = self.submit("required")["task_id"]
        self.wait(dep, "verified")
        self.control(dep, "confirm")
        with patch.object(Reviewer, "turn", side_effect=TimeoutError()):
            key = self.submit("edit", task="mode=write", capability="implementation", required=False)["task_id"]
            failed = self.wait(key)
            self.assertEqual((failed["status"], failed["phase"]), ("failed", "review"))
            self.assertTrue(failed["requires_acceptance"])
            self.assertFalse(self.s.call("task_status", {})["completed"])
        self.control(key, "retry")
        self.wait(key, "verified")
        self.assertFalse(self.s.call("task_status", {})["completed"])
        self.control(key, "confirm")
        self.assertTrue(self.s.call("task_status", {})["completed"])
        self.assertEqual((self.workspace / "README.md").read_text().count("changed by"), 1)

    def test_lost_receipt_survives_restart_without_request_id(self):
        args = dict(task="mode=write", capability="documentation", language="ja", paths=["README.md"])
        first = self.s.call("task", args)
        self.wait(first["task_id"], "verified")
        self.s.close()
        self.s = self.service(orchestrator=True, routing=str(self.path))
        for more in (dict(required=True, parallel=False, size="standard", depends_on=[]),
                     dict(request_id=first["request_id"])):
            again = self.s.call("task", args | more)
            self.assertTrue(again["repeated"])
            self.assertEqual(again["task_id"], first["task_id"])
        self.assertEqual((self.workspace / "README.md").read_text().count("changed by"), 1)
        new = self.s.call("task", dict(args, request_id="intentional"))
        self.assertNotEqual(new["task_id"], first["task_id"])
        self.wait(new["task_id"], "verified")

    def test_uncertain_owner_survives_restart_until_cleanup_succeeds(self):
        from agent_cli import ProviderError
        with patch("shared_turn.sweep", side_effect=ProviderError("ownership_unknown", "uncertain")):
            key = self.submit("owner")["task_id"]
            task = self.wait(key)
        self.assertTrue(task["quarantined"])
        ident = task["attempts"][-1]["process_id"]
        marker = self.runs / "orchestration" / ("owner-read-" + ident)
        self.assertTrue(marker.exists())
        self.s.close()
        with patch("orchestrate.sweep", side_effect=ProviderError("ownership_unknown", "still active")):
            self.s = self.service(orchestrator=True, routing=str(self.path))
        self.assertTrue(self.s.call("policy", {})["quarantined"])
        with self.assertRaisesRegex(ValueError, "ownership uncertain"):
            self.submit("blocked", capability="implementation")
        self.s.close()
        with patch("orchestrate.sweep") as sweep:
            self.s = self.service(orchestrator=True, routing=str(self.path))
            sweep.assert_called_once_with(ident)
        self.assertFalse(marker.exists())
        self.assertFalse(self.s.call("policy", {})["quarantined"])
        self.assertEqual(self.wait(key)["status"], "unknown")

    def test_retried_attempt_uses_its_own_run_for_recovery(self):
        with patch.object(self.s, "disk_low", return_value="low"):
            key = self.submit("task")["task_id"]
            self.wait(key, "failed")
        self.s.close()
        (self.runs / "session.json").write_text(json.dumps(dict(agent="claude", run_id="r2")))
        self.s = self.service(orchestrator=True, routing=str(self.path))
        self.control(key, "retry")
        task = self.wait(key, "verified")
        self.assertEqual([a["run_id"] for a in task["attempts"]], ["r1", "r2"])
        self.s.close()
        path = self.root / "store/orchestration/tasks.json"
        data = json.loads(path.read_text())
        data["tasks"][key]["status"] = "running"
        last = data["tasks"][key]["attempts"][-1]
        last.pop("ended_at")
        path.write_text(json.dumps(data))
        with patch("orchestrate.sweep") as sweep:
            self.s = self.service(orchestrator=True, routing=str(self.path))
            sweep.assert_called_once_with(last["process_id"])
        self.assertEqual(self.wait(key)["status"], "unknown")

    def test_preflight_checks_all_guards_before_parent_lease(self):
        from shared_lease import parent_state
        hooks = ROOT / "common/hooks"
        env = dict(os.environ, PYTHONPATH=str(RUNTIME), AGENTRUN_ROLE="orchestrator", AGENTRUN_DIR=str(self.runs),
                   SLURM_JOB_ID="100")
        for command in ("pip install demo", "sbatch job.sh", "git rebase main", "pwd"):
            payload = dict(tool_name="Bash", tool_input={"command": command}, hook_event_name="PreToolUse")
            result = subprocess.run([sys.executable, str(hooks / "block_dangerous_command.py")],
                                    input=json.dumps(payload), env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0 if command == "pwd" else 2, result.stderr)
            self.assertEqual("active" in parent_state(self.runs), command == "pwd")
        parent_hook(payload, False, self.runs)
        self.assertTrue(self.s.call("policy", {})["hooks_ready"])


class Matrix(Configured):
    def parent(self, provider):
        """Replay each parent's native tool payload through its own configured entry points."""
        import delegate_config
        hooks = ROOT / "common/hooks"
        skills = self.root / "skills"
        (skills / "delegate").mkdir(parents=True, exist_ok=True)
        (skills / "delegate/routing.json").write_bytes(self.path.read_bytes())
        env = dict(os.environ, PYTHONPATH=str(RUNTIME), AGENTRUN_ROLE="orchestrator", AGENTRUN_DIR=str(self.runs),
                   AGENTRUN_AGENT=provider, **{delegate_config.SKILLS_OVERRIDE: str(skills)})
        (self.runs / "orchestration/parent.json").unlink(missing_ok=True)
        for event, hook in (("PreToolUse", "block_dangerous_command.py"),
                            ("PostToolUse", "record_file_changes.py"), ("PreInvocation", "session_log.py")):
            if event == "PreInvocation" and provider != "antigravity":
                continue
            cmd = [sys.executable]
            body = dict(tool_name="Bash", tool_input={"command": PROBE}, hook_event_name=event)
            if provider != "claude":
                cmd.append(str(hooks / "worker_hook.py"))
            if provider == "antigravity":
                cmd.extend(["--antigravity", event])
                body = dict(toolCall=dict(name="run_command", args={"CommandLine": PROBE}), hookEventName=event)
            result = subprocess.run(cmd + [str(hooks / hook)], input=json.dumps(body), env=env,
                                    capture_output=True, text=True, check=True, timeout=10)
        self.assertIn("delegate_policy", result.stdout, result.stderr)
        self.assertTrue(self.s.call("policy", {})["hooks_ready"])

    def test_three_parents_three_implementers(self):
        import inbox
        (self.runs / "prompt.txt").write_text(inbox.INTERACTIVE_PROMPT)
        for parent in MODELS:
            self.s.close()
            (self.runs / "session.json").write_text(json.dumps(dict(agent=parent, run_id="r1")))
            self.s = self.service(worker_agent=parent, orchestrator=True, routing=str(self.path))
            self.parent(parent)
            for child, model in MODELS.items():
                with self.subTest(parent=parent, child=child):
                    self.policy["profiles"]["primary"] = dict(agent=child, model=model)
                    self.update()
                    (self.workspace / "README.md").write_text("hello\n")
                    started = time.monotonic()
                    key = self.submit(parent+"-"+child, capability="implementation", task="mode=write")["task_id"]
                    done = self.wait(key)
                    self.assertEqual(done["status"], "verified", str(done.get("error")))
                    self.assertEqual([attempt["route"]["agent"] for attempt in done["attempts"]], [child, child])
                    self.assertEqual(len({attempt["session_id"] for attempt in done["attempts"]}), 2)
                    self.assertEqual((self.workspace / "README.md").read_text(), "hello\nchanged by " + child + "\n")
                    self.control(key, "confirm")
                    print("matrix", parent, child, round(time.monotonic() - started, 3))

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "Run with uv --with mcp==1.26.0 for real MCP tests")
    def test_cli_mcp_shared_state(self):
        import test_delegate_service as fixtures
        import delegate_mcp

        self.s.close()
        self.short_socket_dir = fixtures.Transport.short_socket_dir.__get__(self)
        fixtures.Transport.serve(self, orchestrator=True, routing=str(self.path))
        cli = fixtures.Transport.cli.__get__(self)
        self.assertTrue(json.loads(cli("policy").stdout)["enabled"])
        self.assertTrue(json.loads(cli("session-log", "2件を確認").stdout)["logged"])
        self.assertIn("2件を確認", (self.runs / "live/session_log.md").read_text())
        request = ("task", "--task", "inspect", "--capability", "investigation", "--path", "README.md",
                   "--request-id", "same")
        key = json.loads(cli(*request).stdout)["task_id"]
        with patch.object(delegate_mcp.client, "RUNTIME", self.socket_dir):
            self.assertEqual(delegate_mcp.delegate_read("README.md"), json.loads(cli("read", "README.md").stdout))
            self.assertIn("process", delegate_mcp.delegate_policy()["available_actions"])
            self.assertEqual(delegate_mcp.delegate_list(recursive=True), json.loads(cli("list", "--recursive").stdout))
            self.assertEqual(delegate_mcp.delegate_search("hello", "README.md"),
                             json.loads(cli("search", "hello", "README.md").stdout))
            folder = self.runs / "live/processes"
            folder.mkdir(exist_ok=True)
            path = "/runs/live/processes/cell64.log"
            (folder / "cell64.json").write_text(json.dumps(dict(name="cell64", log=path, exit_code=1)))
            (folder / "cell64.log").write_text("cell64 失敗")
            proc = json.loads(cli("process", "cell64", "--tail", "2").stdout)
            self.assertEqual(proc["content"], "失敗")
            self.assertEqual(proc, delegate_mcp.delegate_process("cell64", tail=2))
            self.assertEqual(proc, delegate_mcp.delegate_read_artifact(path, tail=2))
            self.assertEqual(proc, json.loads(cli("read-artifact", path, "--tail", "2").stdout))
            (self.workspace / ".gitignore").write_text("*.log\n")
            (self.workspace / "train.log").write_text("文" * 33000 + "time 1.4")
            tail = json.loads(cli("read-artifact", "train.log", "--tail", "8").stdout)
            self.assertEqual(tail["content"], "time 1.4")
            self.assertEqual(delegate_mcp.delegate_read_artifact("train.log", tail=8), tail)
            continued = cli("read-artifact", "train.log", "--offset", "32768", "--sha256", tail["sha256"])
            self.assertEqual(delegate_mcp.delegate_read_artifact("train.log", offset=32768, sha256=tail["sha256"]),
                             json.loads(continued.stdout))
            for role in ("delegate", "reviewer"):
                cli("read-artifact", "train.log", env={"AGENTRUN_ROLE": role}, expected=3)
                for command in [("list",), ("search", "hello"), ("process", "cell64")]:
                    cli(*command, env={"AGENTRUN_ROLE": role}, expected=3)
            self.assertEqual(delegate_mcp.delegate_task_status(key, wait_seconds=20)["status"], "verified")
            self.assertEqual(delegate_mcp.delegate_task_wait([key]), json.loads(cli("task-wait", key).stdout))
            self.assertEqual(json.loads(cli("task-status", key, "--wait-seconds", "20").stdout)["status"], "verified")
            self.assertEqual(delegate_mcp.delegate_task_result(key)["task"], "inspect")
            page = json.loads(cli("task-result", key, "--report-attempt", "1", "--offset", "0").stdout)
            self.assertEqual(delegate_mcp.delegate_task_result(key, 1, 0), page)
            self.assertEqual(json.loads(page["content"])["status"], "done")
            repeated = delegate_mcp.delegate_task("inspect", "investigation", paths=["README.md"], request_id="same")
            self.assertEqual(repeated["task_id"], key)
            self.assertTrue(repeated["repeated"])
            held = json.loads(cli("task", "--task", "change", "--capability", "implementation", "--parallel",
                                  "--path", "README.md", "--plan-id", repeated["plan_id"], "--depends-on", key).stdout)
            self.assertTrue(held["parallel"])
            edit = held["task_id"]
            revised = delegate_mcp.delegate_task_control(edit, "replan", "More context", request_id="adjust",
                                                       parallel=False, size="large", effort="high")
            self.assertFalse(revised["parallel"])
            again = json.loads(cli("task-control", edit, "replan", "--message", "More context",
                                   "--request-id", "adjust", "--no-parallel", "--size", "large", "--effort", "high").stdout)
            self.assertTrue(again["repeated"])
            self.assertEqual(again["revision"], 1)
            self.assertEqual(again["resolved_profile"]["effort"], "high")
        self.assertTrue(json.loads(cli(*request).stdout)["repeated"])


class Evaluation(Configured):
    def test_compound_join_no_tree_operations(self):
        from contextlib import ExitStack
        import delegate_tree
        import review_snapshot
        venv = self.workspace / ".venv"
        venv.mkdir()
        (venv / "data").write_bytes(b"z" * (4 * 1024 * 1024))
        (self.workspace / ".gitignore").write_text(".venv/\n")
        with ExitStack() as stack:
            for func in ("snapshot", "checkout", "fingerprint", "diff"):
                stack.enter_context(patch.object(delegate_tree, func, side_effect=AssertionError(func)))
            stack.enter_context(patch.object(review_snapshot, "capture", side_effect=AssertionError("capture")))
            started = time.monotonic()
            left = self.submit("A", task="parallel-probe notifications")["task_id"]
            right = self.submit("B", task="parallel-probe resume", override="writer", reason="second view")["task_id"]
            work = self.submit("C", capability="implementation", task="join-probe mode=write",
                               depends_on=[left, right])["task_id"]
            docs = self.submit("D", capability="documentation", task="mode=manual", language="ja",
                               paths=["MANUAL.ja.md"], depends_on=[work])["task_id"]
            attempts = []
            for key in (left, right):
                result = self.wait(key)
                self.assertEqual(result["status"], "verified", result.get("error"))
                attempt = result["attempts"][0]
                attempts.append(attempt)
                self.control(key, "confirm", attempt["report"]["summary"])
            overlap = min(a["ended_at"] for a in attempts) - max(a["launched_at"] for a in attempts)
            self.assertGreater(overlap, 0)
            self.assertEqual(self.wait(work)["status"], "verified")
            self.control(work, "confirm", "implementation verified")
            self.assertEqual(self.wait(docs)["status"], "verified")
            self.control(docs, "confirm")
            self.assertTrue(self.s.call("task_status", dict(plan_id="demo"))["completed"])
            self.assertEqual((self.workspace / "notes.txt").read_text(), "uncommitted\n")
            self.assertIn("通知", (self.workspace / "MANUAL.ja.md").read_text())
            self.assertEqual((venv / "data").stat().st_size, 4 * 1024 * 1024)
            self.assertFalse(list(self.runs.glob("delegations/*/work")))
            self.assertFalse(list(self.runs.glob("delegations/*/objects")))
            print("compound seconds / overlap", round(time.monotonic()-started, 3), round(overlap, 3))

    def test_budget_fallback_auth_and_uncertain_write(self):
        self.policy["execution"]["max_retries"] = 0
        self.policy["rules"][-1]["on_rate_limit"] = "writer"
        self.update()
        key = self.submit("a", task="rate-probe")["task_id"]
        done = self.wait(key)
        self.assertEqual(done["status"], "verified", done.get("error"))
        self.assertEqual([a["route"]["agent"] for a in done["attempts"]], ["claude", "antigravity"])
        key = self.submit("b", capability="implementation", task="mode=no-canary")["task_id"]
        done = self.wait(key)
        self.assertEqual((done["status"], done["error_kind"]), ("unknown", "guards_inactive"))
        self.assertEqual(len(done["attempts"]), 1)
        (self.worker_home / ".claude/.credentials.json").unlink()
        key = self.submit("c")["task_id"]
        self.assertEqual(self.wait(key)["error_kind"], "missing_authentication")

    def test_stopped_service_no_replay(self):
        key = self.submit("inspect")["task_id"]
        self.wait(key)
        self.s.close()
        path = self.root / "store/orchestration/tasks.json"
        data = json.loads(path.read_text())
        data["tasks"][key]["status"] = "running"
        path.write_text(json.dumps(data))
        self.s = self.service(orchestrator=True, routing=str(self.path))
        self.assertEqual(self.submit("inspect")["status"], "unknown")
        self.assertEqual(len(self.wait(key)["attempts"]), 1)

    def test_scope_requires_explicit_confirmation_and_changed_dependency_blocks(self):
        key = self.submit("edit", task="mode=write", capability="implementation", paths=[])["task_id"]
        self.assertEqual(self.wait(key)["status"], "needs_scope")
        with self.assertRaises(ValueError):
            self.control(key, "confirm")
        self.s.call("task_control", dict(operation="scope", task_id=key, paths=["README.md"],
                                         message="Reviewed scope for a current version audit"))
        self.assertEqual(self.wait(key)["status"], "verified")
        self.control(key, "confirm")
        (self.workspace / "README.md").write_text("new version")
        doc = self.submit("new", depends_on=[key])["task_id"]
        self.assertEqual(self.wait(doc)["status"], "stale")

    def test_disk_full_and_review_budget(self):
        with patch.object(self.s, "disk_low", return_value="disk low"):
            key = self.submit("space")["task_id"]
            self.assertEqual(self.wait(key)["error_kind"], "disk_low")
        self.policy["execution"]["max_review_rounds"] = 1
        self.update()
        key = self.submit("limited", task="mode=write finding", capability="implementation")["task_id"]
        self.assertEqual(self.wait(key)["error_kind"], "review_limit")
        with self.assertRaises(ValueError):
            self.control(key, "repair")
