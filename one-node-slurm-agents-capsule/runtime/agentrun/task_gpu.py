"""Select one currently idle GPU for a direct writer. Never widen a Slurm device mask.

The CUDA probe runs in a short-lived process so it uses the job's CUDA numbering
without initializing a CUDA context in the long-lived delegation service.
"""
import contextlib
import ctypes
import errno
import os
import re
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

UUID = re.compile(r"GPU-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)


def cuda_devices():
    """Use CUDA's own visibility filter, even for numeric, reordered or shortened masks."""
    driver = ctypes.CDLL("libcuda.so.1")

    def check(code):
        if code:
            raise OSError("CUDA device discovery failed")

    check(driver.cuInit(0))
    count = ctypes.c_int()
    check(driver.cuDeviceGetCount(ctypes.byref(count)))
    for index in range(count.value):
        device = ctypes.c_int()
        identity = (ctypes.c_ubyte * 16)()
        check(driver.cuDeviceGet(ctypes.byref(device), index))
        # v2 distinguishes a MIG instance from its physical card. Never offer
        # the whole card when the allocation is just a partition of that card.
        check(driver.cuDeviceGetUuid_v2(ctypes.byref(identity), device))
        print("GPU-" + str(uuid.UUID(bytes=bytes(identity))))


def query(*args, timeout=5):
    return subprocess.run(args, cwd="/", stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          timeout=timeout, text=True, check=True).stdout.splitlines()


def candidates(count, ordinal=None):
    visible = query(sys.executable, "-I", str(Path(__file__).resolve()))
    if (not visible or len(visible) > count or len(visible) != len(set(visible))
            or not all(UUID.fullmatch(key) for key in visible)):
        raise ValueError("Cannot verify allocation")
    if ordinal is not None:
        if not 0 <= ordinal < len(visible):
            raise ValueError("GPU ordinal is outside this step")
        visible = [visible[ordinal]]
    # NVML indices may differ from CUDA ordinals. Query one CUDA UUID at a time,
    # with one overall deadline, without listing any device outside the step.
    deadline = time.monotonic() + 5

    def smi(key, fields):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("GPU inventory timed out")
        return query("nvidia-smi", "--id=" + key, fields, "--format=csv,noheader,nounits", timeout=remaining)

    free = {}
    for key in visible:
        line, = smi(key, "--query-gpu=uuid,memory.used,memory.total")
        identity, used, total = (value.strip() for value in line.split(","))
        used, total = int(used), int(total)
        if identity != key or total <= 0 or not 0 <= used <= total:
            raise ValueError("Cannot verify device memory")
        processes = smi(key, "--query-compute-apps=gpu_uuid")
        if any(line.strip() != key for line in processes):
            raise ValueError("Cannot verify running processes")
        if not processes and used < total:
            free[key] = total - used
    return sorted(free, key=free.get, reverse=True)


def device_count():
    size = os.environ.get("AGENTRUN_GPU_COUNT", os.environ.get("SLURM_GPUS", ""))
    mask = os.environ.get("CUDA_VISIBLE_DEVICES", "")
    if (not re.fullmatch(r"[1-9][0-9]{0,3}", size) or mask in ("", "-1")
            or os.environ.get("NVIDIA_VISIBLE_DEVICES") in ("", "void", "none")):
        return 0
    return min(int(size), len(mask.split(",")))


def lock_device(key):
    """Shared by direct writers and procwatch. The last close releases even on a crash."""
    if not UUID.fullmatch(key):
        raise ValueError("Invalid device ID")
    reservation = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        reservation.bind(f"\0agentrun-gpu-{os.getuid()}-{key}")
        return reservation
    except BaseException:
        reservation.close()
        raise


@contextlib.contextmanager
def assign(env, enabled):
    """CPU fallback for unavailable, busy or unverifiable devices. Release on every exit path."""
    if not enabled:
        yield "disabled"
        return
    count = device_count()
    if not count:
        yield "not_allocated"
        return
    try:
        devices = candidates(count)
    except (OSError, ValueError, subprocess.SubprocessError):
        yield "unverified"
        return
    for key in devices:
        try:
            reservation = lock_device(key)
        except OSError as error:
            if error.errno == errno.EADDRINUSE:
                continue
            yield "unverified"
            return
        with reservation:
            env.update(CUDA_VISIBLE_DEVICES=key, NVIDIA_VISIBLE_DEVICES=key)
            # Apptainer --nv mounts the CUDA driver here. Keep project search paths out.
            if "/.singularity.d/libs" in os.environ.get("LD_LIBRARY_PATH", "").split(":"):
                env["LD_LIBRARY_PATH"] = "/.singularity.d/libs"
            yield "available"
            return
    yield "busy"


if __name__ == "__main__":
    cuda_devices()
