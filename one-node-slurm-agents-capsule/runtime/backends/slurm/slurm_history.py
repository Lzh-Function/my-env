#!/usr/bin/env python3
"""Batch runs on Slurm: submit with sbatch (or queue in a hold job), and ask whether a job has ended.

The host-side collector itself (waiting, then archiving) is core: runtime/agentrun/history.py.
"""

import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

# Core modules (sessions, common_util, ...) live in runtime/agentrun.
CORE = Path(__file__).resolve().parents[2] / "agentrun"
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

import sessions  # noqa: E402
from common_util import slurm_env, slurm_query  # noqa: E402


def query_active(job_ref):
    job, _, cluster = job_ref.partition(";")
    if not re.fullmatch(r"[0-9]+", job) or (cluster and not re.fullmatch(r"[A-Za-z0-9_.-]+", cluster)):
        raise ValueError("Invalid Slurm job ID")
    args = ["squeue", "--noheader", "--jobs", job, "--states=all", "--format=%i|%T"]
    if cluster:
        args += ["--clusters", cluster]
    env = slurm_env()
    result = slurm_query(args, env=env)
    if result.returncode:
        # Some Slurm versions reject an ID once it leaves squeue. Accounting
        # may still confirm completion; a failed query alone is never enough.
        if shutil.which("sacct"):
            accounting = ["sacct", "--noheader", "--parsable2", "--jobs", job, "--format=JobIDRaw,State"]
            if cluster:
                accounting += ["--clusters", cluster]
            result2 = slurm_query(accounting, env=env)
            terminal = {"COMPLETED", "FAILED", "CANCELLED", "TIMEOUT", "OUT_OF_MEMORY",
                        "NODE_FAIL", "BOOT_FAIL", "DEADLINE", "PREEMPTED", "REVOKED"}
            if result2.returncode == 0:
                for line in result2.stdout.splitlines():
                    fields = line.split("|")
                    if len(fields) >= 2 and fields[0] == job and fields[1].strip() and fields[1].split()[0].rstrip("+") in terminal:
                        return False
        raise RuntimeError("squeue failed; job completion has not been established")
    lines = result.stdout.strip().splitlines()
    completed = {"COMPLETED", "FAILED", "CANCELLED", "TIMEOUT", "OUT_OF_MEMORY",
                 "NODE_FAIL", "BOOT_FAIL", "DEADLINE", "PREEMPTED", "REVOKED"}
    # --states=all keeps suspended jobs visible. Retained terminal records do
    # not require waiting for MinJobAge or a working accounting database.
    return any(not (line.split("|", 1)[0] == job and "|" in line
                    and line.split("|", 1)[1].strip().rstrip("+") in completed)
               for line in lines)


def submit(run, hold=None):
    """Keep sbatch asynchronous and detach only the host-side history collector.

    With a hold job, the run is queued in it instead (the hold job starts it as a step).
    """
    if not shutil.which("squeue"):
        raise ValueError("squeue is required for host-side batch history collection")
    import history

    data = sessions.manifest(run)
    control = history.control_path(run.parent, data["run_id"])
    if hold:
        import hold as hold_job  # only needed with a hold job

        hold_job.enqueue(hold, run)
        info = {"run_id": data["run_id"], "job_ref": hold, "hold": True, "origin_host": socket.gethostname(),
                "submitted_at": time.time(), "status": "watching"}
        history.start_collector(run, data, control, info)
        return
    try:
        result = slurm_query(["sbatch", "--parsable", "--nodes=1", "--ntasks=1", str(run / "submit.sbatch")], timeout=30)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("sbatch timed out; check the queue before retrying submission") from error
    if result.stderr:
        print(result.stderr, file=sys.stderr, end="")
    if result.returncode:
        raise RuntimeError(f"sbatch failed (exit {result.returncode})")
    job_ref = result.stdout.strip()
    if not re.fullmatch(r"[0-9]+(?:;[A-Za-z0-9_.-]+)?", job_ref):
        raise ValueError("sbatch returned an unexpected job ID; check the queue before retrying")
    info = {"run_id": data["run_id"], "job_ref": job_ref, "origin_host": socket.gethostname(),
            "submitted_at": time.time(), "status": "watching"}
    print(f"バッチジョブを投入しました: job {job_ref.split(';', 1)[0]}")
    history.start_collector(run, data, control, info)
