"""Compute-node measurements without a live allocation or any privileged mount."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime/agentrun"))
import resource_sampler as sampler

GPU1 = "GPU-12345678-0000-1111-2222-abcdefabcdef"
GPU2 = "GPU-87654321-0000-1111-2222-abcdefabcdef"
GIB = 1024 ** 3


def put(directory, name, content):
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(content))


class Measurements(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"PATH": os.environ["PATH"], "SLURM_JOB_ID": "913",
                                                 "SLURM_CPUS_ON_NODE": "12"}, clear=True))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.proc, self.cgroup = root / "proc", root / "cgroup"
        self.job = self.cgroup / "system.slice/slurmstepd.scope/job_913"
        self.step = self.job / "step_20"
        put(self.proc, "self/cgroup", "0::/system.slice/slurmstepd.scope/job_913/step_batch/user/task_0\n")
        put(self.proc, "meminfo", f"MemTotal: {32 * 2**20} kB\nMemAvailable: {12 * 2**20} kB\n")
        put(self.proc, "pressure/memory", "some avg10=12.20 avg60=3.05\nfull avg10=0.50 avg60=0.03\n")
        put(self.job, "memory.pressure", "some avg10=15.25 avg60=2.4\nfull avg10=8.12 avg60=15.23\n")
        put(self.job, "memory.current", 11 * GIB)
        put(self.job, "memory.max", 16 * GIB)
        put(self.job, "memory.stat", f"anon {6 * GIB}\ninactive_file {4 * GIB}\nfile_dirty {GIB}\n")
        put(self.job, "cpu.stat", "usage_usec 10000000\nuser_usec 10000000\n")
        put(self.step, "cpu.stat", "usage_usec 8000000\n")
        put(self.step, "memory.current", 5 * GIB)
        put(self.step, "memory.stat", f"anon {4 * GIB}\n")

    def collector(self):
        return sampler.Sampler(self.proc, self.cgroup)

    def test_exact_job_membership_and_interval_measurements(self):
        s = self.collector()
        self.assertEqual(s.memory(), {"memory_total": 16 * GIB, "memory_used": 11 * GIB, "memory_available": 8 * GIB,
                                     "memory_available_upper_bound": None, "memory_psi": 8.12, "memory_anon": 6 * GIB})
        put(self.job / "step_2", "memory.current", "1234")
        with patch.object(sampler, "time") as clock:
            clock.monotonic.return_value = 10
            first = s.sample(["20", "3", "../job_1", "2/user", "batch", 12])
            self.assertEqual(set(first["steps"]), {"20", "3"})
            self.assertEqual(first["steps"]["3"], {"cpu_cores": None, "memory_used": None, "memory_anon": None})
            self.assertIsNone(first["cpu_cores"])
            self.assertEqual(first["cpu_total"], 12)
            self.assertEqual(first["steps"]["20"], {"cpu_cores": None, "memory_used": 5 * GIB, "memory_anon": 4 * GIB})
            put(self.job, "cpu.stat", "usage_usec 20000000\n")
            put(self.step, "cpu.stat", "usage_usec 11000000\n")
            clock.monotonic.return_value = 12
            s.memory()  # A separate emergency check cannot affect CPU rates.
            second = s.sample(["20", "3"])
            self.assertEqual(second["cpu_cores"], 5)
            self.assertEqual(second["steps"]["20"]["cpu_cores"], 1.5)
            clock.monotonic.return_value = 14
            put(self.step, "cpu.stat", "usage_usec 1100\n")
            self.assertIsNone(s.sample(["20"])["steps"]["20"]["cpu_cores"])
            s.sample([])
            clock.monotonic.return_value = 15
            self.assertIsNone(s.sample(["20"])["steps"]["20"]["cpu_cores"])

    def test_sluid_job_and_step_membership(self):
        name = "sEKNKTV3WPV500"
        self.job.rename(self.job.with_name(name))
        put(self.proc, "self/cgroup", f"0::/system.slice/slurmstepd.scope/{name}/step_batch/user/task_0\n")
        data = self.collector().sample(["20"])
        self.assertEqual(data["memory_used"], 11 * GIB)
        self.assertEqual(data["steps"]["20"]["memory_used"], 5 * GIB)

    def test_admission_reads_current_step_anon_without_waiting_on_gpu_or_reusing_old_usage(self):
        s = self.collector()
        s.sample(["20"])
        os.environ.update(SLURM_GPUS_ON_NODE="1", CUDA_VISIBLE_DEVICES="0")
        (self.job / "step_21").symlink_to(self.step)
        with patch.object(sampler, "_gpu_query", side_effect=AssertionError):
            self.assertNotIn("anon_by_step", s.memory())
            self.assertEqual(s.memory(["20", "21", "22", "../20"])["anon_by_step"],
                             {"20": 4 * GIB, "21": None, "22": None})
            put(self.step, "memory.current", 4096)
            self.assertEqual(s.memory(["20"])["anon_by_step"], {"20": 4096})
            put(self.step, "memory.stat", "anon 0\n")
            self.assertEqual(s.memory(["20"])["anon_by_step"], {"20": 0})
            (self.step / "memory.stat").unlink()
            self.assertEqual(s.memory(["20"])["anon_by_step"], {"20": None})

    def test_mismatched_job_or_unsafe_path_never_probes_another_step(self):
        for name in ("job_9130", "job_123", "job_913/../job_913", "notslurm"):
            with self.subTest(name=name):
                put(self.proc, "self/cgroup", f"0::/system.slice/slurmstepd.scope/{name}/step_batch/user\n")
                data = self.collector().sample(["20"])
                self.assertEqual(data["memory_available"], 12 * GIB)
                self.assertIsNone(data["steps"]["20"]["memory_used"])

    def test_tightest_headroom_including_parent_limit_node_and_dirty_pages(self):
        s = self.collector()
        put(self.job.parent, "memory.max", 20 * GIB)
        put(self.job.parent, "memory.current", 19 * GIB)
        self.assertEqual(s.memory()["memory_available"], GIB)
        put(self.job.parent, "memory.max", "max")
        put(self.proc, "meminfo", "MemTotal: 33554432 kB\nMemAvailable: 0 kB\n")
        self.assertEqual(s.memory()["memory_available"], 0)
        put(self.proc, "meminfo", "MemTotal: 33554432 kB\nMemAvailable: 16777216 kB\n")
        put(self.job, "memory.max", "max")
        os.environ["SLURM_MEM_PER_NODE"] = str(12 * 1024)
        put(self.job, "memory.stat", f"inactive_file {GIB}\nfile_writeback {2 * GIB}\n")
        self.assertEqual(s.memory()["memory_available"], GIB)
        os.environ["SLURM_MEM_PER_NODE"] = "0"
        self.assertEqual(s.memory()["memory_available"], 16 * GIB)
        self.assertEqual(s.memory()["memory_total"], 32 * GIB)

    def test_lagging_cache_counters_and_namespace_root_limit(self):
        s = self.collector()
        put(self.job, "memory.stat", f"anon {9 * GIB}\nshmem {GIB}\ninactive_file {10 * GIB}\n")
        self.assertEqual(s.memory()["memory_available"], 6 * GIB)
        put(self.cgroup, "memory.max", 18 * GIB)
        put(self.cgroup, "memory.current", 17 * GIB)
        put(self.cgroup, "memory.pressure", "full avg10=14.62 avg60=0.01\n")
        self.assertEqual(s.memory()["memory_available"], GIB)
        self.assertEqual(s.memory()["memory_psi"], 14.62)

    def test_missing_charge_for_a_tighter_limit_never_reports_node_free_as_job_free(self):
        put(self.job.parent, "memory.max", 19 * GIB)
        data = self.collector().memory()
        self.assertIsNone(data["memory_available"])
        self.assertEqual(data["memory_available_upper_bound"], 8 * GIB)
        put(self.job.parent, "memory.max", "max")
        (self.job / "memory.current").unlink()
        self.assertIsNone(self.collector().memory()["memory_available"])
        put(self.proc, "self/cgroup", "0::/\n")
        os.environ["SLURM_MEM_PER_NODE"] = "4096"
        data = self.collector().memory(["20"])
        self.assertIsNone(data["memory_used"])
        self.assertIsNone(data["memory_available"])
        self.assertEqual(data["memory_available_upper_bound"], 4 * GIB)
        self.assertIsNone(data["anon_by_step"]["20"])
        self.assertEqual(data["memory_total"], 4 * GIB)
        put(self.proc, "meminfo", "MemTotal: 33554432 kB\nMemAvailable: 0 kB\n")
        data = self.collector().memory()
        self.assertEqual(data["memory_available"], 0)
        self.assertIsNone(data["memory_available_upper_bound"])

    def test_unknown_job_charge_preserves_node_and_ancestor_shortages_without_claiming_free_ram(self):
        os.environ["SLURM_MEM_PER_NODE"] = "4096"
        (self.job / "memory.current").unlink()
        s = self.collector()
        put(self.proc, "meminfo", "MemTotal: 33554432 kB\nMemAvailable: 65536 kB\n")
        slow = s.sample(["20"])
        self.assertIsNone(slow["memory_available"])
        self.assertEqual(slow["memory_available_upper_bound"], 64 * sampler.MIB)
        put(self.job.parent, "memory.max", 18 * GIB)
        put(self.job.parent, "memory.current", 18 * GIB - 32 * sampler.MIB)
        fast = s.memory(["20"])
        self.assertIsNone(fast["memory_available"])
        self.assertEqual(fast["memory_available_upper_bound"], 32 * sampler.MIB)
        # Losing all free-memory information must clear even a previous upper bound.
        put(self.proc, "meminfo", "MemTotal: 33554432 kB\n")
        (self.job.parent / "memory.current").unlink()
        newer = dict(slow, **s.memory(["20"]))
        self.assertIsNone(newer["memory_available"])
        self.assertIsNone(newer["memory_available_upper_bound"])

    def test_unknown_is_not_zero_and_no_gpu_is_queried_without_an_allocation(self):
        missing = sampler.Sampler(self.proc / "unavailable", self.cgroup / "unavailable")
        with patch.object(sampler, "_gpu_query", side_effect=AssertionError):
            sample = missing.sample(["0"])
        self.assertEqual(sample["gpus"], [])
        for key in ("cpu_cores", "memory_used", "memory_total", "memory_available", "memory_psi"):
            self.assertIsNone(sample[key])
        self.assertTrue(all(x is None for x in sample["steps"]["0"].values()))
        put(self.step, "memory.current", "-1")
        put(self.job, "memory.pressure", "full avg10=nan avg60=0\n")
        self.assertEqual(self.collector().memory()["memory_psi"], .5)
        self.assertIsNone(self.collector().sample(["20"])["steps"]["20"]["memory_used"])

    def test_node_cpu_fallback_excludes_idle_wait_and_guest_time(self):
        put(self.proc, "self/cgroup", "0::/\n")
        put(self.proc, "stat", "cpu 100 0 60 90 20 3 0 0 10 0\n")
        with patch.object(sampler, "time") as clock, patch.object(sampler.os, "sysconf", return_value=100):
            s = self.collector()
            clock.monotonic.return_value = 10
            self.assertIsNone(s.sample([])["cpu_cores"])
            put(self.proc, "stat", "cpu 350 0 110 200 40 3 0 0 20 0\n")
            clock.monotonic.return_value = 12
            self.assertEqual(s.sample([])["cpu_cores"], 1.5)

    def test_only_allocated_uuids_are_requested_and_only_same_job_steps_are_attributed(self):
        os.environ.update(SLURM_GPUS_ON_NODE="2", CUDA_VISIBLE_DEVICES="3,1")
        for pid, group in [(501, "job_913/step_20"), (707, "job_9130/step_20"), (818, "job_913/step_4")]:
            put(self.proc, f"{pid}/cgroup", f"0::/system.slice/slurmstepd.scope/{group}/user/task_0\n")
        data = [[f"{GPU1}, 90, 4096, 8192"], [f"{GPU1}, 501", f"{GPU1}, 707"],
                [f"{GPU2}, 1, 1000, 8000"], [f"{GPU2}, 707", f"{GPU2}, 818"]]
        with patch.object(sampler, "_gpu_query", side_effect=[[GPU1, GPU2]] + data * 2) as probe:
            s = self.collector()
            devices = s.sample(["20"])["gpus"]
            self.assertEqual(devices[0], {"uuid": GPU1, "utilization": 90, "memory_used": 4 * GIB,
                                               "memory_total": 8 * GIB, "busy": True, "steps": ["20"]})
            self.assertTrue(devices[1]["busy"])
            self.assertEqual(devices[1]["steps"], [])
            self.assertNotIn("707", json.dumps(devices))
            self.assertEqual(s.sample(["4"])["gpus"][1]["steps"], ["4"])
            self.assertEqual(probe.call_count, 9)
            for i, call in enumerate(probe.call_args_list[1:]):
                self.assertEqual(call.args[2], "--id=" + (GPU1 if i % 4 < 2 else GPU2))

    def test_gpu_failures_leave_other_resources_available(self):
        os.environ.update(SLURM_GPUS_ON_NODE="1", CUDA_VISIBLE_DEVICES="0")
        for values in ([[GPU1, GPU2]], [["garbage"]], [FileNotFoundError()], [subprocess.TimeoutExpired("x", 3)]):
            with patch.object(sampler, "_gpu_query", side_effect=values):
                data = self.collector().sample(["20"])
                self.assertIsNone(data["gpus"])
                self.assertEqual(data["steps"]["20"]["memory_used"], 5 * GIB)
        with patch.object(sampler, "_gpu_query", side_effect=[[GPU1], [f"{GPU1}, [N/A], 1024, 2048"],
                                                              subprocess.TimeoutExpired("x", 3)]):
            card, = self.collector().sample([])["gpus"]
            self.assertIsNone(card["busy"])
            self.assertIsNone(card["utilization"])
            self.assertEqual(card["memory_total"], 2 * GIB)

    def test_disabled_or_mismatched_mask_cannot_query_unassigned_gpus(self):
        with patch.object(sampler, "_gpu_query", side_effect=AssertionError):
            os.environ.update(CUDA_VISIBLE_DEVICES="0")
            self.assertIsNone(self.collector().sample([])["gpus"])
            os.environ.update(CUDA_VISIBLE_DEVICES="MIG-1234", SLURM_GPUS_ON_NODE="1")
            self.assertIsNone(self.collector().sample([])["gpus"])
            os.environ.update(CUDA_VISIBLE_DEVICES="0", NVIDIA_VISIBLE_DEVICES="void")
            self.assertEqual(self.collector().sample([])["gpus"], [])
        del os.environ["NVIDIA_VISIBLE_DEVICES"]
        os.environ["CUDA_VISIBLE_DEVICES"] = GPU1[:12]
        with patch.object(sampler, "_gpu_query", side_effect=[[GPU2]]) as probe:
            self.assertIsNone(self.collector().sample([])["gpus"])
            self.assertEqual(probe.call_count, 1)

    def test_gpu_without_pid_is_busy_and_a_verified_empty_list_is_idle(self):
        os.environ.update(SLURM_JOB_GPUS="2,3", CUDA_VISIBLE_DEVICES=f"{GPU1[:12]},{GPU2[:12]}")
        data = [[GPU1, GPU2], [f"{GPU1}, 10, 2048, 8192"], [f"{GPU1}, [N/A]"],
                [f"{GPU2}, 0, 0, 8192"], []]
        with patch.object(sampler, "_gpu_query", side_effect=data):
            busy, idle = self.collector().sample(["20"])["gpus"]
            self.assertTrue(busy["busy"])
            self.assertEqual(busy["steps"], [])
            self.assertFalse(idle["busy"])
            self.assertEqual(idle["memory_used"], 0)

    def test_gpu_query_time_and_output_are_bounded(self):
        with self.assertRaises(TimeoutError):
            sampler._gpu_query(time.monotonic() - 1, "never-launched")
        with self.assertRaises(subprocess.TimeoutExpired):
            sampler._gpu_query(time.monotonic() + .2, sys.executable, "-c", "import time;time.sleep(30)")
        with self.assertRaises(ValueError):
            sampler._gpu_query(time.monotonic() + 5, sys.executable, "-c", "print('A' * 80000)")
