"""GPU selection must work without access to a real GPU in developer and CI runs."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime/agentrun"))
import task_gpu
from agent_cli import NO_GPU_ENV


class Selection(unittest.TestCase):
    def setUp(self):
        self.first, self.second = ("GPU-" + str(uuid.uuid4()) for _ in range(2))
        self.mask = dict(CUDA_VISIBLE_DEVICES="2,0", NVIDIA_VISIBLE_DEVICES="all", AGENTRUN_GPU_COUNT="2")
        self.enterContext(patch.dict(os.environ, self.mask))

    def test_no_device_no_calls(self):
        with patch.object(task_gpu, "query", side_effect=AssertionError):
            for field, value in (("CUDA_VISIBLE_DEVICES", ""), ("CUDA_VISIBLE_DEVICES", "-1"),
                                 ("NVIDIA_VISIBLE_DEVICES", "void"), ("AGENTRUN_GPU_COUNT", "0")):
                with patch.dict(os.environ, {field: value}), task_gpu.assign(dict(NO_GPU_ENV), True) as status:
                    self.assertEqual(status, "not_allocated")
            with task_gpu.assign(dict(NO_GPU_ENV), False) as status:
                self.assertEqual(status, "disabled")

    def test_selection_uses_permitted_uuids_and_falls_back_on_bad_data(self):
        visible = [self.first, self.second]
        first, second = [f"{self.first}, 10, 24000"], [f"{self.second}, 5, 12000"]
        full = [f"{self.first}, 24000, 24000"]
        for replies, expected in (
            ([visible, first, [], second, []], self.first),
            ([visible, first, [self.first, self.first], second, []], self.second),
            ([visible, full, [], second, []], self.second),
            ([visible, full, [], second, [self.second]], "busy"),
            ([visible, [f"{self.first}, 25000, 24000"]], "unverified"),
            ([visible, first, [self.first], second, [self.second]], "busy"),
            ([visible, first, ["unexpected"]], "unverified"),
            ([[self.first] * 2], "unverified"),
            ([visible + ["other"]], "unverified"),
            ([visible, first, [], []], "unverified"),
            ([visible, second], "unverified"),
            ([visible, ["GPU-unknown, 10, 12000"]], "unverified"),
            ([visible, [f"{self.first}, [N/A], 100"]], "unverified"),
            ([visible, subprocess.TimeoutExpired("nvidia-smi", 5)], "unverified"),
            ([FileNotFoundError()], "unverified"),
        ):
            env = dict(NO_GPU_ENV)
            with self.subTest(expected=expected), patch.object(task_gpu, "query", side_effect=replies), \
                    task_gpu.assign(env, True) as status:
                if expected in visible:
                    self.assertEqual(status, "available")
                    self.assertEqual(env["CUDA_VISIBLE_DEVICES"], expected)
                    self.assertEqual(env["NVIDIA_VISIBLE_DEVICES"], expected)
                else:
                    self.assertEqual((status, env), (expected, NO_GPU_ENV))
                self.assertEqual(os.environ["CUDA_VISIBLE_DEVICES"], "2,0")

    def test_restricted_mask_and_overall_query_deadline(self):
        with patch.dict(os.environ, CUDA_VISIBLE_DEVICES="0"), \
                patch.object(task_gpu, "query", return_value=[self.first, self.second]) as probe, \
                task_gpu.assign(dict(NO_GPU_ENV), True) as status:
            self.assertEqual(status, "unverified")
            probe.assert_called_once()
        with patch.object(task_gpu, "time") as timer, patch.object(task_gpu, "query", return_value=[self.first]):
            timer.monotonic.side_effect = [0, 6]
            with task_gpu.assign(dict(NO_GPU_ENV), True) as status:
                self.assertEqual(status, "unverified")

    def test_unavailable_reservation_falls_back_without_claiming_a_gpu(self):
        env = dict(NO_GPU_ENV)
        with patch.object(task_gpu, "candidates", return_value=[self.first]), \
                patch.object(task_gpu.socket, "socket", side_effect=PermissionError), \
                task_gpu.assign(env, True) as status:
            self.assertEqual((status, env), ("unverified", NO_GPU_ENV))

    def test_overlapping_assignments_release_on_exception(self):
        with patch.object(task_gpu, "candidates", return_value=[self.first, self.second]):
            one, two = {}, {}
            with self.assertRaises(RuntimeError), task_gpu.assign(one, True), task_gpu.assign(two, True):
                self.assertEqual(one["CUDA_VISIBLE_DEVICES"], self.first)
                self.assertEqual(two["CUDA_VISIBLE_DEVICES"], self.second)
                with task_gpu.assign({}, True) as status:
                    self.assertEqual(status, "busy")
                raise RuntimeError
            with task_gpu.assign({}, True) as status:
                self.assertEqual(status, "available")

    @unittest.skipUnless(shutil.which("cc"), "C compiler needed for the fake CUDA driver")
    def test_real_probe_subprocess_with_reordered_step_mask_and_parent_training(self):
        with tempfile.TemporaryDirectory() as folder:
            code = """
            #include <stdlib.h>
            #include <string.h>
            int cuInit(int flags) {return strcmp(getenv("CUDA_VISIBLE_DEVICES"), "2,0");}
            int cuDeviceGetCount(int *count) {*count=2; return 0;}
            int cuDeviceGet(int *device, int index) {*device=index; return 0;}
            int cuDeviceGetUuid_v2(void *uuid, int index) {memset(uuid, index ? 1 : 2, 16); return 0;}
            """
            subprocess.run(["cc", "-shared", "-fPIC", "-x", "c", "-", "-o", "libcuda.so.1"],
                           input=code, cwd=folder, check=True, text=True, timeout=10)
            free, busy = ("GPU-" + str(uuid.UUID(bytes=bytes([i]) * 16)) for i in (1, 2))
            smi = Path(folder) / "nvidia-smi"
            smi.write_text(f"""#!/bin/sh
case "$1 $2" in
    "--id={busy} --query-gpu=uuid,memory.used,memory.total") echo '{busy}, 500, 32000' ;;
    "--id={free} --query-gpu=uuid,memory.used,memory.total") echo '{free}, 10, 16000' ;;
    "--id={busy} --query-compute-apps=gpu_uuid") echo '{busy}' ;;
    "--id={free} --query-compute-apps=gpu_uuid") exit 0 ;;
    *) exit 1 ;;
esac
""")
            smi.chmod(0o755)
            env = dict(NO_GPU_ENV)
            with patch.dict(os.environ, PATH=folder + ":" + os.environ["PATH"], LD_LIBRARY_PATH=folder), \
                    task_gpu.assign(env, True) as status:
                self.assertEqual(status, "available")
                self.assertEqual(env["CUDA_VISIBLE_DEVICES"], free)
                self.assertNotIn("LD_LIBRARY_PATH", env)
