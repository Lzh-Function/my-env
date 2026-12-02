#!/usr/bin/env python3
"""Small pieces several host-side helpers share: bounded queries, the launch registry and file writes.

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
    """The user's running Slurm jobs (moved to the Slurm backend's slurm_util; kept for importers)."""
    import backend
    return backend.module("slurm", "slurm_util").squeue_running(fields)


def running_steps():
    """job.step IDs of the user's running Slurm steps, from the Slurm backend (slurm_util.running_steps).

    LookupError while that backend does not provide the query: callers then fall back to the job."""
    import backend
    helper = getattr(backend.module("slurm", "slurm_util"), "running_steps", None)
    if helper is None:
        raise LookupError("Slurm backend has no running_steps")
    return helper()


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
    return (run / "home").is_dir() and not (run / "live/session_finished.txt").exists()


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


# --- runs started by the local backend (live/local_job.json) ---------------------------

LOCAL_SESSION = Path(__file__).resolve().parents[1] / "backends" / "local" / "local_session.py"


def local_state(run):
    """running, ended, unknown (another machine) or none (not started by the local backend)."""
    if not (Path(run) / "live/local_job.json").is_file():
        return "none"
    import importlib.util

    spec = importlib.util.spec_from_file_location("agentrun_local_session", LOCAL_SESSION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.state(Path(run))


def backend():
    """The backend the launcher chose for this machine (it exports AGENTRUN_BACKEND to its helpers)."""
    return os.environ.get("AGENTRUN_BACKEND") or "slurm"

