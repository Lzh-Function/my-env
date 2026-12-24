"""A real hold socket shared between isolated runs, with deterministic resource counters."""
import contextlib
import importlib.util
import io
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

RUNTIME = Path(__file__).resolve().parents[1] / "runtime/agentrun"
sys.path.insert(0, str(RUNTIME))

import hold
import hold_entries
import resource_client as client
import resource_hub as hub
import resource_policy as policy
import task_gpu

GIB, MIB = policy.GIB, policy.MIB


class Fake:
    def __init__(self):
        self.available = 8 * GIB
        self.anon = {"1": 0, "2": 0}
        self.cards = ["GPU-" + str(uuid.uuid4()) for _ in range(2)]

    def memory(self, step_ids=()):
        data = dict(memory_total=10 * GIB, memory_available=self.available, memory_used=2 * GIB, memory_psi=0)
        if step_ids:
            data.update(anon_by_step={k: self.anon[k] for k in step_ids})
        return data

    def sample(self, step_ids):
        steps = {step: dict(cpu_cores=1.2, memory_used=GIB, memory_anon=self.anon[step]) for step in step_ids}
        cards = [dict(uuid=key, utilization=0, busy=False, memory_used=0, memory_total=8 * GIB, steps=[])
                 for key in self.cards]
        return dict(self.memory(), steps=steps, gpus=cards, cpu_total=10, cpu_cores=2.4)


class Budget(unittest.TestCase):
    def setUp(self):
        self.pool = hub.Allocation("321")
        self.counter = Fake()
        steps = {step: (Path(step), None) for step in self.counter.anon}
        self.pool.update(self.counter.sample(steps), time.time(), steps)

    def launch(self, name, amount, step="1", gpu=None):
        packet = dict(ticket=self.pool.tickets[step][1], op="process", ram=amount, gpu=gpu)
        return self.pool.request(name, packet, self.counter.memory(self.counter.anon))

    def summary(self):
        return self.pool.summary(self.counter.memory(self.counter.anon))

    def test_simultaneous_peaks_and_current_footprint_are_not_added_twice(self):
        self.assertTrue(self.launch("a", 4 * GIB)["ok"])
        self.assertEqual(self.launch("b", 4 * GIB, "2")["error"], "memory")
        self.counter.anon["1"] += 3 * GIB
        self.counter.available -= 3 * GIB
        self.pool.consumed("a", 3 * GIB)
        self.assertEqual(self.summary()["memory_reserved"], GIB)
        self.assertEqual(self.summary()["memory_headroom"], 3 * GIB)
        self.assertTrue(self.launch("b", 3 * GIB, "2")["ok"])
        self.assertEqual(self.launch("c", MIB)["error"], "memory")
        self.pool.release("a")
        self.assertEqual(self.summary()["memory_headroom"], GIB)

    def test_new_peak_never_borrows_old_growth_and_release_cannot_reuse_an_old_sample(self):
        self.assertTrue(self.launch("a", GIB)["ok"])
        self.counter.anon["1"] = 2 * GIB
        self.counter.available = 6 * GIB
        self.pool.consumed("a", GIB)
        self.assertTrue(self.launch("b", 4 * GIB)["ok"])
        self.assertEqual(self.summary()["memory_reserved"], 4 * GIB)
        self.pool.update(self.counter.sample(self.counter.anon), time.time(),
                         {step: (Path(step), None) for step in self.counter.anon})
        self.pool.release("a")
        self.counter.anon["1"] = GIB
        self.counter.available = 7 * GIB
        self.assertEqual(self.summary()["memory_reserved"], 4 * GIB)
        self.assertEqual(self.launch("c", 3 * GIB, "2")["error"], "memory")
        self.assertTrue(self.launch("d", 2 * GIB, "2")["ok"])

    def test_small_finishing_jobs_do_not_reset_the_entire_training_budget(self):
        self.launch("a", 5 * GIB)
        self.counter.anon["1"] = 4 * GIB
        self.counter.available = 4 * GIB
        self.pool.consumed("a", 4 * GIB)
        for size in (None, MIB, GIB, GIB, GIB):
            self.assertTrue(self.launch("short", size)["ok"])
            self.pool.release("short")
            self.assertEqual(self.summary()["memory_reserved"], GIB)
            self.assertEqual(self.summary()["memory_headroom"], 2 * GIB)

    def test_only_live_declared_groups_can_consume_their_own_budget(self):
        self.launch("a", 4 * GIB)
        self.launch("other", None)
        self.counter.anon["1"] = 3 * GIB
        self.counter.available = 5 * GIB
        self.pool.startup["other"] = 0
        self.pool.consumed("other", 3 * GIB)
        self.assertEqual(self.launch("other-step", 3 * GIB, "2")["error"], "memory")
        self.pool.consumed("a", 10 * GIB)
        self.assertEqual(self.summary()["memory_reserved"], GIB)  # bounded by step growth
        self.pool.usage["a"] = (time.monotonic() - 20, 3 * GIB)
        self.assertEqual(self.summary()["memory_reserved"], 4 * GIB)

    def test_preexisting_usage_never_counts_as_credit_after_one_job_finishes(self):
        self.counter.anon["1"] = 2 * GIB
        self.launch("a", 4 * GIB)
        self.counter.anon["1"] = 6 * GIB
        self.counter.available = 4 * GIB
        self.pool.consumed("a", 4 * GIB)
        self.assertTrue(self.launch("b", GIB)["ok"])
        self.pool.release("b")
        self.counter.anon["1"] = 2 * GIB
        self.counter.available = 8 * GIB
        self.assertEqual(self.summary()["memory_reserved"], 4 * GIB)
        self.assertEqual(self.launch("c", 5 * GIB, "2")["error"], "memory")

    def test_unbudgeted_burst_cannot_all_take_the_same_headroom(self):
        self.counter.available = GIB + 10 * GIB // 64
        gpu = self.counter.cards[0]
        self.assertTrue(self.launch("a", None, gpu=gpu)["ok"])
        self.assertEqual(self.launch("b", None, "2")["error"], "memory")
        self.pool.startup["a"] = time.monotonic() - 1
        self.assertTrue(self.launch("b", None, "2")["ok"])
        self.assertEqual(self.summary()["gpus"][0]["reserved_by"], "1")
        self.assertEqual(self.summary()["steps"]["1"]["processes"], 1)
        self.pool.release("a")
        self.assertIsNone(self.summary()["gpus"][0]["reserved_by"])

    def test_unknown_anonymous_use_never_reduces_budget(self):
        self.counter.anon["1"] = None
        self.launch("a", 4 * GIB)
        self.counter.anon["1"] = 3 * GIB
        self.assertEqual(self.summary()["memory_reserved"], 4 * GIB)
        self.assertEqual(self.launch("b", 5 * GIB)["error"], "memory")

    def test_pressure_and_missing_counters(self):
        self.counter.available = None
        self.assertEqual(self.launch("x", MIB)["error"], "unknown")
        self.assertTrue(self.launch("unbudgeted", None)["ok"])
        self.assertEqual(self.summary()["pressure"], "unknown")
        with patch.object(self.counter, "memory", return_value=dict(self.counter.memory(),
                                                                  memory_available_upper_bound=MIB)):
            self.assertEqual(self.launch("critical", None)["error"], "memory")
        self.counter.available = GIB
        for amount in (None, MIB):
            self.assertEqual(self.launch("deny", amount)["error"], "memory")
        self.assertEqual(self.summary()["pressure"], "critical")
        self.counter.available = GIB + 20 * MIB
        self.assertTrue(self.launch("small", MIB)["ok"])
        self.assertEqual(self.summary()["pressure"], "low")
        self.assertEqual(policy.capacity(dict(self.counter.memory(), memory_psi=15))["pressure"], "critical")
        self.assertEqual(policy.capacity({"memory_total": 500 * GIB})["memory_margin"], 16 * GIB)
        self.assertLessEqual(policy.capacity({"memory_total": GIB})["memory_margin"], GIB // 5)

    def test_invalid_requests_are_side_effect_free_and_tickets_are_scoped(self):
        token = self.pool.tickets["1"][1]
        ok = dict(ticket=token, op="process", ram=MIB)
        for field, value in (("op", "remove"), ("ticket", "x" * 48), ("ticket", None), ("ram", -4),
                             ("ram", 0), ("ram", True), ("ram", "4G"), ("ram", 2**63),
                             ("gpu", "0"), ("gpu", ["1"]), ("gpu", "GPU-" + str(uuid.uuid4()))):
            self.assertIn("error", self.pool.request("h", dict(ok, **{field: value}), {}))
        self.assertFalse(self.pool.holders)
        self.pool.update(self.pool.sample, time.time(), {"1": (Path("replacement"), None)})
        self.assertIsNone(self.pool.owner(token))
        self.assertIsNone(self.pool.owner("0" * 48))
        self.pool.at -= policy.FRESH + 1
        self.assertEqual(self.launch("expired", MIB)["error"], "stale")


class Service(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = base / "hold"
        (self.folder / "members").mkdir(parents=True)
        (self.folder / "started").mkdir()
        self.key = secrets.token_hex(32)
        self.job = str(int(uuid.uuid4()) % 10**9 + 1)
        self.runs = {}
        self.counter = Fake()
        for step, agent in (("1", "codex"), ("2", "claude")):
            run = base / ("separate-project-" + step) / "private-folder"
            self.runs[step] = run
            (run / "live").mkdir(parents=True)
            (run / "home").mkdir()
            (run / "session.json").write_text(json.dumps(dict(agent=agent, name="secret-name")))
            (run / "paths.json").write_text(json.dumps({"runs": str(run)}))
            (run / "live/slurm_job_id.txt").write_text(self.job)
            (run / "live/slurm_step_id.txt").write_text(step)
            folder, kind = ("members", "member") if step == "1" else ("started", "queue")
            entry = hold_entries.signed_entry(self.key, kind, run)
            (self.folder / folder / (step + ".json")).write_text(json.dumps(entry))
        self.enterContext(patch.dict(os.environ, self.env("1")))
        self.hub = hub.Hub(self.folder, self.key, self.job, self.counter)
        self.addCleanup(self.hub.listener.close)
        self.hub.refresh()
        self.thread = threading.Thread(target=self.hub.serve, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.hub.stop()
        self.thread.join(2)
        self.assertFalse(self.thread.is_alive())

    def env(self, step):
        return dict(AGENTRUN_DIR=str(self.runs[step]), AGENTRUN_SHARED_JOB="1", AGENTRUN_ROLE="worker",
                    SLURM_JOB_ID=self.job, SLURM_STEP_ID=step, AGENTRUN_GPU_COUNT="2",
                    CUDA_VISIBLE_DEVICES="3,1", NVIDIA_VISIBLE_DEVICES="all",
                    AGENTRUN_DELEGATE_PATHS=str(self.runs[step] / "paths.json"))

    def test_isolation_and_private_aggregation(self):
        one, two = self.runs.values()
        (two / policy.ACTIVITY).write_text(json.dumps(dict(at=time.time(), foreground=2, processes=1, delegates=3,
                                                          command="secret-command", name="secret-name")))
        self.hub.refresh()
        raw = policy.load(one, policy.STATE)
        self.assertNotEqual(raw["ticket"], policy.load(two, policy.STATE)["ticket"])
        self.assertEqual((one / policy.STATE).stat().st_mode & 0o777, 0o600)
        self.assertEqual(raw["steps"]["2"]["delegates"], 3)
        for data in (raw, policy.load(self.folder, "resources.json"), client.query()):
            self.assertNotRegex(json.dumps(data), r"private-folder|secret-|anon_by_step|memory_anon|GPU-")
        self.assertNotIn("ticket", policy.load(self.folder, "resources.json"))
        self.assertNotIn("ticket", client.query())
        (two / "live/session_finished.txt").touch()
        self.hub.refresh()
        self.assertEqual(list(client.query()["steps"]), ["1"])

    def test_symlinks_unsigned_members_wrong_job_and_bad_inputs(self):
        one, two = self.runs.values()
        (self.folder / "members/extra").write_text(str(two))
        (two / "live/slurm_job_id.txt").write_text("other")
        self.assertEqual(list(hub.members(self.folder, self.key, self.job)), ["1"])
        (one / policy.STATE).unlink()
        guard = one / "guard"
        guard.write_text("must survive")
        (one / policy.STATE).symlink_to(guard)
        self.assertIsNone(client.snapshot())
        self.hub.refresh()
        self.assertEqual(guard.read_text(), "must survive")
        (one / "live").rename(one / "elsewhere")
        (one / "live").symlink_to(one / "elsewhere")
        self.assertEqual(hub.members(self.folder, self.key, self.job), {})
        self.assertIsNone(client.snapshot())

    def test_socket_lifetime_blocks_oversubscription_then_releases_on_crash(self):
        lease = client.reserve(5 * GIB)
        self.addCleanup(lease.close)
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], pass_fds=lease.fds)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        lease.close()
        with patch.dict(os.environ, self.env("2")):
            with self.assertRaisesRegex(ValueError, "Shared RAM"):
                client.reserve(3 * GIB)
            self.assertEqual(client.query()["memory_reserved"], 5 * GIB)
            child.kill()
            child.wait(timeout=3)
            with contextlib.closing(client.reserve(7 * GIB)) as new:
                self.assertEqual(len(new.fds), 1)
        self.assertEqual(client.query()["memory_reserved"], 0)

    def test_simultaneous_launch_race_and_malformed_packet(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as bad:
            bad.connect(policy.address(self.job))
            bad.send(b"[" * 1025)
        barrier = threading.Barrier(10)

        def attempt(index):
            data = client._record(None, self.env(str(index % 2 + 1)))
            barrier.wait(3)
            return client._request(data, op="process", ram=2 * GIB)

        with ThreadPoolExecutor(max_workers=10) as group:
            replies = list(group.map(attempt, range(10)))
        for sock, _ in replies:
            self.addCleanup(sock.close)
        self.assertEqual(sum(bool(answer.get("ok")) for _, answer in replies), 3)
        self.assertEqual(client.query()["memory_headroom"], GIB)

    def test_gpu_excludes_direct_writers_and_rolls_back_when_ram_does_not_fit(self):
        first, second = self.counter.cards
        mask = os.environ["CUDA_VISIBLE_DEVICES"]
        with patch.object(task_gpu, "candidates", return_value=[first, second]):
            with self.assertRaisesRegex(ValueError, "Shared RAM"):
                client.reserve(9 * GIB, "auto")
            with contextlib.closing(client.reserve(MIB, "auto")) as lease:
                self.assertEqual(lease.environment["CUDA_VISIBLE_DEVICES"], first)
                self.assertEqual(len(lease.fds), 2)
                self.assertEqual(os.environ["CUDA_VISIBLE_DEVICES"], mask)
                writer = {}
                with patch.dict(os.environ, self.env("2")), task_gpu.assign(writer, True) as state:
                    self.assertEqual(state, "available")
                    self.assertEqual(writer["CUDA_VISIBLE_DEVICES"], second)
                    with contextlib.closing(client.track_device(second, self.runs["2"])):
                        self.assertEqual([gpu["reserved_by"] for gpu in client.query()["gpus"]], ["1", "2"])
                        with self.assertRaisesRegex(ValueError, "idle GPU"):
                            client.reserve(None, "auto")
            with task_gpu.assign({}, True) as state:
                self.assertEqual(state, "available")
        self.assertEqual(client.query()["memory_reserved"], 0)

    def test_numeric_gpu_is_a_local_ordinal_and_cannot_expand_the_mask(self):
        devices = self.counter.cards
        with patch.object(task_gpu, "query", side_effect=[devices, [devices[1] + ", 2, 8"], []]) as query:
            with contextlib.closing(client.reserve(None, "1")) as lease:
                self.assertEqual(lease.environment["CUDA_VISIBLE_DEVICES"], devices[1])
                self.assertEqual(query.call_args_list[-1].args[1], "--id=" + devices[1])
        with patch.object(task_gpu, "query", return_value=devices):
            with self.assertRaisesRegex(ValueError, "visibility"):
                client.reserve(None, "2")
        with patch.dict(os.environ, CUDA_VISIBLE_DEVICES=""):
            with self.assertRaisesRegex(ValueError, "No such GPU"):
                client.reserve(None, "auto")

    def test_missing_stale_or_wrong_job_never_claims_an_explicit_reservation(self):
        path = self.runs["1"] / policy.STATE
        original = json.loads(path.read_text())
        for change in (dict(job="other"), dict(self="2"), dict(at=time.time() - 29), dict(ticket="bogus")):
            path.write_text(json.dumps(dict(original, **change)))
            self.assertIsNone(client.snapshot())
            self.assertEqual(client.reserve().fds, ())
            with self.assertRaisesRegex(ValueError, "No command started"):
                client.reserve(GIB)
        path.write_text("[" * 8000)
        self.assertIsNone(client.snapshot())
        self.hub.refresh()
        self.stop()
        self.assertIsNotNone(client.query())  # the fresh on-disk sample
        with patch("resource_sampler.Sampler.memory", return_value=self.counter.memory()):
            self.assertFalse(client.reserve().fds)
        with patch("resource_sampler.Sampler.memory", return_value={"memory_total": GIB, "memory_available": MIB}):
            with self.assertRaisesRegex(ValueError, "Shared RAM"):
                client.reserve()
        with self.assertRaisesRegex(ValueError, "unavailable"):
            client.reserve(GIB)

    def test_all_query_surfaces_return_the_same_redacted_view(self):
        data = client.query()
        for args in (["agent-resources", "--json"], ["agent-delegate", "resources"]):
            cmd = [str(RUNTIME / args[0]), *args[1:]]
            run = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(json.loads(run.stdout)["steps"], data["steps"])
        rows = [dict(job=self.job, workdir=str(self.folder))]
        output = io.StringIO()
        with patch.object(hold, "holders", return_value=rows), contextlib.redirect_stdout(output), \
                patch.object(sys, "argv", ["hold.py", "resources", "--json"]):
            self.assertEqual(hold.main(), 0)
            self.assertEqual(json.loads(output.getvalue())["steps"], data["steps"])
            self.assertIn("RAM", policy.render(data))
            with self.assertRaises(ValueError):
                hold.show_resources("other", True)

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "Requires MCP")
    def test_mcp_parent_without_workspace_access(self):
        import asyncio
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from shared_lease import gate

        async def exercise():
            params = StdioServerParameters(command=sys.executable, args=[str(RUNTIME / "delegate_mcp.py")],
                                           env=dict(self.env("2"), AGENTRUN_ROLE="orchestrator"))
            async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
                await session.initialize()
                self.assertIn("delegate_resources", {tool.name for tool in (await session.list_tools()).tools})
                with gate(self.runs["2"], True), contextlib.closing(client.reserve(GIB)):
                    reply = await asyncio.wait_for(session.call_tool("delegate_resources", {}), 5)
                    self.assertFalse(reply.isError, reply.content)
                    data = json.loads(reply.content[0].text)
                    self.assertEqual(data["self"], "2")
                    self.assertEqual(data["steps"]["1"]["memory_reserved"], GIB)
                    self.assertNotIn("ticket", data)

        asyncio.run(exercise())

    def test_emergency_denies_only_new_procwatch_starts_and_keeps_status_alive(self):
        self.counter.available = 0
        self.assertEqual(client.query()["pressure"], "critical")
        for amount in (None, MIB):
            with self.assertRaisesRegex(ValueError, "Shared RAM"):
                client.reserve(amount)
        self.counter.available = 4 * GIB
        with contextlib.closing(client.reserve(2 * GIB)):
            self.assertEqual(client.query()["memory_headroom"], GIB)

    def test_recent_pressure_still_applies_on_socket_failure_and_huge_times_are_ignored(self):
        (self.runs["2"] / policy.ACTIVITY).write_text(json.dumps(dict(at=10**400)))
        self.counter.available = GIB + MIB
        self.hub.refresh()
        self.assertEqual(client.snapshot()["pressure"], "low")
        for failure in (OSError(), (socket.socket(), {"error": "stale"})):
            with patch.object(client, "_request", side_effect=[failure]):
                with self.assertRaisesRegex(ValueError, "Shared RAM"):
                    client.reserve()

    def test_atomic_sample_rollover_during_read_retries_without_weakening_link_checks(self):
        self.counter.available = 0
        self.hub.refresh()
        target = self.runs["1"] / policy.STATE
        inode = target.stat().st_ino
        replacement = target.with_suffix(".tmp")
        replacement.write_bytes(target.read_bytes())
        fstat = os.fstat

        def rollover(fd):
            result = fstat(fd)
            if result.st_ino == inode and replacement.exists():
                os.replace(replacement, target)
            return result

        with patch.object(os, "fstat", side_effect=rollover):
            self.assertEqual(client.snapshot()["pressure"], "critical")
        self.assertFalse(replacement.exists())
        os.link(target, replacement)
        self.assertIsNone(client.snapshot())

    def test_group_usage_publishes_on_owned_connection_and_releases_with_it(self):
        with contextlib.closing(client.reserve(4 * GIB)) as lease:
            self.counter.available -= 3 * GIB
            self.counter.anon["1"] = 3 * GIB
            lease.sockets[0].send(json.dumps(dict(anon=2 * GIB)).encode())
            self.assertEqual(client.query()["memory_reserved"], 2 * GIB)
            lease.sockets[0].send(b"invalid")
            self.assertEqual(client.query()["memory_reserved"], 2 * GIB)
        self.assertEqual(client.query()["memory_reserved"], 0)

    def test_idle_unresponsive_client_does_not_block_others(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as idle:
            idle.connect(policy.address(self.job))
            with contextlib.closing(client.reserve(GIB)):
                self.assertEqual(client.query()["memory_reserved"], GIB)

    def test_launch_nudge_and_pressure_check_before_first_snapshot(self):
        self.assertTrue(client.announce())
        self.assertTrue(self.hub.changed.is_set())
        (self.runs["1"] / policy.STATE).unlink()
        with patch.dict(os.environ, AGENTRUN_RESOURCE_HOLD="1"), patch("resource_client.time.sleep"), \
                patch("resource_sampler.Sampler.memory", return_value={"memory_total": GIB, "memory_available": 0}):
            with self.assertRaisesRegex(ValueError, "Shared RAM"):
                client.reserve()
            with self.assertRaisesRegex(ValueError, "No command started"):
                client.reserve(MIB)
        self.assertEqual(client.reserve().note, "")  # no disruption to a legacy dispatcher

    def test_explicit_cold_start_can_use_first_sample_without_retrying_command(self):
        (self.runs["1"] / policy.STATE).unlink()
        samples = []

        def collect(_duration):
            samples.append(None)
            if len(samples) == 7:
                self.hub.refresh()

        with patch.dict(os.environ, AGENTRUN_RESOURCE_HOLD="1"), patch("resource_client.time.sleep", side_effect=collect):
            with contextlib.closing(client.reserve(GIB)):
                self.assertEqual(client.query()["memory_reserved"], GIB)
        self.assertEqual(len(samples), 7)
