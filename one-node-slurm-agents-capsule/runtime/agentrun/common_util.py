#!/usr/bin/env python3
"""Small pieces several host-side helpers share: Slurm queries, the launch registry and file writes.

Standard library only, so the launcher, the wizard tools and the container can all import it.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile

JOB_ID = re.compile(r"[0-9]+")
# The Slurm job name of a hold job (agentrun hold start).
HOLD_JOB_NAME = "agentrun-hold"


def slurm_query(args, *, env=None, timeout=20):
    # Descendants may inherit stdout. Files keep timeout cleanup independent
    # of their pipe lifetime, just as in the foreground Slurm monitor.
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(args, stdout=output, stderr=errors,
                                   env=env, start_new_session=True, stdin=subprocess.DEVNULL)
        try:
            process.wait(timeout=timeout)
            output.seek(0); errors.seek(0)
            raw, diagnostic = output.read(1024 * 1024 + 1), errors.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024 or len(diagnostic) > 1024 * 1024:
                raise ValueError("Slurm query output exceeds size limit")
            return subprocess.CompletedProcess(args, process.returncode,
                raw.decode("utf-8", errors="replace"), diagnostic.decode("utf-8", errors="replace"))
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass


def slurm_env(prefixes=("SQUEUE_",)):
    # Caller display filters must not hide or reshape jobs.
    env = {key: value for key, value in os.environ.items() if not key.startswith(prefixes)}
    env["LC_ALL"] = "C"
    return env


def query(args, timeout=10, prefixes=("SQUEUE_",)):
    """stdout of a Slurm command; RuntimeError (with a message for the user) when it cannot run or fails."""
    try:
        result = slurm_query(args, env=slurm_env(prefixes), timeout=timeout)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"{args[0]} に問い合わせできません: {error}") from error
    if result.returncode:
        raise RuntimeError(f"{args[0]} が失敗しました: {result.stderr.strip()[:300]}")
    return result.stdout


def squeue_running(fields):
    """squeue output for the user's running jobs, in the given --format."""
    return query(["squeue", "--noheader", "--user", str(os.getuid()), "--states=RUNNING", "--format=" + fields])


def running_steps():
    """The user's running Slurm steps, one job.step ID per line (squeue --steps, %i)."""
    return query(["squeue", "--steps", "--noheader", "--user", str(os.getuid()), "--format=%i"])


def queued_jobs():
    """The user's jobs that are waiting to start or running, one "JOBID|NAME" per line."""
    return query(["squeue", "--noheader", "--user", str(os.getuid()),
                  "--states=PENDING,CONFIGURING,RUNNING,SUSPENDED", "--format=%A|%j"])


def registry(store):
    """The launch registry: one link per run that received credentials (auth_sync register)."""
    return Path(store).parent / "active-runs"


def registered_runs():
    """Where the launch registry's links point, in link name order; the targets may be gone."""
    directory = registry(Path.home() / ".agentrun/auth")
    if not directory.is_dir():
        return []
    return [Path(os.path.realpath(link)) for link in sorted(directory.iterdir()) if link.is_symlink()]


def unique_runs(runs):
    """The runs with duplicates (by resolved path) dropped, as resolved paths in first-seen order."""
    unique = {}
    for run in runs:
        unique.setdefault(run.resolve(), None)
    return list(unique)


def live(run):
    """The session has not ended: its home is there and nothing says it finished. A launcher that
    could not remove the home says so in live/home_cleanup_failed.txt (the home is left to delete)."""
    return ((run / "home").is_dir() and not (run / "live/session_finished.txt").exists()
            and not (run / "live/home_cleanup_failed.txt").exists())


def home_left(run):
    """A home the launcher could not remove after the session ended (it holds credentials)."""
    return (run / "home").is_dir() and (run / "live/home_cleanup_failed.txt").exists()


def replace_text(path, text, temporary, mode=None, encoding="utf-8"):
    """Write text to the temporary file (chmod to mode, if given), then move it over path."""
    with open(temporary, "w", encoding=encoding) as stream:
        if mode is not None:
            os.chmod(temporary, mode)
        stream.write(text)
    os.replace(temporary, path)


def short_path(path):
    home = str(Path.home())
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path
