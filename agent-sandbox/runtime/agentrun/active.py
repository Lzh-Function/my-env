#!/usr/bin/env python3
"""agentrun ps: the agentrun sessions that are running now.

The listing belongs to the backend: grouped by Slurm job (runtime/backends/slurm/ps.py) or the
sessions running on this machine (runtime/backends/local/ps.py). This module holds what both use.
Read-only: nothing here changes runs, jobs or the launch registry.
"""

import argparse
import stat
import sys
from pathlib import Path

import run_settings
import sessions
import backend as backends
from common_util import backend, registered_runs, unique_runs
from sessions import safe_text


def label(value):
    return " ".join(safe_text(value).split())


def candidate_runs(jobs, scan):
    """Runs from the launch registry, the given directories and each job's working directory."""
    found = registered_runs()
    for root in [*scan, *(Path(job["workdir"]) for job in jobs.values() if job.get("workdir"))]:
        found.extend(sessions.runs(root / ".agent-runs"))
    return unique_runs(run for run in found if run.is_dir())


def read(path, limit=4096):
    # live/ is writable from the container: a link there is not followed, a FIFO does not block.
    try:
        return sessions.read_bytes(path, limit)[:limit].decode("utf-8", "replace").strip()
    except OSError:
        return ""


def job_of(run):
    # A batch run queued in a hold job has no job ID of its own until the hold job starts it.
    return read(run / "live/slurm_job_id.txt") or read(run / "live/hold_job.txt")


def ago(seconds):
    if seconds < 60:
        return f"{int(seconds)}秒前"
    if seconds < 3600:
        return f"{int(seconds // 60)}分前"
    if seconds < 86400:
        return f"{int(seconds // 3600)}時間前"
    return f"{int(seconds // 86400)}日前"


def describe(run, now):
    manifest = sessions.manifest(run)
    try:
        overlap_job = run_settings.load(run).get("overlap_job", "")
    except (ValueError, OSError, UnicodeError):
        overlap_job = ""
    updates = []
    for path in (run / "live").iterdir():
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            updates.append(info.st_mtime)
    lines = read(run / "live/current_task.md", 65536).splitlines()
    task = lines[0].strip() if lines else ""
    return {
        "run": run, "agent": manifest["agent"], "mode": manifest["mode"], "repo": manifest["repo"],
        "overlap": bool(overlap_job), "updated": ago(now - max(updates)) if updates else "",
        "batch": bool(read(run / "live/hold_job.txt")), "step": read(run / "live/slurm_step_id.txt"),
        "queued": not read(run / "live/slurm_job_id.txt"),
        "task": "" if task in ("", "initialized") else task,
    }


def text(value):
    """Terminal-safe single line that keeps the column spacing (label() would collapse it)."""
    return sessions.safe_text(value).replace("\n", " ")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scan", action="append", default=[], type=Path,
                        help="also look for runs in DIR/.agent-runs (the current directory is always included)")
    options = parser.parse_args()
    return backends.module(backend(), "ps").main([Path.cwd(), *options.scan])


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RuntimeError as error:
        print("ps: " + label(str(error)), file=sys.stderr)
        sys.exit(2)
