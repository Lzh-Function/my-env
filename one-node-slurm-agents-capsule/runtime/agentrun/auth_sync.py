#!/usr/bin/env python3
"""Copy freshly imported credentials into the HOMEs of runs that are still running.

A run stages credentials only when it starts, so a later login or import would otherwise
need a resume. Runs are found from the launch registry, from the running jobs' working
directories and from explicit paths; only runs whose Slurm job is running are updated.
A credential the session's CLI refreshed after it was last delivered is left as it is.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys

from agent_cli import CREDENTIALS
from common_util import JOB_ID, live, registry, squeue_running, unique_runs
import safe_files
import sessions

WORKER, REVIEWER, DELEGATE = "worker HOME", "reviewer HOME", "delegate HOME"
# The HOMEs inside the worker's that hold a copy of its credentials: cross-review's reviewers and the
# delegates (agent-delegate), one per agent.
PEER_HOMES = ((REVIEWER, ".reviewer"), (DELEGATE, ".delegate"))
MAX_CREDENTIAL = 1024 * 1024


def entry(run):
    return hashlib.sha256(str(Path(run).resolve()).encode()).hexdigest()[:16]


def delivered_dir(store):
    """What was last put into each registered run's HOMEs (sha256 per file), kept outside the run:
    a CLI that refreshed its token in the session has a file that differs from it."""
    return Path(store).parent / "auth-delivered"


def read_delivered(store, run):
    try:
        value = json.loads((delivered_dir(store) / (entry(run) + ".json")).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def write_delivered(store, run, value):
    directory = delivered_dir(store)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    safe_files.write(directory / (entry(run) + ".json"), json.dumps(value, indent=2) + "\n", directory)


def digest(raw):
    return None if raw is None else hashlib.sha256(raw).hexdigest()


def current(run, home, relative):
    """The bytes of a credential in a run HOME (None when absent); links are never followed."""
    try:
        return safe_files.read(home / relative, run, limit=MAX_CREDENTIAL)
    except FileNotFoundError:
        return None


def register(store, run):
    # The launcher records each run that received credentials; stale entries are pruned on sync.
    directory = registry(store)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    run = Path(run).resolve()
    link = directory / entry(run)
    link.unlink(missing_ok=True)
    link.symlink_to(run, target_is_directory=True)
    # Registered right after the credentials were staged: what the run starts with.
    staged = {}
    for files in CREDENTIALS.values():
        for relative in files:
            try:
                raw = current(run, run / "home", Path(relative))
            except (OSError, ValueError):
                raw = None
            if raw is not None:
                staged[relative] = digest(raw)
    write_delivered(store, run, {WORKER: staged})


def running_jobs():
    """Return {job: working directory} for running jobs, or None when Slurm is unavailable."""
    try:
        output = squeue_running("%A|%Z")
    except (RuntimeError, OSError) as error:
        print(f"[WARN] 実行中のジョブを確認できません（{error}）。--run で指定した run だけを更新します", file=sys.stderr)
        return None
    jobs = {}
    for line in output.splitlines():
        job, _, workdir = line.strip().partition("|")
        if JOB_ID.fullmatch(job):
            jobs[job] = workdir
    return jobs


def job_of(run):
    try:
        return (run / "live/slurm_job_id.txt").read_text().strip()
    except OSError:
        return ""


def candidates(store, jobs, scan):
    found = []
    directory = registry(store)
    if directory.is_dir():
        for link in directory.iterdir():
            run = Path(os.path.realpath(link))
            if link.is_symlink() and live(run):
                found.append(run)
            else:
                link.unlink(missing_ok=True)
                (delivered_dir(store) / (link.name + ".json")).unlink(missing_ok=True)
    roots = [Path(path) for path in scan] + [Path(path) for path in (jobs or {}).values() if path]
    for root in roots:
        found.extend(sessions.runs(root / ".agent-runs"))
    return [run for run in unique_runs(found) if live(run) and jobs is not None and job_of(run) in jobs]


def write(run, home, relative, raw):
    """Put raw at home/relative; False when it is there already. The run HOME is writable from the
    capsule: every folder below the run is created and opened without following links, and the file is
    replaced through a fresh temporary name, so a link the session left cannot send the write elsewhere."""
    target = home / relative
    try:
        if current(run, home, relative) == raw:
            return False
    except (OSError, ValueError):
        pass  # not a regular file (a link, a folder...): replaced below, or refused by safe_files
    try:
        safe_files.write(target, raw, run, mode=0o600)
    except safe_files.UnsafePath as error:
        raise ValueError(f"refusing a redirected credential path: {target} ({error})") from None
    return True


def sync(store, agent, run, notes=None):
    """Give the run the store's credentials, except where its CLI refreshed them since they were
    last delivered: that refreshed token is newer than the store's (an import --all would
    otherwise bring back a refresh token the provider has already replaced)."""
    home = run / "home"
    homes = [(WORKER, home)]
    for label, folder in PEER_HOMES:
        peer = home / folder / agent
        if peer.is_dir() and safe_files.no_links(peer, run):
            homes.append((label, peer))
    delivered = read_delivered(store, run)
    # What each HOME had before this sync: the loop records the new digests in delivered, and a
    # reviewer or delegate HOME (no record of its own at first) is compared with the worker's old one.
    base = {label: dict(values) for label, values in (delivered or {}).items() if isinstance(values, dict)}
    updated = []
    for relative in CREDENTIALS[agent]:
        source = Path(store) / agent / relative
        if not source.is_file():
            continue
        raw = source.read_bytes()
        for label, target in homes:
            if delivered is not None:
                # A reviewer or delegate HOME starts as a copy of the worker's: the same starting point.
                given = base.get(label, {}).get(relative, base.get(WORKER, {}).get(relative))
                try:
                    now = current(run, target, Path(relative))
                except (OSError, ValueError):
                    now = None  # not a regular file: write() decides
                if now is not None and now != raw and digest(now) != given:
                    if digest(raw) != given and notes is not None:
                        notes.append(f"{label} の {relative}（起動後にセッションが認証を更新済みのため、上書きしません。"
                                     "新しい認証で続けるには、そのセッションを終えてから resume してください）")
                    continue
            if write(run, target, Path(relative), raw) and label not in updated:
                updated.append(label)
            if delivered is not None:
                delivered.setdefault(label, {})[relative] = digest(raw)
    if delivered is not None:
        write_delivered(store, run, delivered)
    return updated


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    reg = sub.add_parser("register")
    reg.add_argument("--store", required=True)
    reg.add_argument("run")
    push = sub.add_parser("sync")
    push.add_argument("--store", required=True)
    push.add_argument("--agent", action="append", required=True, choices=sorted(CREDENTIALS))
    push.add_argument("--scan", action="append", default=[])
    push.add_argument("--run", action="append", default=[])
    args = parser.parse_args()
    if args.action == "register":
        register(args.store, args.run)
        return 0
    jobs = running_jobs()
    runs = candidates(args.store, jobs, args.scan)
    for path in args.run:
        run = Path(path).resolve()
        if not live(run):
            print(f"[SKIP] 実行中のセッションではありません: {run}", file=sys.stderr)
        elif run not in runs:
            runs.append(run)
    if not runs:
        print("[auth sync] 更新する実行中のセッションはありません")
    rc = 0
    for run in runs:
        for agent in args.agent:
            notes = []
            try:
                updated = sync(args.store, agent, run, notes)
            except (OSError, ValueError) as error:
                print(f"[FAIL] {agent} -> {run}: {error}", file=sys.stderr)
                rc = 1
                continue
            if updated:
                print(f"[SYNCED] {agent} -> {run} ({', '.join(updated)})")
            for note in notes:
                print(f"[KEPT] {agent} -> {run}: {note}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
