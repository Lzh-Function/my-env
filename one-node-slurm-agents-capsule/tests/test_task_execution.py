"""Offline CLI exercises of long-run handoff, timeout control and idle delivery."""
import importlib.util
import json
import os
import tempfile
import threading
import time
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import patch

from test_orchestrate import Configured, MODELS, READER_SCRIPT, SCRIPT

import inbox
import task_gpu
import task_report
from shared_lease import parent_hook
from task_execution import AttemptClock


PROPOSAL = dict(command="touch not-automatically-authorized", reason="Full sweep",
                expected_outputs=["results.csv"], resources="1 GPU, 4 hours")


class ClockTests(TestCase):
    def setUp(self):
        self.live = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.timer = self.enterContext(patch("task_execution.time")).monotonic
        self.timer.return_value = 0
        self.task = dict(task_id="t-" + "a" * 20, attempts=[{}], plan_id="demo", phase="review",
                         status="reviewing", current=dict(capability="code_review"), limits=dict(timeout_seconds=0))
        self.clock = AttemptClock(self.task, threading.Condition(), self.live)

    def tick(self, seconds, size):
        self.timer.return_value = seconds
        self.clock.tick(size, size)

    def test_continuous_progress_stays_silent_and_each_new_stall_notifies_once(self):
        with self.clock:
            for index in range(30):
                self.tick(index * 1000, index)
            self.assertFalse(inbox.pending(self.live))
            self.tick(30800, 29)
            self.tick(36000, 29)
            [notice] = inbox.take(self.live, "hook-stop")
            self.assertIn(inbox.IDLE_HEADING, inbox.render([notice]))
            self.assertEqual(notice["idle_seconds"], 1800)
            self.tick(36001, 30)
            self.assertFalse(self.clock.pending)
            self.assertFalse(self.clock.snapshot()["idle_notice"])
            self.tick(37802, 30)
            ident = self.clock.alert
            self.assertTrue(ident)
            self.tick(37803, 31)
            self.assertFalse(inbox.pending(self.live))
            self.assertIn("retired", inbox.notification_progress(self.live)[ident])
            self.assertNotIn("delivered_at", inbox.state(self.live, ident))
            self.tick(40000, 31)
            self.assertEqual(self.clock.attempt["idle_notices"], 3)
        self.assertFalse(inbox.pending(self.live))
        self.assertFalse(inbox.take(self.live, "terminal"))

    def test_full_inbox_retries_without_failing_or_repeating_work(self):
        with self.clock:
            self.tick(0, 0)
            with patch.object(inbox, "put", side_effect=inbox.InboxError) as send:
                self.tick(1800, 0)
                self.tick(1801, 0)
                send.assert_called_once()
                self.assertIsNone(self.clock.alert)
            self.tick(1810, 0)
            self.assertTrue(self.clock.pending)
            self.assertEqual(len(inbox.pending(self.live)), 1)
        self.assertFalse(inbox.pending(self.live))

    def test_failed_extension_is_atomic_and_cannot_extend_expired_work(self):
        self.clock.limit = 30

        def fail():
            raise OSError("full")

        with self.clock, self.clock.changed:
            with self.assertRaises(OSError):
                self.clock.extend(1, 10, fail)
            self.assertNotIn("extended_seconds", self.clock.attempt)
            self.clock.extend(1, 10, lambda: None)
            with self.assertRaises(OSError):
                self.clock.extend(1, 10, fail)
            self.assertEqual(self.clock.limit, 40)
            self.assertEqual(self.clock.attempt["extended_seconds"], 10)
            self.timer.return_value = 40
            with self.assertRaisesRegex(ValueError, "ended"):
                self.clock.extend(1, 10, lambda: None)
            with self.assertRaises(TimeoutError):
                self.clock.tick(0, 0)


class Execution(Configured):
    def task_control(self, key, **args):
        return self.s.call("task_control", dict(task_id=key, operation="extend", **args))

    def live(self, key, attempt=1):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            result = self.s.call("task_status", {"task_id": key})
            if result.get("execution", {}).get("attempt") == attempt:
                return result
            time.sleep(.02)
        self.fail(str(result))

    def test_time_extension_does_not_replay_work_or_extend_automatic_review(self):
        self.policy["execution"].update(timeout_seconds=2, idle_notice_seconds=1)
        self.update()
        self.binary.write_text(SCRIPT.replace("if mode == 'gate':", "if mode == 'write': time.sleep(2.7)\n"
                                              "if mode == 'gate':"))
        key = self.submit("test", capability="implementation", task="mode=write")["task_id"]
        state = self.live(key)
        self.assertEqual(state["execution"]["timeout_seconds"], 2)
        for seconds, attempt in ((0, 1), (90000, 1), (3, 2), (True, 1), (10, True), (-30, 1)):
            with self.assertRaises(ValueError):
                self.task_control(key, seconds=seconds, attempt=attempt)
        command = dict(seconds=12, attempt=1, request_id="extension")
        answer = self.task_control(key, **command)
        self.assertEqual(answer["execution"]["timeout_seconds"], 14)
        self.assertTrue(self.task_control(key, **command)["repeated"])
        with self.assertRaisesRegex(ValueError, "reused"):
            self.task_control(key, **dict(command, seconds=1))
        response = self.s.call("task_wait", {"task_ids": [key], "timeout": 10})
        self.assertIn(key, response["attention_ids"])
        self.assertEqual(response["tasks"][0]["status"], "running")
        self.assertTrue(response["tasks"][0]["execution"]["idle_notice"])
        [notice] = inbox.take(self.s.live, "hook-stop")
        self.assertTrue(notice["informational"])
        self.assertIn("CLI 出力なし", inbox.receipt(notice))
        self.assertNotIn("notice_seq", self.s.coordinator.tasks[key])
        result = self.wait(key)
        self.assertEqual((result["status"], result["limits"]["timeout_seconds"]), ("verified", 2))
        work, audit = result["attempts"]
        self.assertEqual((work["extended_seconds"], work["idle_notices"]), (12, 1))
        self.assertNotIn("extended_seconds", audit)
        with self.assertRaisesRegex(ValueError, "No running"):
            self.task_control(key, seconds=1, attempt=1)
        self.assertEqual(self.control(key, "confirm")["status"], "completed")

    def test_unlimited_cli_keeps_slurm_deadline_and_cancel_and_lease_bounds(self):
        self.policy["execution"].update(timeout_seconds=0, lease_timeout_seconds=1)
        self.update()
        payload = dict(tool_name="Bash", tool_input={"command": "pwd"})
        parent_hook(payload, True, self.runs)
        try:
            first = self.wait(self.submit("occupied")["task_id"], timeout=8)
            self.assertEqual(first["error_kind"], "workspace_busy")
            self.assertNotIn("launched_at", first["attempts"][0])
        finally:
            parent_hook(payload, False, self.runs)
        key = self.submit("unlimited", task="mode=hang", capability="implementation")["task_id"]
        self.assertIsNone(self.live(key)["execution"]["remaining_seconds"])
        with self.assertRaisesRegex(ValueError, "no CLI time limit"):
            self.task_control(key, seconds=30, attempt=1)
        self.control(key, "cancel")
        self.assertEqual(self.wait(key)["status"], "cancelled")
        key = self.submit("slurm", task="mode=write-hang", capability="implementation")["task_id"]
        self.live(key)
        with patch.object(self.s, "job_deadline", return_value=time.time()):
            finished = self.wait(key)
        self.assertEqual((finished["status"], finished["error_kind"]), ("unknown", "job_ending"))
        self.assertNotIn("execution", finished)
        with self.assertRaises(ValueError):
            self.control(key, "retry")

    def test_extension_for_old_work_never_changes_the_running_audit(self):
        self.policy["execution"].update(timeout_seconds=20)
        self.update()
        ready = self.root / "release-review"
        reader = READER_SCRIPT.replace("elif 'target_id' in manifest:", "elif 'target_id' in manifest:\n"
            f"    import time\n    while not Path({str(ready)!r}).exists(): time.sleep(.05)")
        self.binary.write_text(SCRIPT.replace(repr(READER_SCRIPT), repr(reader)))
        key = self.submit("slow-review", capability="implementation", task="mode=write")["task_id"]
        try:
            state = self.live(key, attempt=2)
            self.assertEqual(state["status"], "reviewing")
            with self.assertRaisesRegex(ValueError, "current attempt"):
                self.task_control(key, seconds=30, attempt=1)
            changed = self.task_control(key, seconds=30, attempt=2)
            self.assertEqual(changed["execution"]["timeout_seconds"], 50)
        finally:
            ready.touch()
        result = self.wait(key)
        self.assertEqual(result["status"], "verified")
        self.assertNotIn("extended_seconds", result["attempts"][0])
        self.assertEqual(result["attempts"][1]["extended_seconds"], 30)

    def test_timed_out_writer_releases_gpu_and_lease_without_retrying_edits(self):
        self.policy["execution"].update(timeout_seconds=1)
        self.update()
        device = "GPU-12345678-aaaa-4444-bbbb-123456789abc"
        with patch.dict(os.environ, AGENTRUN_GPU_COUNT="1", CUDA_VISIBLE_DEVICES="0", NVIDIA_VISIBLE_DEVICES="all"), \
                patch.object(task_gpu, "candidates", return_value=[device]):
            key = self.submit("expire", task="mode=write-hang", capability="implementation")["task_id"]
            result = self.wait(key)
            self.assertEqual((result["status"], result["error_kind"]), ("unknown", "timeout"))
            self.assertEqual(result["gpu_status"], "available")
            with self.assertRaises(ValueError):
                self.control(key, "retry")
            self.assertIn("content", self.s.call("read", {"path": "README.md"}))
            with task_gpu.assign({}, True) as status:
                self.assertEqual(status, "available")

    def test_captured_reader_and_review_waits_have_the_same_clock(self):
        self.policy["execution"].update(timeout_seconds=1)
        self.update()
        # Use a real reader process. It waits without output until released or killed.
        self.binary.write_text(SCRIPT.replace("ident=str(uuid.uuid4())",
                                              "import time; time.sleep(5); ident=str(uuid.uuid4())"))
        key = self.submit("timeout")["task_id"]
        result = self.wait(key)
        self.assertEqual((result["status"], result["error_kind"]), ("failed", "timeout"))
        self.assertTrue(result["retryable_now"])
        self.assertNotIn("execution", result)
        self.binary.write_text(SCRIPT)
        self.control(key, "retry")
        self.assertEqual(self.wait(key)["status"], "verified")

    def test_no_proposal_executes_or_leaks_to_inbox_and_it_survives_review_and_restart(self):
        self.assertEqual(self.submit("parent", capability="long_running")["executor"], "parent")
        self.assertEqual(len(self.s.coordinator.tasks), 0)
        self.binary.write_text(SCRIPT.replace("if mode in ('bad-report',",
            "assert 'parent_runs' in prompt and 'small foreground checks' in prompt\n"
            f"result.update(summary='large'*10000, parent_runs=[{PROPOSAL!r}])\nif mode in ('bad-report',"))
        key = self.submit("training", task="mode=write", capability="implementation")["task_id"]
        self.s.call("task_wait", {"task_ids": [key], "timeout": 20})
        status = self.s.call("task_status", {"task_id": key})
        self.assertEqual(status["next_action"], "inspect_parent_runs", status)
        self.assertEqual(status["parent_runs"], {"count": 1, "attempt": 1})
        [notice] = inbox.take(self.s.live, "hook-stop")
        self.assertNotIn(PROPOSAL["command"], json.dumps([status, notice]))
        self.assertIn("親への実行提案", inbox.receipt(notice))
        self.s.close()
        self.s = self.service(orchestrator=True, routing=str(self.path))
        with self.assertRaisesRegex(ValueError, "Inspect.*parent_runs"):
            self.control(key, "confirm")
        result = self.wait(key)
        self.assertEqual(result["attempts"][-1]["phase"], "review")
        number = result["parent_runs"]["attempt"]
        work = result["attempts"][number - 1]
        self.assertEqual(work["report_ref"]["report_attempt"], number)
        self.assertTrue(work["report"]["truncated"])
        self.assertEqual(work["report"]["parent_runs"], [PROPOSAL])
        large = dict(PROPOSAL, command="echo " + "あ" * task_report.PAGE)
        self.assertNotIn("parent_runs", task_report.preview(dict(work["report"], parent_runs=[large])))
        raw, offset = "", 0
        while offset is not None:
            page = self.s.call("task_result", dict(task_id=key, report_attempt=number, offset=offset))
            raw += page["content"]
            offset = page["next_offset"]
        self.assertEqual(json.loads(raw)["parent_runs"], [PROPOSAL])
        self.assertEqual(self.control(key, "confirm", "Code tested. Sweep deferred.")["status"], "completed")
        self.assertFalse((self.workspace / "not-automatically-authorized").exists())

    def test_old_services_reject_new_controls_without_falling_back_or_submitting_twice(self):
        from test_delegate_service import CLI
        loader = SourceFileLoader("test_execution_client", str(CLI))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        client = importlib.util.module_from_spec(spec)
        loader.exec_module(client)
        for action, params, field in (("task", dict(gpu=False), "task"),
                                      ("task_control", dict(operation="extend", attempt=2, seconds=10), "control")):
            with patch.object(client, "ensure_service"), patch.object(
                client, "exchange", return_value={"error": "Invalid field in " + field}
            ) as request, self.assertRaisesRegex(ValueError, "execution_guidance"):
                client.call(action, params)
            request.assert_called_once()

    def test_claude_signals_progress_during_orchestrator_read_and_review(self):
        reader = READER_SCRIPT.replace("ident=str(uuid.uuid4())",
            "assert args[args.index('--output-format')+1]=='stream-json' and '--verbose' in args; "
            "print(json.dumps(dict(type='assistant',message='activity')),flush=True); ident=str(uuid.uuid4())")
        self.binary.write_text(SCRIPT.replace(repr(READER_SCRIPT), repr(reader)))
        result = self.wait(self.submit("stream")["task_id"])
        self.assertEqual(result["status"], "verified", result.get("error"))
        result = self.wait(self.submit("audit", capability="implementation", task="mode=write")["task_id"])
        self.assertEqual(result["status"], "verified", result.get("error"))

    def test_gpu_mask_applies_to_writer_only_for_all_three_providers(self):
        device = "GPU-12345678-aaaa-4444-aaaa-123456789abc"
        # Exercise the real prompt assembly in both the writer and automatic review.
        # A recent summary is useful even without a reachable reservation service.
        data = dict(version=1, job="9999999999", ticket="a" * 48, self="3", pressure="normal",
                    steps={"3": {"agent": "claude"}, "12": {"agent": "codex", "processes": 1,
                                                           "command": "secret-peer-command"}})
        check = "assert 'S12 codex' in prompt and '1 procwatch' in prompt and 'secret-peer-command' not in prompt\n"
        reader = READER_SCRIPT.replace("mode='read'", check + "mode='read'")
        script = SCRIPT.replace(repr(READER_SCRIPT), repr(reader))
        self.binary.write_text(script.replace("if os.environ['AGENTRUN_ROLE']=='reviewer':",
            "if os.environ['AGENTRUN_ROLE']=='reviewer':\n"
            "    assert os.environ.get('CUDA_VISIBLE_DEVICES') == ''\n"
            "    assert os.environ.get('NVIDIA_VISIBLE_DEVICES') == 'void'").replace(
                "if mode in ('bad-report',", check + f"assert os.environ['CUDA_VISIBLE_DEVICES'] == {device!r}\n"
                f"assert os.environ['NVIDIA_VISIBLE_DEVICES'] == {device!r}\n"
                "assert 'cuda:0' in prompt and 'PROCWATCH_DIR' not in os.environ\nif mode in ('bad-report',"))
        with patch.dict(os.environ, AGENTRUN_SHARED_JOB="1", SLURM_JOB_ID=data["job"], SLURM_STEP_ID=data["self"],
                        AGENTRUN_GPU_COUNT="2", CUDA_VISIBLE_DEVICES="1,0", NVIDIA_VISIBLE_DEVICES="all"), \
                patch.object(task_gpu, "candidates", return_value=[device]) as choose:
            for agent, model in MODELS.items():
                inbox.write_json(self.runs / "live/.agentrun-resources.json", dict(data, at=time.time()))
                self.policy["profiles"]["primary"] = dict(agent=agent, model=model)
                self.update()
                (self.workspace / "README.md").write_text("hello\n")
                result = self.wait(self.submit(agent, task="mode=write", capability="implementation")["task_id"])
                self.assertEqual(result["status"], "verified", result.get("error"))
                work, review = result["attempts"]
                self.assertEqual(work["gpu_status"], "available")
                self.assertNotIn("gpu_status", review)
                self.assertEqual(os.environ["CUDA_VISIBLE_DEVICES"], "1,0")
            self.assertEqual(choose.call_count, 3)

    def test_disable_gpu_per_task_and_policy_and_busy_fallback(self):
        self.binary.write_text(SCRIPT.replace("if mode in ('bad-report',",
            "assert os.environ['CUDA_VISIBLE_DEVICES'] == ''\n"
            "assert 'GPU unavailable' in prompt and 'parent_runs' in prompt\nif mode in ('bad-report',"))
        with patch.dict(os.environ, AGENTRUN_GPU_COUNT="1", CUDA_VISIBLE_DEVICES="0", NVIDIA_VISIBLE_DEVICES="all"), \
                patch.object(task_gpu, "candidates", return_value=[]) as choose:
            for name, args in (("busy", {}), ("disabled", {"gpu": False}), ("policy", {})):
                self.policy["execution"]["gpu"] = name != "policy"
                self.update()
                key = self.submit(name, capability="documentation", language="ja", task="mode=done", **args)["task_id"]
                result = self.wait(key)
                self.assertEqual(result["status"], "verified", result.get("error"))
                self.assertEqual(result["gpu_status"], "busy" if name == "busy" else "disabled")
            choose.assert_called_once_with(1)
            with self.assertRaisesRegex(ValueError, "disabled"):
                self.submit("override", capability="implementation", gpu=True)
            with self.assertRaisesRegex(ValueError, "boolean|true or false"):
                self.submit("invalid", capability="implementation", gpu=1)
            self.policy["execution"]["gpu"] = True
            self.update()
            with self.assertRaisesRegex(ValueError, "direct writer"):
                self.submit("reader", gpu=True)
            with self.assertRaisesRegex(ValueError, "direct writer"):
                self.submit("scoped", capability="implementation", parallel=True, gpu=True)

    @skipUnless(importlib.util.find_spec("mcp"), "Requires MCP")
    def test_cli_and_mcp_share_attempt_control_and_disabling_gpu(self):
        import delegate_mcp
        import test_delegate_service as fixtures
        self.s.close()
        self.short_socket_dir = fixtures.Transport.short_socket_dir.__get__(self)
        fixtures.Transport.serve(self, orchestrator=True, routing=str(self.path))
        cli = fixtures.Transport.cli.__get__(self)
        args = ("task", "--capability", "implementation", "--task", "mode=hang",
                "--path", "README.md", "--no-gpu", "--request-id", "test")
        with patch.object(delegate_mcp.client, "RUNTIME", self.socket_dir):
            task = delegate_mcp.delegate_task("mode=hang", "implementation", paths=["README.md"],
                                             gpu=False, request_id="test")
            key = task["task_id"]
            self.assertTrue(json.loads(cli(*args).stdout)["repeated"])
            deadline = time.monotonic() + 15
            while not (state := delegate_mcp.delegate_task_status(key)).get("execution"):
                self.assertLess(time.monotonic(), deadline, state)
                time.sleep(.05)
            self.assertEqual(state["gpu_status"], "disabled")
            value = json.loads(cli("task-control", key, "extend", "--attempt", "1",
                                   "--seconds", "60", "--request-id", "more").stdout)
            self.assertEqual(value["execution"]["timeout_seconds"], 21660)
            response = delegate_mcp.delegate_task_control(key, "extend", attempt=1, seconds=60, request_id="more")
            self.assertTrue(response["repeated"])
            self.assertEqual(response["execution"]["timeout_seconds"], 21660)
            delegate_mcp.delegate_task_control(key, "cancel")
            self.assertEqual(delegate_mcp.delegate_task_wait([key], timeout=10)["tasks"][0]["status"], "cancelled")
