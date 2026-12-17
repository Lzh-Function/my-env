"""A bounded, run-local wait for interactive parents, independent of any service socket or PTY.

Services publish small indicators alongside the inbox. Each indicator has one writer under the
service's existing lock. The parent can see a result even if its notice was lost or already claimed.
The wait itself never claims notifications, opens logs, or accepts a result.
"""

import hashlib
import json
import os
import re
import time
from pathlib import Path

import inbox
import parent_process
import safe_files

WORK = ".parent-work"
REQUEST = ".parent-wait.json"
TASK = re.compile(r"t-[0-9a-f]{20}")
REVIEW = re.compile(r"review-[0-9a-f]{32}")
ACTIVE = {"queued", "installing", "running", "waiting", "execution_done", "review_queued", "reviewing",
          "cancelling", "prepared"}
CHECK_SECONDS = 2
HEARTBEAT = 300


def kind(ident):
    if isinstance(ident, str):
        if TASK.fullmatch(ident):
            return "task"
        if inbox.DELEGATION_ID.fullmatch(ident):
            return "delegate"
        if REVIEW.fullmatch(ident):
            return "review"
    return None


def publish(live, ident, status, message_id=None, *, depends_on=()):
    """Best effort only. Never let notification bookkeeping affect work or workspace ownership."""
    if not kind(ident):
        return
    try:
        if status is None:
            fd = safe_files.open_dir(live, (WORK,))
            try:
                os.unlink(ident, dir_fd=fd)
            finally:
                os.close(fd)
            return
        pid = os.getpid()
        ticks = int(Path("/proc/self/stat").read_bytes().rsplit(b")", 1)[1].split()[19])
        mark = {"status": status, "at": time.time(), "pid": pid, "ticks": ticks, "message_id": message_id}
        if status == "waiting":
            mark["depends_on"] = list(depends_on)
        safe_files.write(live / WORK / ident, json.dumps(mark), live)
    except (OSError, ValueError, IndexError):
        pass


def entries(live, folder):
    try:
        fd = safe_files.open_dir(live, (folder,))
        try:
            return sorted(os.listdir(fd))
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return []


def work(live):
    for ident in entries(live, WORK):
        source = kind(ident)
        if not source:
            continue
        mark = inbox.read_mark(live, WORK + "/" + ident)
        if not isinstance(mark, dict) or not inbox.moment(mark.get("at")):
            continue
        status = mark.get("status")
        if not isinstance(status, str) or (status not in ACTIVE and status not in inbox.OUTCOMES):
            continue
        active = status in ACTIVE
        alive = parent_process._alive(mark.get("pid"), mark.get("ticks"))
        if active and not alive:
            status, active = "service_lost", False
        deps = mark.get("depends_on")
        dependencies = [key for key in deps if kind(key) == "task"] if isinstance(deps, list) else []
        yield {"kind": source, "id": ident, "status": status, "active": active, "at": mark["at"],
               "depends_on": dependencies, "message_id": mark.get("message_id"), "service_alive": alive}


def processes(live, settled=None):
    # Only the parent's default record directory. No paths from a record, log reads, or nested jobs.
    files = entries(live, "processes")
    if settled:
        for old in settled.keys() - set(files):
            del settled[old]
    for filename in files:
        if not filename.endswith(".json"):
            continue
        name = filename[:-5]
        try:
            # procwatch atomically replaces the record on every update, including name reuse.
            # Avoid rereading all old commands every two seconds. Never cache a running PID.
            if settled is not None:
                info = (live / "processes" / filename).lstat()
                signature = (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size)
                if settled.get(filename) == signature:
                    continue
            record = parent_process._record(live.parent, name)
            started = inbox.moment(record.get("started_epoch"))
            if not started:
                continue
            status = parent_process._status(record)
            generation = parent_process.generation(record)
            if record.get("seen") is True or (
                    status != "running" and inbox.read_mark(live, ".process-checked/" + name) == generation):
                if settled is not None:
                    settled[filename] = signature
                continue
            ended = inbox.moment(record.get("ended_epoch"))
            yield {"kind": "process", "id": name, "status": status, "active": status == "running",
                   "at": ended or started, "started_epoch": started, "ended_epoch": ended,
                   "exit_code": record.get("exit_code"), "signal": record.get("signal"),
                   "supervisor": record.get("supervisor_pid"), "ticks": record.get("supervisor_ticks"),
                   "message_id": record.get("notification_id"), "legacy": "notification_id" not in record}
        except (OSError, ValueError, RecursionError, OverflowError):
            continue


def snapshot(live, settled=None):
    active, ready, dependencies = [], [], []
    for item in (*work(live), *processes(live, settled)):
        if item["status"] == "waiting":
            dependencies.append(item)
        elif item["active"]:
            active.append(item)
        else:
            ready.append(item)
    # An already-read prerequisite can still be waiting for the parent's confirmation.
    # Point to the blocked part of the graph even when independent plans are running.
    tracked = {item["id"] for item in active + ready + dependencies if item["kind"] == "task"}
    ready.extend(item for item in dependencies if tracked.isdisjoint(item["depends_on"]))
    return active, ready


def public(items):
    return [{k: item[k] for k in ("kind", "id", "status", "exit_code", "signal") if item.get(k) is not None}
            for item in items]


def wait(live, timeout=HEARTBEAT):
    """Listen across work types. Return on the first change or message, including a user message."""
    if type(timeout) is not int or not 1 <= timeout <= 540:
        raise ValueError("Expected a timeout of 1-540 seconds")
    deadline = time.monotonic() + timeout
    initial = None
    settled = {}
    while True:
        active, ready = snapshot(live, settled)
        pending = any(inbox.read(path) for path in inbox.pending(live))
        # Routine queued -> running -> reviewing transitions need no model request.
        current = [(i["kind"], i["id"], i.get("started_epoch")) for i in active]
        remaining = deadline - time.monotonic()
        if ready or pending or not active or (initial is not None and initial != current):
            action = "inspect" if ready or pending else ("changed" if active else "idle")
        elif remaining <= 0:
            action = "wait_again"
        else:
            initial = current
            time.sleep(min(remaining, CHECK_SECONDS))
            continue
        return {"active": public(active), "attention": public(ready), "inbox_pending": pending,
                "timed_out": action == "wait_again", "next_action": action}


def stop_instruction(live):
    """One continuation per change. An ignored instruction must never cause a tight Stop loop."""
    active, ready = snapshot(live)
    if not active and not ready:
        return None
    items = ready or active
    fingerprint = hashlib.sha256(json.dumps([(i["kind"], i["id"], i["status"], i["at"])
                                              for i in items]).encode()).hexdigest()
    last = inbox.read_mark(live, REQUEST)
    now = time.time()
    if (isinstance(last, dict) and last.get("key") == fingerprint
            and 0 <= now - inbox.moment(last.get("at")) < HEARTBEAT):
        return None
    try:
        inbox.write_json(live / REQUEST, {"key": fingerprint, "at": now})
    except OSError:
        return None
    ids = ", ".join(f"{i['kind']} {i['id']} ({i['status']})" for i in items[:20])
    if ready:
        return ("Background work needs attention. " + ids + ". Check these results now with agent-delegate "
                "task-result (task), agent-delegate result (delegate), agent-review status (review), "
                "or procwatch status (process, use agent-delegate process in orchestrator mode). "
                "For waiting check dependency status. For service_lost inspect state before any retry. "
                "Never resubmit or approve from a notification. Report the outcome and continue the user's work.")
    return ("Background work is still running. " + ids + ". Continue independent work. If waiting for results, "
            "run `agent-delegate wait-any --timeout 300` alone in the foreground "
            "with a tool timeout above 300 seconds. This wakes on any change without a workspace lease. "
            "On wait_again check for new input and repeat only while needed. Do not use Monitor, sleep loops "
            "or status polling. If the user wanted the work left in the background or asked to stop, end the turn.")
