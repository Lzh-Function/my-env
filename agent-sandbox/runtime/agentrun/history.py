#!/usr/bin/env python3
"""Archive conversations on the launcher host, including detached batch jobs.

The Slurm backend's part (sbatch, and asking squeue/sacct whether a job ended) lives in
runtime/backends/slurm/slurm_history.py; the local backend archives its batch runs itself.
"""

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time

import sessions
from common_util import local_state, slurm_query  # noqa: F401 - slurm_query: a bounded subprocess helper (tests use it here)
from history_export import archive_key, atomic_text, export_run, history_root, json_text, run_file, write_status

# How long the collector keeps asking a queue that cannot answer (squeue fails, and sacct cannot
# confirm the end either) before it gives up and records the failure. A run whose completion
# marker is there is saved at once instead.
QUERY_FAILURE_LIMIT = 6 * 3600


def archive(run):
    data = sessions.manifest(run)
    return export_run(run, data, sessions.state_dir(run, data))


def control_path(parent, run_id):
    if not sessions.NATIVE_ID.fullmatch(run_id):
        raise ValueError("Invalid run ID for history collection")
    directory = history_root() / "jobs"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory / (archive_key(parent, run_id) + ".json")


def find_run(parent, run_id):
    # Batch completion can append a title to the directory name.
    return sessions.resolve(parent, run_id)


def slurm_side():
    """The Slurm backend's half of batch collection (submitting, asking the queue)."""
    import backend
    return backend.module("slurm", "slurm_history")


def query_active(job_ref):
    return slurm_side().query_active(job_ref)


def watch(parent, run_id, poll_interval=5):
    control = control_path(parent, run_id)
    info = json.loads(control.read_text())
    if info["origin_host"] != socket.gethostname():
        raise ValueError("Run the history collector on its original submission host: " + info["origin_host"])
    if info.get("status") == "archived":
        return
    # Serialize collectors without holding a SQLite transaction while waiting.
    with control.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        empty_queries = 0
        failing_since = None
        run = None
        while info.get("backend") == "local":
            # A local batch run archives itself when it ends; this only covers a runner that died.
            run = find_run(parent, run_id)
            if local_state(run) != "running":
                break
            time.sleep(poll_interval)
        while info.get("backend") != "local":
            try:
                active = query_active(info["job_ref"])
                empty_queries = 0 if active else empty_queries + 1
                run = find_run(parent, run_id)
                finished = (run / "live/session_finished.txt").is_file()
                # Two absent queue entries protect against transient registration
                # delays. A completion marker also confirms wrapper cleanup ran.
                if not active and (empty_queries >= 2 or finished):
                    break
                # A run in a hold job ends with its step; the hold job keeps running.
                if info.get("hold") and finished:
                    break
                failing_since = None
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
                empty_queries = 0
                print(str(error), file=sys.stderr, flush=True)
                # The queue cannot say (a job gone from squeue where sacct is not available, after a
                # restart of this host): the clean-up's completion marker is enough to save it.
                try:
                    run = find_run(parent, run_id)
                except (OSError, ValueError):
                    run = None
                if run is not None and (run / "live/session_finished.txt").is_file():
                    print("ジョブの状態を問い合わせられませんが、セッションの終了の記録があるので保存します。",
                          file=sys.stderr, flush=True)
                    break
                failing_since = failing_since or time.monotonic()
                if time.monotonic() - failing_since >= QUERY_FAILURE_LIMIT:
                    message = (f"ジョブの状態を {QUERY_FAILURE_LIMIT // 3600} 時間問い合わせられず、終了も確かめられないので"
                               f"回収をやめました。終わっていれば agentrun history {run_id} で保存できます（最後の誤り: {error}）")
                    info.update(status="failed", error=message)
                    atomic_text(control, json_text(info) + "\n")
                    if run is not None:
                        write_status(run, {"status": "failed", "archive_host": socket.gethostname(), "error": message})
                    raise RuntimeError(message) from error
            time.sleep(poll_interval)
        remove_left_home(run)
        try:
            status = archive(run)
        except Exception as error:
            info.update(status="failed", error=str(error))
            atomic_text(control, json_text(info) + "\n")
            write_status(run, {"status": "failed", "archive_host": socket.gethostname(), "error": str(error)})
            raise
        info.pop("error", None)
        info.update(status="archived", archive=status)
        atomic_text(control, json_text(info) + "\n")


def remove_left_home(run):
    """A job that ended without its own clean-up (cancelled while it waited, a node failure, a killed
    runner) leaves the credentials copied into RUN/home on the shared disk: remove them, keeping the
    CLI settings first as the clean-up does. A run that finished normally has no home left."""
    if run is None or (run / "live/session_finished.txt").is_file():
        return
    home = run / "home"
    if home.is_symlink():
        home.unlink()
        return
    if not home.is_dir():
        return
    subprocess.run([sys.executable, str(Path(__file__).resolve().parent / "run_settings.py"), "capture", str(run)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False)
    shutil.rmtree(home, ignore_errors=True)
    if not home.exists():
        print("ジョブが後始末をせずに終わったので、認証ファイルの入った一時 home を消しました。", file=sys.stderr, flush=True)


def submit(run, hold=None):
    """Submit a prepared batch run with Slurm and detach the host-side collector (Slurm backend)."""
    return slurm_side().submit(run, hold)


def start_collector(run, data, control, info):
    job_ref = info["job_ref"]
    atomic_text(control, json_text(info) + "\n")
    with control.with_suffix(".log").open("a") as log:
        try:
            # Resolve relative configuration once, before detaching the collector.
            child_env = dict(os.environ, AGENTRUN_HISTORY_DIR=str(history_root()))
            child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "watch",
                                      str(run.parent), data["run_id"]],
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                     start_new_session=True, close_fds=True, env=child_env)
        except OSError as error:
            info.update(status="collector_start_failed", error=str(error))
            atomic_text(control, json_text(info) + "\n")
            raise RuntimeError(f"Job {job_ref} was submitted, but its history collector could not start; "
                               f"run agentrun history --watch {run}") from error
    print(f"会話履歴の回収プロセスを起動しました: pid={child.pid}、状態ファイル={control}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("export", "submit", "watch", "collect", "failure"))
    parser.add_argument("path", type=Path)
    parser.add_argument("run_id", nargs="?")
    parser.add_argument("--hold", help="queue the batch run in this hold job instead of submitting a new job")
    args = parser.parse_args()
    os.umask(0o077)
    path = args.path.resolve()
    if args.action == "failure":
        write_status(path, {"status": "failed", "archive_host": socket.gethostname(),
                            "error": args.run_id or "Conversation export failed"})
    elif args.action == "watch":
        if not args.run_id:
            raise ValueError("watch requires the original run ID")
        watch(path, args.run_id)
    elif args.action == "submit":
        submit(path, args.hold)
    elif args.action == "collect":
        data = sessions.manifest(path)
        control = control_path(path.parent, data["run_id"])
        if not control.is_file() and (path / "live/local_job.json").is_file():
            atomic_text(control, json_text({"run_id": data["run_id"], "job_ref": "local", "backend": "local",
                                            "origin_host": socket.gethostname(), "status": "watching"}) + "\n")
        if not control.is_file():
            # live/ is the agent's to write: read without following links (the IDs are checked below).
            hold = (run_file(path, "live/hold_job.txt", 4096) or "").strip()
            job_ref = (run_file(path, "live/slurm_job_id.txt", 4096) or "").strip() or hold
            if not re.fullmatch(r"[0-9]+", job_ref):
                raise ValueError("No submitted Slurm job ID is available for this run")
            record = {"run_id": data["run_id"], "job_ref": job_ref,
                      "origin_host": socket.gethostname(), "status": "watching"}
            if hold:
                record["hold"] = True
            atomic_text(control, json_text(record) + "\n")
        watch(path.parent, data["run_id"])
    else:
        try:
            print(json_text(archive(path)))
        except Exception as error:
            write_status(path, {"status": "failed", "archive_host": socket.gethostname(), "error": str(error)})
            raise


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error) as error:
        print("history: " + str(error), file=sys.stderr)
        sys.exit(2)
