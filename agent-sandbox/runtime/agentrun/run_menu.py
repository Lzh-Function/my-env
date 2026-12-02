#!/usr/bin/env python3
"""Read-only run listings for the wizard's tool menu (pick a run, show its summary and logs)."""

import argparse
import json
import stat
import sys
from pathlib import Path

import sessions
from history_export import archive_key, history_root
from common_util import JOB_ID, backend, live, local_state, registered_runs, squeue_running, unique_runs

LOG_FILES = ("slurm.out", "slurm.err", "stdout.log", "stderr.log", "events.jsonl", "command_log.jsonl",
             "history_export.log")


def running_jobs():
    """Running job IDs, or None when Slurm cannot be asked (then running state is unknown)."""
    if backend() == "local":
        return set()  # no Slurm here; local runs answer for themselves (local_state)
    try:
        output = squeue_running("%A")
    except (RuntimeError, OSError):
        return None
    return {line.strip() for line in output.splitlines() if JOB_ID.fullmatch(line.strip())}


def first_line(path):
    # live/ and artifacts/ are writable from the container: no links followed, no FIFO waited on.
    try:
        lines = sessions.read_bytes(path, 65536)[:65536].decode("utf-8").strip().splitlines()
    except (OSError, UnicodeError):
        return ""
    return lines[0].strip() if lines else ""


def state(run, jobs):
    job = first_line(run / "live/slurm_job_id.txt")
    status = sessions.read_json(run / "live/status.json")
    status = status.get("status", "") if isinstance(status, dict) else ""
    local = local_state(run)  # started by the local backend
    if local == "running" and live(run):
        return "実行中（このマシン）"
    if local == "unknown" and live(run):
        return "別のマシンで起動（実行状態は不明）"
    if local != "none":
        return "終了" + (f": {status}" if status in ("success", "failed", "cancelled", "timeout") else "")
    if job and live(run):
        if jobs is None:
            return f"job {job}（実行状態は不明）"
        if job in jobs:
            return f"実行中 job {job}"
    if job or status in ("success", "failed", "cancelled", "timeout"):
        return "終了" + (f": {status}" if status else "")
    return "準備のみ"


def all_runs(parent):
    """Runs in this directory, then runs launched elsewhere that the launch registry knows about."""
    found = [*sessions.runs(parent), *(run for run in registered_runs() if run.is_dir())]
    return sorted(unique_runs(found), key=lambda run: run.name, reverse=True)


def label(run, jobs, here):
    try:
        data = sessions.manifest(run)
        agent, mode = data["agent"], data["mode"]
    except (ValueError, OSError, KeyError, TypeError):
        agent, mode = "?", "?"
    title = first_line(run / "artifacts/run_title.txt")
    where = "" if run.parent == here else f"  ({run.parent.parent.name})"
    text = f"{run.name}  {agent} {mode}  [{state(run, jobs)}]{where}" + (f"  {title}" if title else "")
    return sessions.safe_text(text).replace("\n", " ")


def summary(run):
    jobs = running_jobs()
    data = sessions.manifest(run)
    lines = [f"run: {run.name}", f"場所: {run}", f"agent / mode: {data['agent']} / {data['mode']}",
             f"作業リポジトリ: {data['repo']}", f"状態: {state(run, jobs)}"]
    for title, path in (("タイトル", "artifacts/run_title.txt"), ("作業中", "live/current_task.md")):
        text = first_line(run / path)
        if text and text != "initialized":
            lines.append(f"{title}: {text}")
    export = sessions.read_json(run / "live/history_export.json")
    if isinstance(export, dict) and export.get("status"):
        lines.append(f"会話履歴の保存: {export['status']}")
    reviews = [path for path in (run / "reviews").glob("**/state.json")] if (run / "reviews").is_dir() else []
    if reviews:
        lines.append(f"相互監査: {len(reviews)} 件")
    return "\n".join(sessions.safe_text(line) for line in lines)


def has_reviews(path):
    return (path / "reviews").is_dir() and any((path / "reviews").glob("**/state.json"))


def resumable(path):
    """A saved conversation exists and the session is not running any more."""
    _data, session, _label = sessions.describe(path)
    return bool(session) and not live(path)


def batch(path):
    """Only `--submit` registers a host-side collector; interactive runs also have submit.sbatch
    and a job ID, so those alone do not tell them apart. Archived runs need no collector."""
    data = sessions.manifest(path)
    control = history_root() / "jobs" / (archive_key(path.parent, data["run_id"]) + ".json")
    try:
        status = json.loads(control.read_text(encoding="utf-8")).get("status")
    except (OSError, ValueError):
        return False
    return status != "archived"


ERRORS = (ValueError, OSError, KeyError, json.JSONDecodeError)


def messageable(path):
    """A running session that `agentrun send` can reach (overseer sessions are not messaged)."""
    return live(path) and not (path / "overseer.json").exists()


def menu(path):
    """The wizard's run menu in one call: a line of four flags (resumable, has reviews, batch,
    messageable), then the summary, or a lone "-" when it cannot be read. A check that fails counts as no."""
    flags = ""
    for check in (resumable, has_reviews, batch, messageable):
        try:
            flags += "1" if check(path) else "0"
        except ERRORS as error:
            print("run_menu: " + sessions.safe_text(str(error)), file=sys.stderr)
            flags += "0"
    try:
        text = summary(path)
    except ERRORS as error:
        print("run_menu: " + sessions.safe_text(str(error)), file=sys.stderr)
        text = "-"
    print(flags)
    print(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("runs", "summary", "logs", "has-reviews", "batch", "resumable", "menu"))
    parser.add_argument("path", type=Path)
    options = parser.parse_args()
    path = options.path.resolve()
    if options.action == "runs":
        jobs = running_jobs()
        for run in all_runs(path / ".agent-runs"):
            print(f"{run}\t{label(run, jobs, path / '.agent-runs')}")
    elif options.action == "summary":
        print(summary(path))
    elif options.action == "menu":
        menu(path)
    elif options.action == "logs":
        for name in LOG_FILES:
            try:
                info = (path / "live" / name).lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_size:
                print(f"{name}\t{info.st_size:,} bytes")
    else:
        check = {"has-reviews": has_reviews, "resumable": resumable, "batch": batch}[options.action]
        return 0 if check(path) else 1
    return 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, KeyError, json.JSONDecodeError) as error:
        print("run_menu: " + sessions.safe_text(str(error)), file=sys.stderr)
        sys.exit(2)
