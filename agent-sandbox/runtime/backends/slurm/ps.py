#!/usr/bin/env python3
"""agentrun ps on Slurm: the running sessions grouped by the Slurm job they run in."""

import sys
import time
from pathlib import Path

# Core modules (sessions, common_util, active, ...) live in runtime/agentrun.
CORE = Path(__file__).resolve().parents[2] / "agentrun"
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

import re  # noqa: E402

from active import candidate_runs, describe, job_of, label, text  # noqa: E402
from common_util import JOB_ID, live, short_path  # noqa: E402
from slurm_util import squeue_running  # noqa: E402

HOLD_NAME = "agentrun-hold"
FIELDS = ("job", "state", "partition", "nodes", "cpus", "elapsed", "limit", "tres", "workdir", "name")


def running_jobs():
    # The job name is last because it may contain the separator.
    output = squeue_running("%A|%T|%P|%N|%C|%M|%l|%b|%Z|%j")
    jobs = {}
    for line in output.splitlines():
        values = [value.strip() for value in line.split("|", len(FIELDS) - 1)]
        if len(values) == len(FIELDS) and JOB_ID.fullmatch(values[0]):
            jobs[values[0]] = dict(zip(FIELDS, values))
    return jobs


def show(jobs, runs, others):
    if not runs:
        print("実行中の agentrun はありません。")
    for job_id in sorted(runs, key=int):
        job = jobs[job_id]
        members = sorted(runs[job_id], key=lambda item: (item["overlap"], item["run"].name))
        # squeue %b prints the GPU request as gpu:8, gpu:a100:8 or gres/gpu:8 (N/A without GPUs).
        gpus = sum(int(n) for n in re.findall(r"gpu(?::[^:,]+)?:(\d+)", job["tres"]))
        resources = f"CPU={job['cpus']}" + (f" GPU={gpus}" if gpus else "")
        held = job["name"] == HOLD_NAME
        if held:
            owner = "（確保ジョブ。agentrun hold stop で解放）"
        else:
            owner = "" if any(not item["overlap"] for item in members) else "（agentrun 以外で起動したジョブ）"
        print(text(f"job {job_id}  {job['name']}  partition={job['partition']}  node={job['nodes']}  "
                    f"{resources}  経過 {job['elapsed']}/{job['limit']}{owner}"))
        for index, item in enumerate(members):
            last = index == len(members) - 1
            if held:
                kind = ("バッチ" if item["batch"] else "対話") + (
                    "（開始待ち）" if item["queued"] else f"（step {item['step']}）" if item["step"] else "")
            else:
                kind = "overlap" if item["overlap"] else "ジョブ本体"
            print(text(f"{'└─' if last else '├─'} {item['run'].name}  {item['agent']} {item['mode']}  {kind}  "
                        f"repo={short_path(item['repo'])}" + (f"  最終更新 {item['updated']}" if item["updated"] else "")))
            details = [f"作業: {item['task']}"] if item["task"] else []
            details.append(short_path(str(item["run"])))
            for detail in details:
                print(("   " if last else "│  ") + "  " + text(detail))
    idle_holds = [job_id for job_id in others if jobs[job_id]["name"] == HOLD_NAME]
    others = [job_id for job_id in others if job_id not in idle_holds]
    if idle_holds:
        print()
        print("セッションのない確保ジョブ（agentrun assist などは自動でこの中に起動します）:")
        for job_id in sorted(idle_holds, key=int):
            job = jobs[job_id]
            print(text(f"  job {job_id}  partition={job['partition']}  node={job['nodes']}  "
                        f"CPU={job['cpus']}  経過 {job['elapsed']}/{job['limit']}"))
    if others:
        print()
        print("agentrun が動いていない実行中ジョブ（--overlap の重ね先に使えます）:")
        for job_id in sorted(others, key=int):
            job = jobs[job_id]
            print(text(f"  job {job_id}  {job['name']}  partition={job['partition']}  node={job['nodes']}  "
                        f"CPU={job['cpus']}  経過 {job['elapsed']}/{job['limit']}"))


def main(scan):
    jobs = running_jobs()
    now = time.time()
    runs = {}
    for run in candidate_runs(jobs, scan):
        job = job_of(run)
        # A finished session removes its home; a job that ended is no longer listed by squeue.
        if job not in jobs or not live(run):
            continue
        try:
            runs.setdefault(job, []).append(describe(run, now))
        except (ValueError, OSError, UnicodeError, KeyError) as error:
            print(f"ps: {run.name} を読めません: {label(str(error))}", file=sys.stderr)
    show(jobs, runs, [job for job in jobs if job not in runs])
    return 0
