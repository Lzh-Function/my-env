#!/usr/bin/env python3
"""agentrun ps on the local backend: the sessions running on this machine."""

import sys
import time
from pathlib import Path

# Core modules (sessions, common_util, active, ...) live in runtime/agentrun.
CORE = Path(__file__).resolve().parents[2] / "agentrun"
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

from active import candidate_runs, describe, label, text  # noqa: E402
from common_util import live, local_state, short_path  # noqa: E402


def main(scan):
    """The local backend: the sessions running on this machine (live/local_job.json)."""
    import socket

    now = time.time()
    items = []
    for run in candidate_runs({}, scan):
        if not live(run) or local_state(run) != "running":
            continue
        try:
            item = describe(run, now)
        except (ValueError, OSError, UnicodeError, KeyError) as error:
            print(f"ps: {run.name} を読めません: {label(str(error))}", file=sys.stderr)
            continue
        try:
            item["batch"] = '"batch"' in (run / "live/local_job.json").read_text()
        except OSError:
            pass
        items.append(item)
    if not items:
        print("このマシンで実行中の agentrun はありません。")
        return 0
    print(text(f"このマシン（{socket.gethostname()}、ローカル版）で実行中の agentrun: {len(items)} 件（止めるのは agentrun stop RUN）"))
    for index, item in enumerate(sorted(items, key=lambda entry: entry["run"].name)):
        last = index == len(items) - 1
        kind = "バッチ" if item["batch"] else "対話"
        print(text(f"{'└─' if last else '├─'} {item['run'].name}  {item['agent']} {item['mode']}  {kind}  "
                   f"repo={short_path(item['repo'])}" + (f"  最終更新 {item['updated']}" if item["updated"] else "")))
        details = [f"作業: {item['task']}"] if item["task"] else []
        details.append(short_path(str(item["run"])))
        for detail in details:
            print(("   " if last else "│  ") + "  " + text(detail))
    return 0
