"""Read-only resource sampling for a hold job. No polling of Slurm or other users' jobs.

Call from the compute node outside the capsules. Sizes are bytes, CPU usage is the
mean number of cores over the sampling interval, and missing readings are None.
"""

import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath

MIB = 1024 ** 2
GPU_TIMEOUT = 3
STEP = re.compile(r"[0-9]{1,10}")


def _read(path):
    try:
        with path.open("r", encoding="ascii", errors="replace") as stream:
            return stream.read(65536)
    except OSError:
        return ""


def _number(value):
    return int(value) if re.fullmatch(r"[0-9]{1,20}", value or "") else None


def _fields(path):
    result = {}
    for line in _read(path).splitlines():
        parts = line.split()
        if len(parts) >= 2:
            value = _number(parts[1])
            if value is not None:
                result[parts[0].rstrip(":")] = value
    return result


def _psi(path):
    match = re.search(r"^full avg10=([0-9]{1,3}(?:\.[0-9]+)?)\s", _read(path), re.MULTILINE)
    if match and float(match[1]) <= 100:
        return float(match[1])
    return None


def _group(process):
    for line in _read(process / "cgroup").splitlines():
        if line.startswith("0::/"):
            path = PurePosixPath(line[4:])
            if not path.is_absolute() and ".." not in path.parts:
                return path
    return None


def _job_group(proc, root):
    # Derive the subtree from the dispatcher's own batch step. Slurm 26.05
    # also uses SLUIDs, so the job's directory need not contain its numeric ID.
    group = _group(proc / "self")
    job = os.environ.get("SLURM_JOB_ID", "")
    if not group or not STEP.fullmatch(job):
        return None
    for step in (group, *group.parents):
        if re.fullmatch(r"step_(batch|[0-9]+)", step.name):
            parent = step.parent
            if parent.name == "job_" + job or re.fullmatch(r"s[0-9A-Z]{13}", parent.name):
                candidate = root / parent
                try:
                    if candidate.is_dir() and candidate.resolve() == candidate:
                        return candidate
                except (OSError, RuntimeError):
                    return None
    return None


def _headroom(cap, used, stats):
    # Clean, inactive file cache is usually reclaimable. Do not count dirty,
    # writeback or anonymous pages as headroom for a new workload.
    cache = stats.get("inactive_file", 0) - stats.get("file_dirty", 0) - stats.get("file_writeback", 0)
    # memory.stat counters can briefly lag memory.current after a large
    # deallocation. Never credit a cache larger than the non-anonymous charge.
    cache = min(cache, used - stats.get("anon", 0) - stats.get("shmem", 0))
    return max(0, cap - used + max(0, cache))


def _step_memory(group):
    # memory.stat may briefly retain charges for a process that just exited.
    # Do not let those stale bytes offset another outstanding reservation.
    anon = _fields(group / "memory.stat").get("anon")
    used = _number(_read(group / "memory.current").strip())
    return used, min(anon, used) if anon is not None and used is not None else anon


def _gpu_query(deadline, *args):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("GPU sampling budget exhausted")
    with tempfile.TemporaryFile() as output:
        subprocess.run(args, cwd="/", stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                       timeout=left, check=True)
        output.seek(0)
        raw = output.read(65537)
    if len(raw) > 65536:
        raise ValueError("GPU query exceeded its output limit")
    return raw.decode("ascii").splitlines()


class Sampler:
    def __init__(self, proc=Path("/proc"), cgroup=Path("/sys/fs/cgroup")):
        self.proc = Path(proc)
        self.root = Path(cgroup).resolve()
        self.job = _job_group(self.proc, self.root)
        self.previous = {}
        self.devices = None

    def _step_groups(self, step_ids):
        for step in step_ids:
            if not isinstance(step, str) or not STEP.fullmatch(step):
                continue
            group = self.job / ("step_" + step) if self.job else None
            try:
                if group and group.is_symlink():
                    group = None
            except OSError:
                group = None
            yield step, group

    def memory(self, step_ids=()):
        """Check pressure and optional reservation baselines without waiting on GPUs."""
        info = _fields(self.proc / "meminfo")
        total = info.get("MemTotal", 0) * 1024
        available = info["MemAvailable"] * 1024 if "MemAvailable" in info else None
        limits = [total] if total else []
        free = [available] if available is not None else []
        pressure = [_psi(self.proc / "pressure/memory")]
        unmeasured = False

        def account(cap, current, stats):
            nonlocal unmeasured
            limits.append(cap)
            if current is not None:
                free.append(_headroom(cap, current, stats))
            elif not total or cap < total:
                # An unreadable, tighter limit may be exhausted. Node-wide
                # MemAvailable is not evidence of room inside that cgroup.
                unmeasured = True

        used = anon = None
        stats = {}
        if self.job:
            used = _number(_read(self.job / "memory.current").strip())
            stats = _fields(self.job / "memory.stat")
            anon = stats.get("anon")
            pressure.append(_psi(self.job / "memory.pressure"))
        configured = _number(os.environ.get("SLURM_MEM_PER_NODE"))
        if configured:
            account(configured * MIB, used, stats)
        # A tighter ceiling can be set on a shared ancestor, including the
        # mount root if slurmd is itself running in a container.
        group = self.job or self.root
        while True:
            cap = _number(_read(group / "memory.max").strip())
            if cap is not None:
                if group == self.job:
                    account(cap, used, stats)
                else:
                    account(cap, _number(_read(group / "memory.current").strip()), _fields(group / "memory.stat"))
                    pressure.append(_psi(group / "memory.pressure"))
            if group == self.root:
                break
            group = group.parent
        if used is None and total and available is not None and min(limits) == total:
            used = max(0, total - available)
        available = min(free + limits) if free else None
        # An observed shortage still matters if a tighter limit is unreadable.
        # This ceiling can rule out a launch but cannot prove that one fits.
        upper_bound = None
        if unmeasured and available:
            upper_bound, available = available, None
        result = {"memory_total": min(limits, default=None), "memory_used": used, "memory_anon": anon,
                  "memory_available": available, "memory_available_upper_bound": upper_bound,
                  "memory_psi": max((p for p in pressure if p is not None), default=None)}
        anon_by_step = {step: _step_memory(group)[1] if group else None
                        for step, group in self._step_groups(step_ids)}
        if anon_by_step:
            result["anon_by_step"] = anon_by_step
        return result

    def _cores(self, group, now, readings):
        if group:
            value = _fields(group / "cpu.stat").get("usage_usec")
            if value is None:
                return None
            seconds = value / 1e6
        else:
            # Node-wide fallback. Linux's aggregate counters include idle and
            # iowait, and already include guest time in user/nice.
            fields = _read(self.proc / "stat").partition("\n")[0].split()
            if len(fields) < 9 or fields[0] != "cpu" or any(_number(x) is None for x in fields[1:9]):
                return None
            seconds = sum(map(int, fields[1:4] + fields[6:9])) / os.sysconf("SC_CLK_TCK")
        readings[group] = now, seconds
        if group in self.previous:
            then, before = self.previous[group]
            if now > then and seconds >= before:
                return round((seconds - before) / (now - then), 2)
        return None

    def sample(self, step_ids):
        sample = self.memory()
        now, readings = time.monotonic(), {}
        sample["cpu_total"] = (_number(os.environ.get("SLURM_CPUS_ON_NODE"))
                               or _number(os.environ.get("SLURM_CPUS_PER_TASK")) or os.cpu_count())
        sample["cpu_cores"] = self._cores(self.job, now, readings)
        if self.job and self.job not in readings:
            sample["cpu_cores"] = self._cores(None, now, readings)
        steps = {}
        for step, group in self._step_groups(step_ids):
            row = {"cpu_cores": None, "memory_used": None, "memory_anon": None}
            if group:
                row["cpu_cores"] = self._cores(group, now, readings)
                row["memory_used"], row["memory_anon"] = _step_memory(group)
            steps[step] = row
        self.previous = readings
        sample.update(steps=steps, gpus=self._gpus(steps))
        return sample

    def _devices(self, deadline):
        if self.devices is not None:
            return self.devices
        mask = os.environ.get("CUDA_VISIBLE_DEVICES", "")
        count = _number(os.environ.get("SLURM_GPUS_ON_NODE", os.environ.get("SLURM_GPUS")))
        if count is None and os.environ.get("SLURM_JOB_GPUS"):
            count = len(os.environ["SLURM_JOB_GPUS"].split(","))
        if not mask and count:
            return None
        if (mask in ("", "-1", "NoDevFiles") or count == 0
                or os.environ.get("NVIDIA_VISIBLE_DEVICES") in ("", "none", "void")):
            return []
        allowed = mask.split(",")
        if count is None or not all(re.fullmatch(r"([0-9]+|GPU-[0-9a-f-]+)", d, re.IGNORECASE) for d in allowed):
            return None
        # Resolve ordinals inside the allocation. Never use them as nvidia-smi
        # indices: a device cgroup can renumber them. Cache only verified UUIDs.
        import task_gpu
        devices = _gpu_query(deadline, sys.executable, "-I", str(Path(task_gpu.__file__).resolve()))
        if (not devices or len(devices) > min(count, len(allowed)) or len(set(devices)) != len(devices)
                or not all(task_gpu.UUID.fullmatch(d) for d in devices)
                or any(not d.isdigit() and not key.lower().startswith(d.lower()) for d, key in zip(allowed, devices))):
            return None
        self.devices = devices
        return devices

    def _owner(self, pid, steps):
        if self.job:
            group = _group(self.proc / pid)
            if group:
                try:
                    name = group.relative_to(self.job.relative_to(self.root)).parts[0]
                except (ValueError, IndexError):
                    return None
                if name.startswith("step_") and name[5:] in steps:
                    return name[5:]
        return None

    def _gpus(self, steps):
        deadline = time.monotonic() + GPU_TIMEOUT
        try:
            devices = self._devices(deadline)
        except (ImportError, OSError, subprocess.SubprocessError, ValueError):
            return None
        if devices is None:
            return None

        def query(device, fields):
            return _gpu_query(deadline, "nvidia-smi", "--id=" + device, fields, "--format=csv,noheader,nounits")

        result = []
        for key in devices:
            card = {"uuid": key, "utilization": None, "memory_used": None, "memory_total": None,
                    "busy": None, "steps": []}
            result.append(card)
            try:
                line, = query(key, "--query-gpu=uuid,utilization.gpu,memory.used,memory.total")
                ident, load, used, total = (field.strip() for field in line.split(","))
                if ident != key:
                    continue
                load, used, total = _number(load), _number(used), _number(total)
                if load is not None and load <= 100:
                    card["utilization"] = load
                if total and used is not None and used <= total:
                    card.update(memory_used=used * MIB, memory_total=total * MIB)
                owners = set()
                processes = query(key, "--query-compute-apps=gpu_uuid,pid")
                for line in processes:
                    ident, pid = (field.strip() for field in line.split(","))
                    if ident != key:
                        raise ValueError("Malformed process data")
                    owner = self._owner(pid, steps) if STEP.fullmatch(pid) else None
                    if owner:
                        owners.add(owner)
                card.update(busy=bool(processes), steps=sorted(owners))
            except (OSError, subprocess.SubprocessError, ValueError):
                continue  # Keep CPU and memory data even if a GPU goes offline.
        return result
