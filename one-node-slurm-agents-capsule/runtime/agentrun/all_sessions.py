#!/usr/bin/env python3
"""Stop every agentrun session at once with a record, then resume them all at once.

`agentrun stop-all` finds what runs now: the hold jobs (agentrun hold), the interactive sessions
(in a hold job, overlapped onto another job of yours, or in a job of their own; only those the
launcher registered as it started them, whose job or step Slurm names after the run) and what the
registered extensions run (their `lifecycle` command, e.g. the group chat). It writes a record in
~/.agentrun/stop-all/ (no container sees it), then stops them in this order: the extensions' items,
the hold jobs, the sessions of their own jobs (only a job Slurm names after the run), the overlapped
steps. Then it waits until every stopped session has saved its conversation and removed its home.
Batch runs (--submit) are listed and never stopped (a hold job takes the ones inside it along).

`agentrun resume-all` reads the records not resumed yet (oldest first, each thing once) and brings
everything back: the extensions' items first, inside a hold job like the one they had, then one window per session in
agentrun's tmux session, as `agentrun hold resume` does (a session of a hold job in a new hold
job, the others in a job of their own with --no-hold; `--agent RUN=AGENT` starts that session anew with
another agent, as `agentrun resume RUN --agent AGENT` does). --role overrides the saved role of
ordinary interactive assist sessions only. Without a record (an unplanned outage, or
--scan) it looks for what was cut off: the sessions of ended hold jobs (hold.stranded), the
registered sessions whose launcher died before it finished (home still there, no exit code, the
job gone from Slurm) and the extensions' `stranded` items.

Login host only; Python 3.7 and the standard library, like hold.py.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import common_util
import extensions
import hold
import run_names
import safe_files
import sessions
import tmux_windows
from common_util import JOB_ID, live, registered_runs

VERSION = 1
RECORD_LIMIT = 16 * 1024 * 1024
RECORD_NAME = re.compile(r"[0-9]{8}_[0-9]{6}(?:-[0-9]+)?\.json")
KINDS = ("hold", "overlap", "own")
# Slurm states after which a job will not run again (squeue keeps them for MinJobAge).
ENDED_STATES = {"COMPLETED", "CANCELLED", "FAILED", "TIMEOUT", "NODE_FAIL", "PREEMPTED", "BOOT_FAIL",
                "DEADLINE", "OUT_OF_MEMORY", "REVOKED", "SPECIAL_EXIT"}
POLL = 2  # seconds between checks while waiting for the stopped sessions to clean up
SHOW_EVERY = 15  # seconds between progress lines while waiting

label = sessions.safe_label
text = sessions.safe_line


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def record_dir():
    """~/.agentrun/stop-all/: only this user can open it, and no container sees it."""
    return hold.private_dir("stop-all")


def launcher():
    return hold.ROOT / "runtime/agentrun/agentrun"


def uid():
    return str(os.getuid())


def when(seconds):
    try:
        return datetime.fromtimestamp(float(seconds)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


def last_seen(run):
    """When the run's session last wrote to live/ (the newest file there)."""
    try:
        times = [path.stat().st_mtime for path in (run / "live").iterdir() if path.is_file() and not path.is_symlink()]
    except OSError:
        times = []
    return when(max(times)) if times else "?"


def confirm(question, yes):
    """True to go on. Without a terminal, --yes is needed (exit 2 otherwise)."""
    if yes:
        return True
    if not sys.stdin.isatty():
        raise ValueError("確認のため端末から実行するか、--yes を付けてください")
    answer = input(question + " [y/N] ")
    return answer.strip().lower() in ("y", "yes")


def runs_folders():
    """Every runs folder (.agent-runs) the launcher has used (~/.agentrun/runs-folders)."""
    try:
        lines = (Path.home() / ".agentrun/runs-folders").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return [Path(line.strip()) for line in lines if line.strip()]


def real_runs(found):
    """The real run folders (no links) among FOUND, each once by resolved path, in first-seen order."""
    unique = {}
    for run in found:
        try:
            if run.is_dir() and not run.is_symlink():
                unique.setdefault(resolved(run), Path(resolved(run)))
        except (OSError, RuntimeError, ValueError):
            continue
    return list(unique.values())


def registry_runs():
    """The runs the launcher registered as it started them (~/.agentrun/active-runs): the only
    place an interactive session is taken from, since no container sees it. A run folder anywhere
    else may have been made, or changed, from inside a session's container."""
    try:
        return real_runs(registered_runs())
    except OSError:
        return []


def candidates():
    """(runs, registered): runs that may be sessions (the launch registry, every runs folder the
    launcher used, and ./.agent-runs; each once by resolved path) and the resolved paths of the
    registered ones. Only these are taken for interactive sessions; the others only for batch runs,
    which are listed and never stopped or resumed."""
    registered = registry_runs()
    found = list(registered)
    for folder in runs_folders() + [Path.cwd() / ".agent-runs"]:
        try:
            found.extend(sessions.runs(folder))
        except (OSError, RuntimeError, ValueError):
            continue
    return real_runs(found), {str(run) for run in registered}


def manifest(run):
    """The run's session.json, or None when it is not a run folder agentrun can resume."""
    try:
        return sessions.manifest(run)
    except (OSError, ValueError):
        return None


def batch_record(run, data):
    """Whether the history collector keeps a record of the run as a batch job (--submit): written on
    the login host as the run is submitted, where no container sees it."""
    try:
        from history_export import archive_key, history_root
        return (history_root() / "jobs" / (archive_key(run.parent, data["run_id"]) + ".json")).is_file()
    except (ImportError, OSError, ValueError, KeyError, TypeError):
        return False


def is_batch(run, data, job_name="", shared_run=False):
    """A batch run (--submit): queued in a hold job (live/hold_job.txt), recorded by the history
    collector, or running as a job of its own named agentrun-MODE-AGENT (an interactive one is named
    after its run). The job name says nothing about a run that joined another job (--overlap): that
    job may be a batch run's, named agentrun-MODE-AGENT, with an interactive session overlapped onto it."""
    if os.path.lexists(str(run / "live/hold_job.txt")) or batch_record(run, data):
        return True
    if shared_run:
        return False
    return bool(job_name) and job_name == f"agentrun-{data.get('mode')}-{data.get('agent')}"


def own_job_name(run):
    """The name agentrun gives the Slurm job (and step) of an interactive session."""
    return f"agentrun-{run.name}"[:120]


def overseer_of(run):
    """(resumes as an overseer, group chat folder or ""): as the launcher decides it (overseer.json
    and capsule.yaml's `overseer: true`); a run whose overseer.json names a group was a member of a
    group chat, whatever capsule.yaml says."""
    try:
        marker = json.loads(safe_files.read_text(run / "overseer.json", run, 64 * 1024))
    except (OSError, ValueError, RecursionError):  # a container may have written it (deeply nested JSON too)
        return False, ""
    if not isinstance(marker, dict):
        return False, ""
    group = marker.get("group") if isinstance(marker.get("group"), str) else ""
    try:
        capsule = safe_files.read_text(run / "capsule.yaml", run, 64 * 1024, errors="replace")
    except (OSError, ValueError):
        capsule = ""
    values = [line.split(":", 1)[1].strip() for line in capsule.splitlines() if line.startswith("overseer:")]
    return bool(values) and values[0] == "true" and isinstance(marker.get("shared"), str), group


def describe(run):
    try:
        _, _, line = sessions.describe(run)
    except Exception:  # noqa: BLE001 - only a listing
        line = run.name
    return text(line)


def running_jobs():
    """{job: name} of the user's running jobs. RuntimeError when Slurm does not answer."""
    try:
        output = common_util.squeue_running("%A|%j")
    except RuntimeError as error:
        raise RuntimeError(f"Slurm に問い合わせできないので、ジョブの状態を確かめられません（{error}）") from None
    jobs = {}
    for line in output.splitlines():
        job, _, name = line.strip().partition("|")
        if JOB_ID.fullmatch(job):
            jobs[job] = name.strip()
    return jobs


def running_steps():
    return {line.strip() for line in common_util.running_steps().splitlines() if line.strip()}


def running_step_names():
    """{"JOB.STEP": name} of the user's running Slurm steps (the names hold.step_belongs checks)."""
    output = common_util.query(["squeue", "--steps", "--noheader", "--user", uid(), "--format=%i %j"])
    steps = {}
    for line in output.splitlines():
        words = line.split(None, 1)
        if words:
            steps[words[0]] = words[1].strip() if len(words) > 1 else ""
    return steps


def job_gone(job):
    """Slurm no longer runs JOB: not listed at all, or in a state that has ended (or is ending)."""
    try:
        output = common_util.query(["squeue", "--noheader", "--user", uid(), "--states=all", "--jobs", job,
                                    "--format=%A|%T"])
    except RuntimeError:
        return True  # squeue says the job ID is not valid (any more)
    for line in output.splitlines():
        found, _, state = line.strip().partition("|")
        words = state.split()
        if found == job and words and words[0].rstrip("+") not in ENDED_STATES | {"COMPLETING"}:
            return False
    return True


def active_jobs():
    """The user's jobs Slurm still lists in a state that has not ended (squeue --states=all)."""
    output = common_util.query(["squeue", "--noheader", "--user", uid(), "--states=all", "--format=%A|%T"])
    found = set()
    for line in output.splitlines():
        job, _, state = line.strip().partition("|")
        words = state.split()
        if JOB_ID.fullmatch(job) and words and words[0].rstrip("+") not in ENDED_STATES:
            found.add(job)
    return found


def hold_time(record):
    """The time limit of a hold job, as hold.json asked for it ("" for none)."""
    try:
        limit = str(hold.read_record(Path(record["workdir"])).get("time") or "")
    except (OSError, ValueError, UnicodeError, KeyError):
        limit = str(record.get("limit") or "")
    if limit == "（上限なし）" or not hold.TIME_FORM.fullmatch(limit):
        return ""
    return limit


# ---------------------------------------------------------------------------
# Extensions (their lifecycle command)
# ---------------------------------------------------------------------------

def ext_items(action):
    """{extension name: (manifest, [items])} from each extension's lifecycle ACTION (running or
    stranded), and whether every extension answered. One that does not answer is left out, said."""
    try:
        found, errors = extensions.with_lifecycle()
    except ValueError as error:
        print(f"[WARN] 拡張の一覧を読めません: {label(error)}", file=sys.stderr)
        return {}, False
    for error in errors:
        print(f"[WARN] 使えない拡張があります: {label(error)}", file=sys.stderr)
    result, complete = {}, True
    for extension in found:
        name = extension["name"]
        try:
            rc, output = extensions.run_lifecycle(extension, action, [], hold.ROOT, launcher())
            if rc != 0:
                raise ValueError(f"exit {rc}")
            items = parse_items(output)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"拡張 {name} の状態を確かめられませんでした（{label(error)}）。この拡張の分は除いて続けます。")
            complete = False
            continue
        result[name] = (extension, items)
    return result, complete


def parse_items(output):
    """The items of a lifecycle listing: {"items": [{"id", "title", "job", "partition", "runs"}]}."""
    data = json.loads(output)
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("items がありません")
    checked = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
            raise ValueError("id のない項目があります")
        runs = item.get("runs") or []
        if not isinstance(runs, list) or not all(isinstance(run, str) and run.startswith("/") for run in runs):
            raise ValueError("runs は絶対パスの配列にしてください")
        job = str(item.get("job") or "")
        checked.append({"id": item["id"], "title": str(item.get("title") or item["id"]),
                        "job": job if JOB_ID.fullmatch(job) else "", "partition": str(item.get("partition") or ""),
                        "runs": runs})
    return checked


def ext_lines(entries):
    for entry in entries:
        where = f"job {entry['job']}" if entry.get("job") else "job 不明"
        print(text(f"  - [{entry['extension']}] {entry['title']}（{where}）"))


def resolved(path):
    try:
        return str(Path(path).resolve())
    except (OSError, RuntimeError):
        return str(path)


# ---------------------------------------------------------------------------
# stop-all
# ---------------------------------------------------------------------------

def find_running():
    """What runs now: hold jobs, interactive sessions, extension items, batch runs, other jobs, and
    the runs that look like sessions but could not be checked ("unchecked": (name, reason))."""
    jobs = running_jobs()  # Slurm must answer (RuntimeError otherwise)
    steps = running_step_names()
    holds = hold.holders(hold.ALL_STATES)
    by_hold = {record["job"]: record for record in holds}
    found, _ = ext_items("running")
    ext_entries, owned = [], set()
    for name, (_, items) in found.items():
        for item in items:
            ext_entries.append(dict(item, extension=name))
            owned.update(resolved(run) for run in item["runs"])
    runs, registered = candidates()
    # A hold job's own folder lists the sessions that joined it (entries signed with its key).
    members = set()
    for record in holds:
        try:
            members.update(resolved(run) for run in hold.members_of(Path(record["workdir"])))
        except Exception:  # noqa: BLE001 - the registry still lists them
            continue
    known_runs = {str(run) for run in runs}
    runs += [Path(run) for run in sorted(members - known_runs)]
    result = {"sessions": [], "batch": [], "extension_runs": [], "unchecked": []}
    for run in runs:
        try:
            kind, entry = classify(run, jobs, steps, by_hold, owned, registered, members)
        except Exception as error:  # noqa: BLE001 - one run (written from its container, perhaps) must not stop the rest
            result["unchecked"].append((run.name, f"状態を読めませんでした（{label(error)}）"))
            continue
        if kind:
            result[kind].append(entry)
    found_sessions, batch = result["sessions"], result["batch"]
    found_sessions.sort(key=lambda entry: Path(entry["run"]).name)  # oldest first, as they were started
    hold_jobs = [{"job": record["job"], "partition": record["partition"], "time": hold_time(record),
                  "folder": resolved(record["workdir"]), "state": record["state"]} for record in holds]
    known = set(by_hold) | {entry["job"] for entry in found_sessions} | {entry["job"] for entry in batch} | \
        {entry["job"] for entry in ext_entries if entry["job"]}
    others = sorted(((job, name) for job, name in jobs.items() if job not in known), key=lambda item: int(item[0]))
    return {"hold_jobs": hold_jobs, "sessions": found_sessions, "extensions": ext_entries, "batch": batch,
            "others": others, "extension_runs": result["extension_runs"], "unchecked": result["unchecked"]}


def classify(run, jobs, steps, by_hold, owned, registered, members):
    """(what, entry) for one candidate run: ("sessions", record entry), ("batch", entry),
    ("extension_runs", path), ("unchecked", (name, reason)), or ("", None) when it does not run now.

    A session is taken only when agentrun vouches for it (the launch registry; for a hold job's
    session also the hold job's signed entries) and Slurm names its job (a job of its own) or its
    step (a hold job, --overlap) after the run: live/ and the run's files are its container's to write."""
    if not live(run):
        return "", None
    data = manifest(run)
    if data is None:
        return "", None
    job = sessions.job_of(run)
    if not job and os.path.lexists(str(run / "live/hold_job.txt")):
        job = sessions.hold_job_of(run)
    if not job:
        return "", None  # not started (prepared, or waiting for its job)
    shared_run = sessions.shared(run)
    if is_batch(run, data, jobs.get(job, ""), shared_run):
        if job in jobs or job in by_hold:
            return "batch", {"run": str(run), "job": job, "hold": job in by_hold}
        return "", None
    step = sessions.step_of(run)
    ident = f"{job}.{step}"
    if job in by_hold:
        if by_hold[job]["state"] != "RUNNING" or ident not in steps:
            return "", None
        kind = "hold"
    elif shared_run:
        if job not in jobs or ident not in steps:
            return "", None
        kind = "overlap"
    else:
        if job not in jobs:
            return "", None
        kind = "own"
    if str(run) in owned:
        return "extension_runs", str(run)
    if str(run) not in registered and not (kind == "hold" and str(run) in members):
        return "unchecked", (run.name, "agentrun が起動を記録したセッション（~/.agentrun/active-runs）ではないので、"
                                       "止めません（フォルダの中身だけでは確かめられません）")
    expected = own_job_name(run)
    if kind == "own" and jobs.get(job) != expected:
        return "unchecked", (run.name, f"job {job} は {run.name} のジョブとして Slurm に見つからないので、止めません"
                                       f"（squeue --jobs {job} で確かめ、止めるなら scancel {job} で止めてください）")
    if kind != "own" and steps.get(ident) != expected:
        return "unchecked", (run.name, f"job {job} の step {step} は {run.name} のステップとして Slurm に見つからないので、"
                                       f"止めません（squeue --steps --jobs {job} で確かめてください）")
    overseer, _ = overseer_of(run)
    return "sessions", {"run": str(run), "run_id": data["run_id"], "kind": kind, "job": job, "step": step,
                        "overseer": overseer,
                        "hold_folder": resolved(by_hold[job]["workdir"]) if kind == "hold" else None}


def show_stop_plan(found):
    by_kind = {kind: [entry for entry in found["sessions"] if entry["kind"] == kind] for kind in KINDS}
    if found["extensions"]:
        print(f"拡張が動かしているもの {len(found['extensions'])} 件（拡張に止めてもらいます）:")
        ext_lines(found["extensions"])
    if found["hold_jobs"]:
        print(f"確保ジョブ {len(found['hold_jobs'])} 件（解放します。載っているセッションも終わります）:")
        for entry in found["hold_jobs"]:
            state = "" if entry["state"] == "RUNNING" else f"（{entry['state']}）"
            print(text(f"  - job {entry['job']}{state}  partition={entry['partition'] or '既定'}  "
                       f"制限時間 {entry['time'] or '上限なし'}"))
            for session in by_kind["hold"]:
                if session["job"] == entry["job"]:
                    print(text(f"      - {describe(Path(session['run']))}"))
    if by_kind["own"]:
        print(f"専用のジョブで動いている対話セッション {len(by_kind['own'])} 件（ジョブを止めます）:")
        for session in by_kind["own"]:
            print(text(f"  - job {session['job']}  {describe(Path(session['run']))}"))
    if by_kind["overlap"]:
        print(f"ほかのジョブに overlap している対話セッション {len(by_kind['overlap'])} 件（その step だけ止めます）:")
        for session in by_kind["overlap"]:
            print(text(f"  - job {session['job']} の step {session['step']}  {describe(Path(session['run']))}"))
    if found["batch"]:
        print(f"一括実行（--submit）{len(found['batch'])} 件（止めません。確保ジョブの中のものは確保ジョブと一緒に終わります。"
              "続きは agentrun resume RUN_ID で対話として再開できます）:")
        for entry in found["batch"]:
            where = "確保ジョブ" if entry["hold"] else "ジョブ"
            print(text(f"  - {Path(entry['run']).name}（{where} {entry['job']}、{Path(entry['run']).parent.parent}）"))
    if found["others"]:
        print("agentrun の記録と結びつかない実行中のジョブ（止めません。必要なら scancel で止めてください）:")
        for job, name in found["others"]:
            print(text(f"  - job {job}  {name}"))
    unchecked_lines(found["unchecked"], "止めません")


def unchecked_lines(unchecked, what):
    if unchecked:
        print(f"セッションのように見えても確かめられなかったもの {len(unchecked)} 件（{what}）:")
        for name, reason in unchecked:
            print(text(f"  - {name}: {reason}"))


def new_record_path(directory):
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path, number = directory / f"{stamp}.json", 1
    while path.exists():
        number += 1
        path = directory / f"{stamp}-{number}.json"
    return path


def write_record(path, record):
    safe_files.write(path, json.dumps(record, ensure_ascii=False, indent=1) + "\n", path.parent, mode=0o600)


def stop_own(entry):
    """scancel the job of a session that has a job of its own, when Slurm names it after the run."""
    run, job = Path(entry["run"]), entry["job"]
    if not JOB_ID.fullmatch(job):
        raise ValueError(f"{run.name} の job ID が正しくありません")
    try:
        output = hold.query(["squeue", "--noheader", "--user", uid(), "--jobs", job, "--format=%A|%j"])
    except RuntimeError:
        if not live(run):
            print(f"{run.name} はもう終わっています。")
            return
        raise
    listed = [line.strip().split("|", 1) for line in output.splitlines()]
    if [job, own_job_name(run)] not in listed:
        if not live(run):
            print(f"{run.name} はもう終わっています。")
            return
        raise ValueError(f"job {job} は {run.name} のジョブとして Slurm に見つからないので、止めません"
                         f"（squeue --jobs {job} で確かめ、止めるなら scancel {job} で止めてください）")
    hold.query(["scancel", job])
    print(f"{run.name}（job {job}）を止めました。")


def stop_all(yes=False, dry_run=False, wait=900):
    found = find_running()
    to_stop = found["hold_jobs"] or found["sessions"] or found["extensions"]
    unchecked = [name for name, _ in found["unchecked"]]
    show_stop_plan(found)
    if not to_stop:
        print("止めるものはありません（実行中の agentrun のセッションと確保ジョブは見つかりませんでした）。")
        if unchecked and not dry_run:
            print("止められなかったもの: " + "、".join(label(name) for name in unchecked))
            return 1
        return 0
    if dry_run:
        print("（--dry-run: 何も止めず、記録も書きません）")
        return 0
    if not confirm("上のものを止めますか？ 記録を残し、あとで agentrun resume-all で再開できます", yes):
        print("止めませんでした。")
        return 0
    record = {"version": VERSION, "stopped_at": time.time(), "resumed_at": None,
              "hold_jobs": [{key: entry[key] for key in ("job", "partition", "time", "folder")}
                            for entry in found["hold_jobs"]],
              "sessions": found["sessions"],
              "extensions": [{key: entry[key] for key in ("extension", "id", "title", "job", "partition", "runs")}
                             for entry in found["extensions"]],
              "batch": [{"run": entry["run"], "job": entry["job"]} for entry in found["batch"]],
              "results": {}}
    # Written before anything stops: an interrupted stop-all can still be resumed.
    path = new_record_path(record_dir())
    write_record(path, record)
    print(f"記録を書きました: {path}")
    failed, waiting = list(unchecked), []
    stopped_jobs = set()
    # a. The extensions first: the group chat stops its moderator before its members.
    by_extension = {}
    for entry in found["extensions"]:
        by_extension.setdefault(entry["extension"], []).append(entry)
    ext_found = {}
    if by_extension:
        try:
            ext_found = {extension["name"]: extension for extension in extensions.with_lifecycle()[0]}
        except ValueError:
            ext_found = {}
    ext_ok = set()
    for name, entries in by_extension.items():
        print(f"\n拡張 {name} の {len(entries)} 件を止めます。")
        extension = ext_found.get(name)
        try:
            if extension is None:
                raise ValueError("拡張が見つかりません")
            rc, _ = extensions.run_lifecycle(extension, "stop", [entry["id"] for entry in entries], hold.ROOT,
                                             launcher(), echo=lambda line: print("  " + text(line), flush=True))
            if rc != 0:
                raise ValueError(f"止められなかったものがあります（exit {rc}）")
            ext_ok.add(name)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"拡張 {name}: {label(error)}")
            failed.append(f"拡張 {name}")
    # b. The hold jobs (the sessions on them end with them).
    for entry in found["hold_jobs"]:
        print()
        try:
            hold.stop(entry["job"], yes=True)
            stopped_jobs.add(entry["job"])
        except (OSError, ValueError, RuntimeError) as error:
            print(f"確保ジョブ {entry['job']} を解放できませんでした: {label(error)}")
            failed.append(f"確保ジョブ {entry['job']}")
    for session in found["sessions"]:
        if session["kind"] == "hold" and session["job"] in stopped_jobs:
            waiting.append(session["run"])
    # c. Sessions in a job of their own, d. sessions overlapped onto another job (their step only).
    for kind in ("own", "overlap"):
        for session in found["sessions"]:
            if session["kind"] != kind:
                continue
            try:
                if kind == "own":
                    stop_own(session)
                    stopped_jobs.add(session["job"])
                elif session["job"] in stopped_jobs or job_gone(session["job"]):
                    # Overlapped onto a job stopped above (or one that has ended since): its step
                    # ended with the job, and its launcher is saving the conversation.
                    print(f"{Path(session['run']).name} の重ねていたジョブ {session['job']} は止まったので、"
                          "このセッションも止まりました。")
                else:
                    hold.cancel(Path(session["run"]))
                waiting.append(session["run"])
            except (OSError, ValueError, RuntimeError) as error:
                print(f"{Path(session['run']).name} を止められませんでした: {label(error)}")
                failed.append(Path(session["run"]).name)
    for entry in found["extensions"]:
        if entry["extension"] in ext_ok or entry["job"] in stopped_jobs:
            waiting.extend(resolved(run) for run in entry["runs"])
    waited = common_util.unique_runs(Path(run) for run in waiting)
    left = wait_cleanup(waited, wait)
    homes = [run for run in waited if common_util.home_left(run)]
    print()
    print(f"止める前の記録: {path}")
    if failed:
        print("止められなかったもの: " + "、".join(label(item) for item in failed))
    if left:
        print("後片付けが終わっていないセッションがあります: " + "、".join(run.name for run in left)
              + "（tmux の窓か agentrun ps で様子を確かめてください）")
    if homes:
        print("一時 home を消せなかったセッションがあります（認証情報が残っているので rm -rf で消してください）: "
              + "、".join(text(str(run / "home")) for run in homes))
    print("agentrun resume-all を実行すると再開します。")
    return 1 if failed or left else 0


def wait_cleanup(runs, seconds):
    """Wait until the stopped sessions are no longer live (the launcher saved the conversation and
    removed the home); returns the ones still live after SECONDS (all of them with 0: no waiting)."""
    stopped, runs = len(runs), [run for run in runs if live(run)]
    if not runs:
        if stopped:
            print(f"\n止めたセッション {stopped} 件の後片付けが終わりました。")
        return []
    if seconds <= 0:
        print(f"\n止めたセッション {len(runs)} 件の後片付け（会話の保存と一時 home の削除）は待ちません（--wait 0）。")
        return []
    print(f"\n止めたセッション {len(runs)} 件の後片付け（会話の保存と一時 home の削除）を待っています（最長 {seconds} 秒）。",
          flush=True)
    began = shown = time.monotonic()
    while True:
        runs = [run for run in runs if live(run)]
        if not runs:
            print("後片付けが終わりました。", flush=True)
            return []
        now = time.monotonic()
        if now - began >= seconds:
            return runs
        if now - shown >= SHOW_EVERY:
            print(f"  まだ {len(runs)} 件: " + "、".join(run.name for run in runs) + f"（{int(now - began)} 秒経過）",
                  flush=True)
            shown = now
        time.sleep(POLL)


# ---------------------------------------------------------------------------
# resume-all
# ---------------------------------------------------------------------------

def records():
    """The stop-all records, newest first."""
    directory = Path.home() / ".agentrun/stop-all"
    try:
        paths = [path for path in directory.iterdir() if RECORD_NAME.fullmatch(path.name) and path.is_file()
                 and not path.is_symlink()]
    except OSError:
        return []
    return sorted(paths, key=lambda path: path.name, reverse=True)


def strings(entry, keys):
    return isinstance(entry, dict) and all(isinstance(entry.get(key), str) for key in keys)


def load_record(path):
    path = Path(path).expanduser().absolute()
    try:
        data = json.loads(safe_files.read_text(path, path.parent, RECORD_LIMIT))
    except FileNotFoundError:
        raise ValueError(f"記録がありません: {path}") from None
    except (OSError, ValueError) as error:
        raise ValueError(f"記録を読めません: {path}（{label(error)}）") from None
    if not isinstance(data, dict) or data.get("version") != VERSION:
        raise ValueError(f"stop-all の記録ではありません: {path}")
    for key in ("hold_jobs", "sessions", "extensions", "batch"):
        value = data.setdefault(key, [])
        if not isinstance(value, list):
            raise ValueError(f"記録の {key} が配列ではありません: {path}")
    if not all(strings(entry, ("job", "partition", "time", "folder")) for entry in data["hold_jobs"]) \
            or not all(strings(entry, ("run", "kind", "job")) and entry["kind"] in KINDS for entry in data["sessions"]) \
            or not all(strings(entry, ("extension", "id", "title", "job", "partition"))
                       and isinstance(entry.get("runs"), list) for entry in data["extensions"]) \
            or not all(strings(entry, ("run",)) for entry in data["batch"]):
        raise ValueError(f"記録の形が正しくありません: {path}")
    if not isinstance(data.get("results"), dict):
        data["results"] = {}
    return data


RESUMED = ("resumed", "already resumed")  # results of a session or item that runs again


def open_records():
    """[(path, record)] of every record not resumed yet, oldest first."""
    found = []
    for path in reversed(records()):
        try:
            record = load_record(path)
        except ValueError as error:
            print(f"[WARN] {label(error)}", file=sys.stderr)
            continue
        if record.get("resumed_at") is None:
            found.append((path, record))
    return found


def merge(chosen):
    """One record from several (oldest first): each hold job, run and extension item once, with what
    the newest record says of it; the results of them all."""
    keys = {"hold_jobs": lambda entry: entry["job"], "sessions": lambda entry: resolved(entry["run"]),
            "extensions": lambda entry: (entry["extension"], entry["id"]), "batch": lambda entry: resolved(entry["run"])}
    merged = {"version": VERSION, "stopped_at": chosen[0][1].get("stopped_at"), "resumed_at": None, "results": {}}
    for name, key in keys.items():
        table = {}
        for _, record in chosen:
            for entry in record[name]:
                table[key(entry)] = entry  # an entry seen before keeps its place
        merged[name] = list(table.values())
    for _, record in chosen:
        merged["results"].update(record["results"])
    return merged


def run_folder(path):
    """The run folder of a path from a record, or None: it must be a real run folder agentrun made
    (the record is the user's own, but the folder may have changed since)."""
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    run = Path(path)
    if run.is_symlink() or not run.is_dir() or manifest(run) is None:
        return None
    return run


class Plan:
    """What resume-all does, before it does it."""

    def __init__(self):
        self.extensions = []  # {"extension", "manifest", "id", "title", "job", "partition", "runs"}
        self.hold = []  # {"run", "folder", "partition", "time"}
        self.own = []  # {"run", "kind", "overseer"}
        self.group = []  # runs of a group chat no extension item covers
        self.batch = []  # (run, where)
        self.skipped = []  # (name, reason)
        self.unchecked = []  # (name, reason): looks cut off, but agentrun cannot vouch for it


def ext_entry(name, item, found):
    manifest_ = found.get(name, (None, None))[0]
    return {"extension": name, "manifest": manifest_, "id": item["id"], "title": item.get("title") or item["id"],
            "job": item.get("job") or "", "partition": item.get("partition") or "",
            "runs": [run for run in item.get("runs") or [] if isinstance(run, str)]}


def unreadable(error):
    return f"状態を読めませんでした（{label(error)}）"


def planned(record):
    """The plan from a stop-all record (or several, merged)."""
    plan = Plan()
    try:
        found = {extension["name"]: (extension, None) for extension in extensions.with_lifecycle()[0]}
    except ValueError:
        found = {}
    done = record.get("results") or {}
    seen = set()
    for item in record["extensions"]:
        if (item["extension"], item["id"]) in seen:
            continue
        seen.add((item["extension"], item["id"]))
        if done.get(f"extension:{item['extension']}:{item['id']}") in RESUMED:
            plan.skipped.append((item["title"], "この記録で再開済みです"))
            continue
        plan.extensions.append(ext_entry(item["extension"], item, found))
    folders = {}
    for entry in record["hold_jobs"]:
        folders[resolved(entry["folder"])] = entry
    for entry in record["sessions"]:
        try:
            plan_session(plan, entry, folders, done)
        except Exception as error:  # noqa: BLE001 - one run must not stop the others
            plan.skipped.append((Path(str(entry["run"])).name, unreadable(error)))
    plan.batch = [(Path(entry["run"]), "") for entry in record["batch"]]
    return plan


def plan_session(plan, entry, folders, done):
    if done.get(entry["run"]) in RESUMED:
        plan.skipped.append((Path(entry["run"]).name, "この記録で再開済みです"))
        return
    run = run_folder(entry["run"])
    if run is None:
        plan.skipped.append((Path(str(entry["run"])).name, "実行フォルダが見つからないか、再開できる run ではありません"))
        return
    if entry["kind"] == "hold":
        folder = entry.get("hold_folder")
        info = folders.get(resolved(folder)) if isinstance(folder, str) else None
        if info is None or not Path(folder).is_dir():
            plan.skipped.append((run.name, "確保ジョブのフォルダが見つかりません"))
            return
        if str(run.resolve()) in hold.resumed_before(Path(folder)):
            plan.skipped.append((run.name, "agentrun hold resume で再開済みです"))
            return
        plan.hold.append({"run": run, "folder": Path(folder).resolve(), "partition": info["partition"],
                          "time": info["time"]})
    else:
        plan.own.append({"run": run, "kind": entry["kind"], "overseer": overseer_of(run)[0]})


def resumed_by_records():
    """Runs an earlier resume-all resumed, from every record (resume-all also keeps a record of what
    it resumed after an unplanned end). Extension items are not taken from here: an item's ID names
    it for its whole life (a group chat's folder), and the extension leaves out by itself what was
    resumed since."""
    done = set()
    for path in records():
        try:
            record = load_record(path)
        except ValueError:
            continue
        for key, result in record["results"].items():
            if result in RESUMED and isinstance(key, str) and not key.startswith("extension:"):
                done.add(resolved(key))
    return done


def scanned():
    """The plan after an unplanned end: what looks cut off."""
    plan = Plan()
    done = resumed_by_records()
    found, _ = ext_items("stranded")
    seen = set()
    for name, (_, items) in found.items():
        for item in items:
            if (name, item["id"]) not in seen:
                seen.add((name, item["id"]))
                plan.extensions.append(ext_entry(name, item, found))
    active = {record["job"] for record in hold.holders(hold.ALL_STATES)}
    members, hold_job_ids = set(), set(active)
    for folder, record in hold.ended_folders():
        try:
            hold_job_ids.add(str(record.get("job")))
            for run in hold.entries(folder, hold.key_for(folder, hold.LOOKUP)):
                members.add(resolved(run))
            if str(record.get("job")) in active:
                continue
            interactive, batch = hold.stranded(folder)
            limit = str(record.get("time") or "")
            for run in interactive:
                plan.hold.append({"run": run, "folder": folder, "partition": str(record.get("partition") or ""),
                                  "time": "" if limit == "（上限なし）" else limit, "ended": record.get("submitted_at")})
            for run in batch:
                plan.batch.append((run, f"確保ジョブ {record.get('job')}"))
        except Exception as error:  # noqa: BLE001 - one hold folder must not stop the others
            plan.skipped.append((f"確保ジョブのフォルダ {folder}", unreadable(error)))
    jobs = active_jobs()
    steps = running_steps()
    runs, registered = candidates()
    for run in runs:
        try:
            scan_run(plan, run, jobs, steps, members, hold_job_ids, registered)
        except Exception as error:  # noqa: BLE001 - one run (written from its container, perhaps) must not stop the rest
            plan.unchecked.append((run.name, unreadable(error)))
    for items in (plan.hold, plan.own):
        for item in list(items):
            if resolved(item["run"]) in done:
                items.remove(item)
                plan.skipped.append((item["run"].name, "前の agentrun resume-all で再開済みです"))
    return plan


def scan_run(plan, run, jobs, steps, members, hold_job_ids, registered):
    """One candidate after an unplanned end: a session whose launcher died before it finished (home
    still there, no exit code, its job gone from Slurm), taken only from the launch registry."""
    if not live(run) or str(run) in members:
        return
    job = sessions.job_of(run)
    if not job or job in hold_job_ids or hold.read(run / "live/exit_code.txt"):
        return  # never started, in a hold job (above), or its launcher finished
    data = manifest(run)
    if data is None:
        return
    shared = sessions.shared(run)
    gone = job not in jobs or (shared and f"{job}.{sessions.step_of(run)}" not in steps)
    if not gone:
        return
    if is_batch(run, data, shared_run=shared):
        plan.batch.append((run, f"job {job}"))
        return
    if str(run) not in registered:
        plan.unchecked.append((run.name, "agentrun が起動を記録したセッション（~/.agentrun/active-runs）ではないので、"
                                         "再開しません（フォルダの中身だけでは確かめられません）"))
        return
    plan.own.append({"run": run, "kind": "overlap" if shared else "own", "overseer": overseer_of(run)[0]})


def narrow(plan):
    """Leave out what the core must not resume: runs an extension item resumes, group chat members,
    runs continued since, runs whose conversation runs now, and all but the newest run of each
    conversation."""
    owned = {resolved(run) for entry in plan.extensions for run in entry["runs"]}
    kept, newest, seen = [], {}, set()
    for item in plan.hold + plan.own:
        run = item["run"]
        try:
            if resolved(run) in owned or resolved(run) in seen:
                continue
            seen.add(resolved(run))
            overseer, group = overseer_of(run)
            if group:
                plan.group.append(run)
                continue
            data = manifest(run)
            if data is None:
                plan.skipped.append((run.name, "再開できる run ではありません"))
                continue
            if hold.resumed_since(run):
                plan.skipped.append((run.name, "あとの run で再開されています"))
                continue
            if data["mode"] == "assist" and not overseer:
                # Preview only. The launcher reads and verifies saved settings itself.
                launch = sessions.read_json(run / "launch.json")
                item["saved_role"] = "orchestrator" if isinstance(launch, dict) and launch.get("role") == "orchestrator" else "worker"
        except Exception as error:  # noqa: BLE001 - one run must not stop the others
            plan.skipped.append((run.name, unreadable(error)))
            continue
        kept.append((item, data))
        key = data["session_key"]
        if key not in newest or run.name > newest[key].name:
            newest[key] = run
    hold_items, own_items = [], []
    for item, data in kept:
        run = item["run"]
        if newest[data["session_key"]] != run:
            plan.skipped.append((run.name, f"同じ会話のより新しい run があります（{newest[data['session_key']].name}）"))
            continue
        try:
            busy = sessions.running_with(run, data)
        except Exception as error:  # noqa: BLE001
            plan.skipped.append((run.name, unreadable(error)))
            continue
        if busy:
            plan.skipped.append((run.name, "この会話は今動いています: " + "、".join(label(b) for b in busy)))
            continue
        (hold_items if "folder" in item else own_items).append(item)
    plan.hold, plan.own = hold_items, own_items
    return plan


def parse_switches(values):
    """{RUN: AGENT} from the --agent RUN=AGENT options (the last "=" ends RUN: a session name may hold one)."""
    wanted = {}
    for value in values:
        target, sep, agent = value.rpartition("=")
        if not sep or not target or not agent:
            raise ValueError(f"--agent は RUN=AGENT の形で指定してください: {value}")
        if agent not in sessions.MOUNTS:
            raise ValueError(f"知らないエージェントです: {agent}（使えるのは codex、claude、antigravity）")
        if wanted.get(target, agent) != agent:
            raise ValueError(f"--agent で {target} に違うエージェントを指定しています")
        wanted[target] = agent
    return wanted


def switches_for(plan, wanted):
    """{str(run): agent} of the planned sessions that start anew with another agent (resume --agent).
    RUN is the run ID as listed (or the run's folder), or the session's name when one planned session
    has it. Raises before anything starts when RUN names nothing planned, a group chat's member (or
    another run an extension resumes), a run that cannot start anew, or a run named twice with different
    agents; AGENT equal to the run's own leaves a plain resume."""
    windows = [item["run"] for item in plan.hold + plan.own]

    def ids(run):
        data = manifest(run) or {}
        return {run.name, str(run), data.get("run_id")}

    switches, asked = {}, {}
    for target, agent in wanted.items():
        found = [run for run in windows if target in ids(run)]
        if len(found) > 1:
            raise ValueError(f"{target} に当たるセッションが複数あります。run のフォルダのパスで指定してください: "
                             + "、".join(str(run) for run in found))
        if not found:
            found = [run for run in windows if run_names.get(run) == target]
            if len(found) > 1:
                raise ValueError(f"名前が「{target}」のセッションが複数あります。run ID で指定してください: "
                                 + "、".join(run.name for run in found))
        if not found:
            # Group chat members: left out by narrow, or listed in an extension's item (the group chat's).
            owned = plan.group + [Path(run) for entry in plan.extensions for run in entry["runs"]]
            for run in owned:
                if target in ids(run) or run_names.get(run) == target:
                    if overseer_of(run)[1]:
                        raise ValueError(f"{target} はグループチャットのメンバーなので、エージェントを切り替えられません"
                                         "（グループチャットの拡張 agentrun group で操作してください）")
                    raise ValueError(f"{target} は拡張が再開するセッションなので、エージェントを切り替えられません")
            raise ValueError(f"--agent の {target} は、再開する対話セッションの一覧にありません"
                             "（--agent を付けずに agentrun resume-all --dry-run で一覧を見て、"
                             "run ID かセッションの名前で指定してください）")
        run = found[0]
        data = manifest(run)
        if data is None:
            raise ValueError(f"{run.name} は再開できる run ではありません")
        # Every request is remembered, the run's own agent too: a run named twice must get one agent.
        if asked.setdefault(str(run), agent) != agent:
            raise ValueError(f"--agent で {run.name} に違うエージェントを指定しています")
        if agent == data["agent"]:
            continue  # a plain resume, as agentrun resume --agent with the run's own agent
        if data["mode"] != "assist":
            raise ValueError(f"{run.name} は {data['mode']} の run です。エージェントを切り替えられるのは、"
                             "対話（assist）と監督セッションの run だけです")
        switches[str(run)] = agent
    return switches


def switchable(with_role=False):
    """For the wizard: the sessions a plain resume-all would resume now that may start anew with another
    agent (not group chat members, which narrow leaves out). Optionally include the role before the listing."""
    with contextlib.redirect_stdout(sys.stderr):  # stdout holds the rows only (the wizard reads each line)
        chosen = open_records()
        plan = narrow(planned(merge(chosen) if len(chosen) > 1 else chosen[0][1]) if chosen else scanned())
    for item in plan.hold + plan.own:
        data = manifest(item["run"])
        if data is not None and data["mode"] == "assist":
            fields = [str(item["run"]), data["agent"]]
            if with_role:
                fields.append(item.get("saved_role", "overseer"))
            print("\t".join([*fields, label(describe(item["run"]))]))
    return 0


def show_switches(plan, switches, names):
    if not switches:
        return
    print(f"エージェントを切り替えるもの {len(switches)} 件（会話は引き継がず、上の設定で新しい会話を始めます）:")
    for item in plan.hold + plan.own:
        run = item["run"]
        if str(run) in switches:
            before = (manifest(run) or {}).get("agent", "?")
            print(text(f"  - [{names[str(run)]}] {run.name}: {before} → {switches[str(run)]}"))


def show_resume_plan(plan, names):
    def description(item):
        role = item.get("role_override", item.get("saved_role"))
        return describe(item["run"]) + (f"  [role: {role}]" if role else "")

    if plan.extensions:
        print(f"拡張が再開するもの {len(plan.extensions)} 件（拡張に再開してもらいます）:")
        ext_lines(plan.extensions)
    if plan.hold:
        print(f"確保ジョブで動いていた対話セッション {len(plan.hold)} 件（同じパーティションの確保ジョブで再開します）:")
        for item in plan.hold:
            ended = f"（最終更新 {last_seen(item['run'])}）"
            print(text(f"  - [{names[str(item['run'])]}] {description(item)}  partition={item['partition'] or '既定'}"
                       f"{ended}"))
    own = [item for item in plan.own if item["kind"] == "own"]
    overlap = [item for item in plan.own if item["kind"] == "overlap"]
    if own:
        print(f"専用のジョブで動いていた対話セッション {len(own)} 件（保存した設定で、専用のジョブで再開します）:")
        for item in own:
            kind = "監督セッション  " if item["overseer"] else ""
            print(text(f"  - [{names[str(item['run'])]}] {kind}{description(item)}（最終更新 {last_seen(item['run'])}）"))
    if overlap:
        print(f"ほかのジョブに overlap していた対話セッション {len(overlap)} 件（重ねた先のジョブは記録していないので、元のジョブがまだ動いていても専用のジョブで再開します。"
              "CPU・GPU・パーティションは保存されていないので、既定の値になります）:")
        for item in overlap:
            kind = "監督セッション  " if item["overseer"] else ""
            print(text(f"  - [{names[str(item['run'])]}] {kind}{description(item)}（最終更新 {last_seen(item['run'])}）"))
    if any(item.get("role_override", item.get("saved_role")) == "orchestrator" for item in plan.hold + plan.own):
        print("Orchestrator モードでは、他の CLI に作業内容やファイルを送り、各社の利用枠を消費します。")
    if plan.group:
        print("グループチャットのセッション（agentrun group resume で再開します）:")
        for run in plan.group:
            print(text(f"  - {describe(run)}"))
    if plan.batch:
        print(f"一括実行（--submit）{len(plan.batch)} 件（再開しません。必要なら agentrun resume RUN_ID で対話として再開できます）:")
        for run, where in plan.batch:
            print(text(f"  - {run.name}（{run.parent.parent}{'、' + where if where else ''}）"))
    if plan.skipped:
        print("再開しないもの:")
        for name, reason in plan.skipped:
            print(text(f"  - {name}: {reason}"))
    unchecked_lines(plan.unchecked, "再開しません")


def hold_jobs_for(plan):
    """{partition: running hold job} for the hold sessions and the extension items; "" when waiting
    for one stopped (the caller stops there)."""
    needs = []
    for item in plan.hold:
        needs.append((item["partition"], item["time"], item["folder"].parent))
    for entry in plan.extensions:
        needs.append((entry["partition"], "", None))
    chosen = {}
    # A partition named first: an item whose partition is unknown ("") goes into any of them.
    for partition, limit, base in sorted(needs, key=lambda need: need[0] == ""):
        if partition in chosen:
            continue
        if partition == "" and chosen:
            chosen[""] = next(iter(chosen.values()))
            continue
        job = hold.ensure_hold_job(partition, limit, base=base, again="agentrun resume-all")
        if not job:
            return None
        chosen[partition] = job
    return chosen


def mark_resumed(folder, runs, job):
    """Add RUNS to an ended hold job's resumed.json, as hold resume does: a later hold resume leaves them."""
    try:
        done = hold.resumed_before(folder)
        done.update(runs)
        safe_files.write(folder / "resumed.json", json.dumps({"runs": sorted(done), "job": job}) + "\n", folder,
                         mode=0o644)
    except (OSError, ValueError):
        pass


@contextlib.contextmanager
def resume_lock():
    """One resume-all at a time, from choosing what to resume until the record says it was."""
    import fcntl
    with (record_dir() / "resume.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("別の agentrun resume-all が再開しているところです") from None
        yield


def resume_all(choice="", scan=False, yes=False, attach=True, dry_run=False, switches=None, role=None):
    """SWITCHES: {RUN: AGENT} of resume-all's --agent options (parse_switches)."""
    if not shutil.which("tmux"):
        raise ValueError("tmux が見つかりません。ログインノードに tmux が必要です")
    running_jobs()  # Slurm must answer: what is cut off is judged from it
    if dry_run:
        rc, first = resume_from(choice, scan, yes, dry_run, switches or {}, role)
    else:
        # Held from before the record is chosen until it says what was resumed: a second resume-all
        # (the wizard, another terminal) waiting at its prompt can never resume the same things again.
        with resume_lock():
            rc, first = resume_from(choice, scan, yes, dry_run, switches or {}, role)
    if first is None:
        return rc
    if not attach or not sys.stdin.isatty():
        print(f"agentrun attach（または tmux attach -t {tmux_windows.SESSION}）で開きます。")
        return rc
    entered = tmux_windows.enter(first)
    return rc or entered


def resume_from(choice, scan, yes, dry_run, wanted, role=None):
    """Choose, show, confirm and resume; returns (exit code, first new window or None). WANTED: {RUN: AGENT}."""
    chosen = []
    if choice:
        path = Path(choice).expanduser().absolute()
        chosen = [(path, load_record(path))]
    elif not scan:
        chosen = open_records()
    if chosen:
        for path, record in chosen:
            stopped = when(record.get("stopped_at")) if record.get("stopped_at") else "?"
            print(text(f"stop-all の記録から再開します: {path}（{stopped} に止めたもの）"))
            if record.get("resumed_at") is not None:
                print(text(f"  （この記録は {when(record['resumed_at'])} に一度再開しています。再開済みのものは除きます）"))
        if len(chosen) > 1:
            print(f"（まだ再開していない記録が {len(chosen)} 件あるので、古い順にまとめて再開します。同じものは 1 度だけです）")
        plan = planned(merge(chosen) if len(chosen) > 1 else chosen[0][1])
    else:
        print("stop-all の記録がない（または --scan）ので、途中で切れたように見えるセッションを探しました"
              "（計画外の停止のあとなど）。日時を見て確かめてください。")
        plan = scanned()
    plan = narrow(plan)
    switches = switches_for(plan, wanted)
    windows = plan.hold + plan.own
    if role:
        eligible = [item for item in windows if "saved_role" in item]
        for item in eligible:
            item["role_override"] = role
        if not eligible:
            print("--role の対象になる通常の対話セッションはありません。")
    names = dict(zip((str(item["run"]) for item in windows),
                     hold.window_names([item["run"] for item in windows], switches)))
    show_resume_plan(plan, names)
    show_switches(plan, switches, names)
    if not windows and not plan.extensions:
        print("再開するものはありません。")
        if not dry_run:
            now = time.time()
            for path, record in chosen:
                if record.get("resumed_at") is None:
                    record["resumed_at"] = now
                    write_record(path, record)
        return 0, None
    if dry_run:
        print("（--dry-run: 何も再開せず、記録も変えません）")
        return 0, None
    if not confirm("確保ジョブを用意して、上のものを再開しますか？", yes):
        print("再開しませんでした。")
        return 0, None
    rc, first, results = open_all(plan, names, switches)
    if rc == 2:
        return 1, None  # no hold job: nothing was opened, the record stays as it was
    now = time.time()
    if chosen:
        for path, record in chosen:
            record["resumed_at"] = now
            merged = dict(record.get("results") or {})
            merged.update(results)
            record["results"] = merged
            write_record(path, record)
    else:
        # What this resume-all resumed after an unplanned end (a later one leaves them: resumed_since).
        folders = {}
        for item in plan.hold:
            folders.setdefault(str(item["folder"]), {"job": "", "partition": item["partition"], "time": item["time"],
                                                     "folder": str(item["folder"])})
        scan_record = {"version": VERSION, "mode": "scan", "stopped_at": None, "resumed_at": now,
                       "hold_jobs": list(folders.values()),
                       "sessions": [{"run": str(item["run"]), "kind": "hold" if "folder" in item else item["kind"],
                                     "job": "", "hold_folder": str(item["folder"]) if "folder" in item else None,
                                     "overseer": item.get("overseer", False)} for item in windows],
                       "extensions": [{key: entry[key] for key in ("extension", "id", "title", "job", "partition",
                                                                   "runs")} for entry in plan.extensions],
                       "batch": [], "results": results}
        write_record(new_record_path(record_dir()), scan_record)
    return rc, first


def resumed_meanwhile(run, folder=None):
    """Why RUN must not be resumed now, or "": checked again right before its window opens (another
    resume, agentrun hold resume or a resume by hand may have continued it since the plan was made)."""
    if folder is not None and str(run.resolve()) in hold.resumed_before(folder):
        return "ほかの再開（agentrun hold resume など）で再開済みです"
    if hold.resumed_since(run):
        return "あとの run で再開されています"
    data = manifest(run)
    if data is None:
        return "再開できる run ではありません"
    busy = sessions.running_with(run, data)
    if busy:
        return "この会話は今動いています: " + "、".join(label(b) for b in busy)
    return ""


def open_all(plan, names, switches=None):
    """Hold jobs, then the extensions' items, then one window per session. Returns (exit code, first
    window or None, results): 2 when no hold job could be had (nothing was opened). SWITCHES: {str(run):
    agent} of the sessions that start anew with another agent (switches_for)."""
    switches = switches or {}

    def window_options(item):
        options = []
        agent = switches.get(str(item["run"]))
        if agent:
            options += ["--agent", agent]
        if "role_override" in item:
            options += ["--role", item["role_override"]]
        return options

    results, failed = {}, False
    jobs = {}
    if plan.hold or plan.extensions:
        jobs = hold_jobs_for(plan)
        if jobs is None:
            print("確保ジョブが用意できなかったので、ここで止めます（何も再開していません）。"
                  "確保ジョブが動き始めてから、もう一度 agentrun resume-all を実行してください。")
            return 2, None, results
    # The extensions first: their sessions must not be resumed on their own by anything else.
    by_job = {}
    for entry in plan.extensions:
        by_job.setdefault((entry["extension"], jobs.get(entry["partition"], "")), []).append(entry)
    for (name, job), entries in by_job.items():
        print(f"\n拡張 {name} の {len(entries)} 件を確保ジョブ {job} で再開します。")
        keys = ["extension:" + name + ":" + entry["id"] for entry in entries]
        try:
            extension = entries[0]["manifest"]
            if extension is None:
                raise ValueError(f"拡張 {name} が登録されていないか、lifecycle がありません（agentrun extension list で確認できます）")
            rc, _ = extensions.run_lifecycle(extension, "resume", ["--overlap", job, *[e["id"] for e in entries]],
                                             hold.ROOT, launcher(), echo=lambda line: print("  " + text(line), flush=True))
            if rc != 0:
                raise ValueError(f"再開できなかったものがあります（exit {rc}）")
            results.update((key, "resumed") for key in keys)
            mark_extension_runs(entries, job)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"拡張 {name}: {label(error)}")
            results.update((key, "failed: " + label(error)) for key in keys)
            failed = True
    first, index = None, 0
    windows = plan.hold + plan.own
    if windows:
        taken = hold.tmux_names()
        finished = tmux_windows.finished_panes(item["run"] for item in windows)

        def reopen(run, job, words, **options):
            nonlocal taken
            previous = finished.get(os.path.realpath(run), [])
            # Reuse the old label without accumulating -2, -3, ... on every resume.
            reserved = taken - {name for _, _, name in previous}
            [created] = hold.open_resume_windows([run], job, start=index, names=[names[str(run)]], taken=reserved,
                                                words=lambda _: words, **options)
            tmux_windows.close_finished(previous)
            taken = reserved
            return created

        print()
        by_folder = {}
        for item in plan.hold:
            by_folder.setdefault(item["folder"], []).append(item)
        for folder, items in by_folder.items():
            job = jobs[items[0]["partition"]]
            try:
                hold.remove_old_scripts(folder)
                with hold.resume_lock(folder):
                    for item in items:
                        run = item["run"]
                        try:
                            # Checked again under the hold job's lock, as hold resume chooses under it.
                            reason = resumed_meanwhile(run, folder)
                            if reason:
                                print(text(f"{run.name} は再開しませんでした: {reason}"))
                                results[str(run)] = "already resumed"
                                continue
                            words = ["resume", run.name, "--overlap", job, *window_options(item)]
                            created = reopen(run, job, words, folder=folder)
                            first = first or created
                            index += 1
                            results[str(run)] = "resumed"
                        except Exception as error:  # noqa: BLE001 - the other windows still open
                            print(f"{run.name} の窓を作れませんでした: {label(error)}")
                            results[str(run)] = "failed: " + label(error)
                            failed = True
            except ValueError as error:  # another hold resume holds the lock
                print(f"確保ジョブのフォルダ {folder}: {label(error)}")
                for item in items:
                    results[str(item["run"])] = "failed: " + label(error)
                failed = True
        scripts = hold.private_dir("stop-all", "windows")
        for item in plan.own:
            run = item["run"]
            # A plain resume, as hold resume's windows: the launcher decides itself whether the run
            # resumes as an overseer, and asks first when it cannot trust what the run's folder says.
            words = ["resume", str(run), "--no-hold", *window_options(item)]
            try:
                reason = resumed_meanwhile(run)
                if reason:
                    print(text(f"{run.name} は再開しませんでした: {reason}"))
                    results[str(run)] = "already resumed"
                    continue
                created = reopen(run, "", words, scripts=scripts)
                first = first or created
                index += 1
                results[str(run)] = "resumed"
            except Exception as error:  # noqa: BLE001 - the other windows still open
                print(f"{run.name} の窓を作れませんでした: {label(error)}")
                results[str(run)] = "failed: " + label(error)
                failed = True
        if index:
            print(f"tmux のセッション {tmux_windows.SESSION} に {index} 個の窓を作りました（窓の切り替えは "
                  f"Ctrl-b n / Ctrl-b w かタブのクリック、抜けるのは Ctrl-b d、戻るのは agentrun attach）。")
    return (1 if failed else 0), first, results


def mark_extension_runs(entries, job):
    """The runs an extension resumed go into the resumed.json of the ended hold job they were in, as
    hold resume would note them: a later agentrun hold resume does not resume them on their own."""
    wanted = {entry["job"] for entry in entries if entry["job"] and entry["runs"]}
    if not wanted:
        return
    by_job = {}
    for folder, record in hold.ended_folders():
        by_job.setdefault(str(record.get("job")), folder)
    for entry in entries:
        folder = by_job.get(entry["job"]) if entry["job"] else None
        if folder is not None and entry["runs"]:
            mark_resumed(folder, [resolved(run) for run in entry["runs"]], job)


# ---------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)
    p = sub.add_parser("stop", prog="agentrun stop-all")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--wait", type=int, default=900, metavar="SECONDS")
    p = sub.add_parser("resume", prog="agentrun resume-all")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--no-attach", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--from", dest="choice", default="", metavar="RECORD")
    p.add_argument("--scan", action="store_true")
    p.add_argument("--agent", dest="switches", action="append", default=[], metavar="RUN=AGENT",
                   help="start that session anew with AGENT (run ID or session name; repeatable)")
    p.add_argument("--role", choices=("orchestrator", "worker"),
                   help="override the saved role of all ordinary interactive assist sessions")
    sub.add_parser("switchable").add_argument("--with-role", action="store_true")
    args = parser.parse_args(argv)
    if args.action == "switchable":
        return switchable(args.with_role)
    if args.action == "stop":
        if args.wait < 0:
            raise ValueError("--wait には 0 以上の秒数を指定してください")
        return stop_all(args.yes, args.dry_run, args.wait)
    if args.choice and args.scan:
        raise ValueError("--from と --scan は一緒に指定できません")
    return resume_all(args.choice, args.scan, args.yes, attach=not args.no_attach, dry_run=args.dry_run,
                      switches=parse_switches(args.switches), role=args.role)


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    name = {"stop": "stop-all", "resume": "resume-all"}.get(action, "all_sessions")
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError) as error:
        print(name + ": " + label(str(error)), file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        print("\n中断しました。", file=sys.stderr)
        sys.exit(130)
