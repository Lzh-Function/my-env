"""Exercise procwatch + a mounted agentrun client without real GPUs or a real hold."""
import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT.parent / "one-node-slurm-agents-capsule/runtime/agentrun"
sys.path.insert(0, str(ROOT))
from agent_procwatch import resources

CLIENT = r"""
import json, os, socket
from pathlib import Path
from resource_sibling import GPU

class Lease:
    def __init__(self, gpu):
        self.sock = socket.socket(socket.AF_UNIX)
        try:
            self.sock.bind('\0' + os.environ['LEASE_NAME'])
        except OSError:
            self.sock.close()
            raise ValueError("reservation in use")
        self.fds = (self.sock.fileno(),)
        self.note = 'hold-coordination'
        self.environment = {'TEST_LEASE': os.readlink('/proc/self/fd/' + str(self.fds[0]))}
        if gpu is not None:
            self.environment['CUDA_VISIBLE_DEVICES'] = GPU
    def close(self):
        self.sock.close()
        Path('closed').touch()

def reserve(ram, gpu):
    Path('request').write_text(json.dumps([ram, gpu]))
    if os.environ.get('DENY_START'):
        raise ValueError("memory pressure")
    return Lease(gpu)
"""

CLI = """
from pathlib import Path
import os
from agent_procwatch import cli, resources
resources.CLIENT = Path(os.environ['TEST_CLIENT'])
if 'TEST_GPU_UUID' in os.environ:
    import sys
    sys.path.insert(0, str(resources.CLIENT.parent))
    import task_gpu
    task_gpu.candidates = lambda count, ordinal: [os.environ['TEST_GPU_UUID']]
cli.entry()
"""


class ReservationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.state = self.work / "state"
        runtime = self.work / "mount"
        runtime.mkdir()
        (runtime / "resource_sibling.py").write_text("GPU = 'GPU-fixture'")
        (runtime / "resource_client.py").write_text(CLIENT)
        for module in ("resource_client", "resource_sibling"):
            (self.work / f"{module}.py").write_text("open('shadowed','w').close(); raise AssertionError")
        self.env = dict(os.environ, PROCWATCH_DIR=str(self.state), PROCWATCH_NOTIFY_INBOX="",
                        PYTHONPATH=str(ROOT), AGENTRUN_SHARED_JOB="1", CUDA_VISIBLE_DEVICES="0,1",
                        TEST_CLIENT=str(runtime / "resource_client.py"), LEASE_NAME=f"procwatch-{os.urandom(14).hex()}")

    def cli(self, *args, expected=0, **env):
        result = subprocess.run([sys.executable, "-c", CLI, *args], env=dict(self.env, **env), cwd=self.work,
                                text=True, capture_output=True, timeout=15, check=False)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        self.assertFalse((self.work / "shadowed").exists())
        return result

    def leased(self):
        with socket.socket(socket.AF_UNIX) as probe:
            try:
                probe.bind("\0" + self.env["LEASE_NAME"])
            except OSError:
                return True
            return False

    def record(self, name):
        return json.loads((self.state / f"{name}.json").read_text())

    def test_arguments(self):
        for suffix, shift in zip("KmGT", [10, 20, 30, 40]):
            self.assertEqual(resources.ram_bytes(f"3{suffix}"), 3 << shift)
        for value in ("", "0G", "-3M", "8", "1.2G", "1GiB", "8 G", "99999999T"):
            with self.assertRaises(argparse.ArgumentTypeError):
                resources.ram_bytes(value)
        for value in ("-1", "0,1", "all", "GPU-abc"):
            with self.assertRaises(argparse.ArgumentTypeError):
                resources.gpu_choice(value)
        self.cli("start", "conflict", "--ram", "1G", "--ram-limit", "1G", "--", "true", expected=2)
        self.assertFalse(self.state.exists())

    def test_no_runtime_or_outside_hold(self):
        for kwargs in ({"AGENTRUN_SHARED_JOB": "0"}, {"TEST_CLIENT": str(self.work / "missing.py")}):
            result = self.cli("run", "--", "echo", "--ram", "32G", "--gpu", "3", **kwargs)
            self.assertEqual(result.stdout, "--ram 32G --gpu 3\n")
            result = self.cli("start", "no", "--gpu", "0", "--", "touch", "bad", expected=2, **kwargs)
            self.assertIn("--gpu", result.stderr)
            self.assertFalse((self.work / "bad").exists())
            self.assertFalse((self.work / "request").exists())

    def test_implicit_and_explicit_denial_preserve_previous_run_and_custom_log(self):
        self.cli("run", "--name", "old", "--", "echo", "original")
        previous = self.record("old")
        custom = self.work / "custom.log"
        custom.write_text("prior")
        for flags, request in (([], [None, None]), (["--ram", "2g", "--gpu", "0"], [2 << 30, "0"])):
            result = self.cli("start", "old", "--log", str(custom), *flags, "--", "touch", "bad",
                              expected=2, DENY_START="1")
            self.assertIn("memory pressure", result.stderr)
            self.assertEqual(json.loads((self.work / "request").read_text()), request)
            self.assertEqual(self.record("old"), previous)
            self.assertFalse((self.state / "old").exists())
            self.assertFalse((self.work / "bad").exists())
            self.assertEqual((self.state / "old.log").read_text(), "original\n")
            self.assertEqual(custom.read_text(), "prior")

    def test_lease_in_supervisor_only_and_released_before_notification(self):
        command = """
import os, time
from pathlib import Path
assert not any(os.path.islink('/proc/self/fd/' + fd)
               and os.readlink('/proc/self/fd/' + fd) == os.environ['TEST_LEASE'] for fd in os.listdir('/proc/self/fd'))
print(os.environ['CUDA_VISIBLE_DEVICES'], flush=True)
deadline = time.monotonic() + 10
while not Path("done").exists() and time.monotonic() < deadline:
    time.sleep(0.05)
"""
        try:
            result = self.cli("start", "train", "--gpu", "auto", "--ram", "8G", "--", sys.executable,
                              "-c", command, PROCWATCH_NOTIFY_INBOX=str(self.work / "inbox"))
            self.assertIn("hold-coordination", result.stderr)
            self.assertTrue((self.work / "closed").exists())
            self.assertTrue(self.leased())
            record = self.record("train")
            self.assertEqual((record["ram_bytes"], record["gpu"]), (8 << 30, "auto"))
            self.assertNotIn("ram_limit_bytes", record)
            result = self.cli("run", "--gpu", "0", "--", "true", expected=2)
            self.assertIn("reservation in use", result.stderr)
        finally:
            (self.work / "done").touch()
        deadline = time.monotonic() + 4
        while "exit_code" not in self.record("train") and time.monotonic() < deadline:
            time.sleep(0.03)
        self.assertEqual(self.record("train")["exit_code"], 0)
        self.assertFalse(self.leased())
        self.assertEqual((self.state / "train.log").read_text(), "GPU-fixture\n")
        self.cli("status", "train")
        result = self.cli("run", "--ram", "1K", "--", "bash", "-c", 'sleep 1.3; echo "$CUDA_VISIBLE_DEVICES"')
        self.assertEqual(result.stdout, "0,1\n")

    def test_failed_exec_releases_lease(self):
        self.cli("run", "--name", "fail", "--ram", "2M", "--", "/no-such/executable", expected=127)
        self.assertFalse(self.leased())
        self.assertEqual(self.record("fail")["exit_code"], 127)

    def test_memory_limit_only_stops_its_own_group(self):
        command = """
import signal, subprocess, sys, time
signal.signal(signal.SIGTERM, lambda *_: None)
child = subprocess.Popen([sys.executable, "-c", "import time; data = bytearray(32 << 20); time.sleep(7)"])
print("worker exit", child.wait(), flush=True)
time.sleep(7)
"""
        with subprocess.Popen(["sleep", "10"], start_new_session=True) as other:
            try:
                self.cli("run", "--name", "limited", "--ram-limit", "24M", "--", sys.executable, "-c", command,
                         expected=128 + signal.SIGKILL)
                self.assertIsNone(other.poll())
            finally:
                other.terminate()
        record = self.record("limited")
        self.assertEqual(record["ram_bytes"], 24 << 20)
        self.assertEqual(record["ram_limit_bytes"], 24 << 20)
        self.assertTrue(record["ram_limit_exceeded"])
        self.assertGreater(record["ram_observed_bytes"], 24 << 20)
        self.assertIn("worker exit -15", (self.state / "limited.log").read_text())
        self.assertIn("--ram-limit", self.cli("status", "limited").stdout)
        self.assertFalse(self.leased())

    def test_usage_counts_shared_pages_proportionally_and_skips_reused_pids(self):
        folders = [Path("/proc/10"), Path("/proc/20"), Path("/proc/30")]
        with patch.object(Path, "iterdir", return_value=folders), \
                patch.object(os, "getpgid", side_effect=[10, 10, 30]), \
                patch.object(resources, "_member", side_effect=[(1, 200), (2, 200), (1, 200), (3, 200)]), \
                patch.object(resources, "_pss", return_value=(1024, 512)):
            self.assertEqual(resources._usage(10, 4096), (1024, 512))

    def test_old_kernels_and_unrelated_memory_do_not_grant_credit(self):
        path = self.work / "smaps_rollup"
        path.write_text("Pss: 32 kB\nAnonymous: 36 kB\n")
        self.assertEqual(resources._pss(self.work), (32 << 10, 0))
        path.write_text("Pss: 32 kB\nPss_File: 20 kB\nPss_Anon: 12 kB\n")
        self.assertEqual(resources._pss(self.work), (32 << 10, 12 << 10))

    def test_reporting_only_uses_seqpacket_and_never_closes_the_lease(self):
        for mode in (socket.SOCK_DGRAM, socket.SOCK_STREAM, socket.SOCK_SEQPACKET):
            sender, peer = socket.socketpair(socket.AF_UNIX, mode)
            with sender, peer:
                peer.settimeout(1)
                allowed = mode == socket.SOCK_SEQPACKET
                self.assertEqual(resources._report(sender.fileno(), 123), allowed)
                if allowed:
                    self.assertEqual(peer.recv(1024), b'{"anon":123}')
                sender.send(b"lease active")
                self.assertEqual(peer.recv(1024), b"lease active")
                peer.close()
                self.assertFalse(resources._report(sender.fileno(), 123))
                self.assertGreaterEqual(sender.fileno(), 0)

    def test_full_report_queue_drops_one_sample_without_blocking(self):
        with patch.object(socket, "fromfd") as duplicate:
            channel = duplicate.return_value.__enter__.return_value
            channel.getsockopt.side_effect = [socket.SOCK_SEQPACKET, socket.AF_UNIX]
            channel.send.side_effect = BlockingIOError()
            self.assertTrue(resources._report(7, 100))
            self.assertTrue(channel.send.call_args.args[1] & socket.MSG_DONTWAIT)

    def test_no_wait_overhead_for_fast_jobs_and_no_duplicate_scan_on_report(self):
        child = Mock(pid=123)
        child.poll.return_value = None
        child.wait.return_value = 0
        with patch.object(resources, "_usage", return_value=(1024, 512)) as usage, \
                patch.object(resources, "_report") as report:
            self.assertEqual(resources.wait(child, 0), (0, None))
            child.wait.assert_called_with(timeout=None)
            self.assertEqual(resources.wait(child, 0, 7), (0, None))
            usage.assert_not_called()
            child.wait.side_effect = [subprocess.TimeoutExpired("job", 1), 0]
            with patch.object(resources.time, "monotonic", side_effect=[0, 5, 5]):
                self.assertEqual(resources.wait(child, 8192, 7), (0, None))
            usage.assert_called_once_with(123, 0)
            report.assert_called_once_with(7, 512)

    def test_detached_supervisor_reports_only_declared_jobs(self):
        Path(self.env["TEST_CLIENT"]).write_text(r"""
import os, socket
def reserve(ram, gpu):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    sock.connect('\0' + os.environ['LEASE_NAME'])
    class Lease:
        fds, environment, note = (sock.fileno(),), {}, ''
        def close(self):
            sock.close()
    return Lease()
""")
        command = """
import time
from pathlib import Path
data = bytearray(4 << 20)
deadline = time.monotonic() + 12
while not Path("done").exists() and time.monotonic() < deadline:
    time.sleep(0.05)
"""
        channels = {}
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server:
            server.bind("\0" + self.env["LEASE_NAME"])
            server.listen()
            server.settimeout(2)
            try:
                for name, flags in (("plain", []), ("declared", ["--ram", "64M"]), ("limited", ["--ram-limit", "64M"])):
                    self.cli("start", name, *flags, "--", sys.executable, "-c", command)
                    sock, _ = server.accept()
                    self.addCleanup(sock.close)
                    sock.settimeout(8)
                    channels[name] = sock
                for name in ("declared", "limited"):
                    packet = json.loads(channels[name].recv(1024))
                    self.assertEqual(set(packet), {"anon"})
                    if resources._pss(Path("/proc/self"))[1]:
                        self.assertGreaterEqual(packet["anon"], 4 << 20)
            finally:
                (self.work / "done").touch()
        self.cli("wait", *channels, "--timeout", "5")
        self.assertEqual(channels["plain"].recv(1024), b"")
        for name in channels:
            self.assertEqual(self.record(name)["exit_code"], 0)

    def test_memory_stop_cannot_look_like_success(self):
        command = """
import signal, sys, time
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
data = bytearray(16 << 20)
time.sleep(7)
"""
        self.cli("run", "--name", "caught", "--ram-limit", "8M", "--", sys.executable, "-c", command,
                 expected=125)
        record = self.record("caught")
        self.assertEqual((record["exit_code"], record["command_exit_code"]), (125, 0))
        self.assertTrue(record["ram_limit_exceeded"])

    @unittest.skipUnless((RUNTIME / "resource_client.py").is_file(), "requires the sibling agentrun runtime")
    def test_shared_job_with_real_hub_and_client(self):
        # Only hardware discovery and Slurm membership are simulated. The Unix
        # sockets, descriptor inheritance, GPU lock and admission policy are real.
        with patch.object(sys, "path", [str(RUNTIME), *sys.path]):
            import resource_hub
            import resource_policy

        class Sampler:
            def __init__(self):
                self.usage = {}

            def memory(self, step_ids=()):
                return {"memory_total": 10 << 30, "memory_available": (8 << 30) - sum(self.usage.values()),
                        "anon_by_step": {step: self.usage.get(step, 0) for step in step_ids}}

        job = str(int.from_bytes(os.urandom(4), "big"))
        gpu = "GPU-" + str(uuid.uuid4())
        runs = {str(i): (self.work / agent, agent) for i, agent in enumerate(("claude", "codex", "antigravity"))}
        hub = resource_hub.Hub(self.work, None, job, sampler=Sampler())
        sample = dict(hub.sampler.memory(), steps={k: {"memory_anon": 0} for k in runs}, gpus=[{"uuid": gpu}])
        hub.pool.update(sample, time.time(), runs)
        for step, (run, ticket) in hub.pool.tickets.items():
            (run / "live").mkdir(parents=True)
            (run / resource_policy.STATE).write_text(json.dumps(dict(hub.pool.summary(), self=step, ticket=ticket)))
        server = threading.Thread(target=hub.serve, daemon=True)
        server.start()
        self.addCleanup(server.join, 2)
        self.addCleanup(hub.stop)
        self.env.update(TEST_CLIENT=str(RUNTIME / "resource_client.py"), SLURM_JOB_ID=job,
                        TEST_GPU_UUID=gpu, NVIDIA_VISIBLE_DEVICES="all", AGENTRUN_GPU_COUNT="1")

        def session(step):
            run = runs[step][0]
            return {"SLURM_STEP_ID": step, "AGENTRUN_DIR": str(run), "PROCWATCH_DIR": str(run / "live/processes")}

        command = """
import os, time
from pathlib import Path
print(os.environ["CUDA_VISIBLE_DEVICES"], flush=True)
data = bytearray(4 << 20)
deadline = time.monotonic() + 15
while not Path("done").exists() and time.monotonic() < deadline:
    time.sleep(0.05)
"""
        try:
            self.cli("run", "--detach-after", "0.15", "--name", "train", "--gpu", "auto", "--ram", "6G",
                     "--", sys.executable, "-c", command, **session("0"), expected=124)
            hub.sampler.usage["0"] = 4 << 20
            denied = self.cli("run", "--ram", "6G", "--", "true", **session("1"), expected=2)
            self.assertIn("RAM", denied.stderr)
            denied = self.cli("run", "--gpu", "0", "--", "true", **session("2"), expected=2)
            self.assertIn("GPU", denied.stderr)
            self.cli("run", "--ram", "128M", "--", "true", **session("2"))
            # A real packet reaches the hub after the foreground CLI has exited.
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                with hub.lock:
                    if hub.pool.usage:
                        break
                time.sleep(0.05)
            with hub.lock:
                self.assertTrue(hub.pool.usage)
                self.assertEqual(len(hub.pool.holders), 1)
                current = hub.pool.summary(hub.sampler.memory(runs))
            if resources._pss(Path("/proc/self"))[1]:
                self.assertEqual(current["memory_reserved"], (6 << 30) - (4 << 20))
        finally:
            (self.work / "done").touch()
        self.cli("wait", "train", "--timeout", "6", **session("0"))
        hub.sampler.usage.clear()
        self.assertEqual((runs["0"][0] / "live/processes/train.log").read_text().strip(), gpu)
        self.cli("run", "--gpu", "0", "--ram", "6G", "--", "true", **session("1"))
