"""Prefer a verified event listener. Keep a bounded run-local fallback for interactive parents.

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
import plan_store
import safe_files
from shared_lease import verification_available

WORK = ".parent-work"
REQUEST = ".parent-wait.json"
TASK = re.compile(r"t-[0-9a-f]{20}")
REVIEW = re.compile(r"review-[0-9a-f]{32}")
ACTIVE = {"queued", "installing", "running", "waiting", "execution_done", "review_queued", "reviewing",
          "cancelling", "prepared"}
CHECK_SECONDS = 2
HEARTBEAT = 300
RESEARCH = ("literature", "data_only")


def kind(ident):
    if isinstance(ident, str):
        if TASK.fullmatch(ident):
            return "task"
        if inbox.DELEGATION_ID.fullmatch(ident):
            return "delegate"
        if REVIEW.fullmatch(ident):
            return "review"
    return None


def publish(live, ident, status, message_id=None, *, depends_on=(), plan_id=None, research=None):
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
        if plan_id is not None:
            mark["plan_id"] = plan_id
        if research in RESEARCH:
            mark["research"] = research
        if status == "waiting":
            mark["depends_on"] = list(depends_on)
        safe_files.write(live / WORK / ident, json.dumps(mark), live)
    except (OSError, ValueError, IndexError):
        pass


def retrieved(live, ident):
    """Close the current service-owned mark only after a successful read of its final result."""
    if kind(ident):
        mark = inbox.read_mark(live, WORK + "/" + ident)
        if isinstance(mark, dict):
            inbox.result_read(live, mark.get("message_id"))
        publish(live, ident, None)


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
        item = {"kind": source, "id": ident, "status": status, "active": active, "at": mark["at"],
                "depends_on": dependencies, "message_id": mark.get("message_id"), "service_alive": alive}
        if source == "task" and isinstance(mark.get("plan_id"), str) and plan_store.NAME.fullmatch(mark["plan_id"]):
            item["plan_id"] = mark["plan_id"]
        if source == "task" and mark.get("research") in RESEARCH:
            item["research"] = mark["research"]
        yield item


def processes(live, settled=None, *, note_seen=False):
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
                    if note_seen:
                        inbox.process_read(live, record, status)
                continue
            ended = inbox.moment(record.get("ended_epoch"))
            yield {"kind": "process", "id": name, "status": status, "active": status == "running",
                   "at": ended or started, "started_epoch": started, "ended_epoch": ended,
                   "exit_code": record.get("exit_code"), "signal": record.get("signal"),
                   "supervisor": record.get("supervisor_pid"), "ticks": record.get("supervisor_ticks"),
                   "message_id": record.get("notification_id"), "legacy": "notification_id" not in record}
        except (OSError, ValueError, RecursionError, OverflowError):
            continue


def snapshot(live, settled=None, *, note_seen=False):
    active, ready, dependencies = [], [], []
    for item in (*work(live), *processes(live, settled, note_seen=note_seen)):
        if item["status"] == "waiting":
            dependencies.append(item)
        elif item["active"]:
            active.append(item)
        else:
            ready.append(item)
    # An already-read prerequisite can still be waiting for the parent's confirmation.
    # Point to the blocked part of the graph even when independent plans are running.
    tracked = {item["id"] for item in active + ready + dependencies if item["kind"] == "task"}
    untracked = [item for item in dependencies if tracked.isdisjoint(item["depends_on"])]
    if untracked and not os.path.lexists(live.parent / "orchestration/quarantine"):
        research = set(plan_store.digest(live.parent).get("independent_ids", ()))
        available = verification_available(live.parent)
        for item in untracked:
            if not research.isdisjoint(item["depends_on"]):
                item["pending_research"] = True
                ready.append(item)
            elif available:
                ready.append(item)
    plan_store.prioritize(live.parent, ready)
    return active, ready


def public(items):
    return [{k: item[k] for k in ("kind", "id", "status", "plan_id", "research", "exit_code", "signal")
             if item.get(k) is not None}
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
            # The route may have recovered while this explicit foreground wait was running.
            # Avoid another model round trip every five minutes on a healthy idle connection.
            action = "await_notice" if inbox.event_delivery(live) else "wait_again"
        else:
            initial = current
            time.sleep(min(remaining, CHECK_SECONDS))
            continue
        return {"active": public(active), "attention": public(ready), "inbox_pending": pending,
                "timed_out": action in ("wait_again", "await_notice"), "next_action": action}


def stop_action(live):
    """Return a continuation or the job count for a silent handoff to a live listener.

    Never park on a stale route, nor while an unobserved result needs attention.
    The fallback is a response to a Stop event, never a timer that starts a new turn.
    """
    active, ready = snapshot(live)
    orchestrator = os.environ.get("AGENTRUN_ROLE") == "orchestrator"
    if orchestrator:
        # An explicit wait may return the waiting task. At Stop the plan reminder
        # already names the exact prerequisite once, even during a file write.
        ready = [item for item in ready if not item.get("pending_research")]
    if not active and not ready:
        return None, 0
    if active and not ready:
        if inbox.event_delivery(live):
            return None, len(active)
        if orchestrator and plan_store.digest(live.parent).get("independent_count"):
            # When the listener is down a fallback wait could otherwise delay an
            # actionable decision by a full heartbeat. Offer it first, once.
            from parent_context import before_finish

            if decision := before_finish(live.parent, {}, parked=True):
                return decision, 0
    items = ready or active
    fingerprint = hashlib.sha256(json.dumps([(i["kind"], i["id"], i["status"], i["at"])
                                              for i in items]).encode()).hexdigest()
    last = inbox.read_mark(live, REQUEST)
    now = time.time()
    if (isinstance(last, dict) and last.get("key") == fingerprint
            and 0 <= now - inbox.moment(last.get("at")) < HEARTBEAT):
        return None, 0
    try:
        inbox.write_json(live / REQUEST, {"key": fingerprint, "at": now})
    except OSError:
        return None, 0
    ids = ", ".join(f"{i['kind']} {i['id']} ({i['status']})"
                    + (f" [{i['research']}]" if i.get("research") else "")
                    + (f" [plan={i['plan_id']}]" if i.get("plan_id") else "") for i in items[:20])
    if ready:
        if all(item["status"] == "waiting" for item in ready):
            return ("Waiting on prerequisites. " + ids + ". Check the plan for pending decisions. "
                    "Do not fetch results for waiting tasks. Verify files before confirming prerequisites. "
                    "If workspace_busy defer until the writer finishes."), 0
        hint = ("Literature and data_only evidence can be checked without a workspace lease. "
                if any(item.get("research") for item in ready) else "")
        return ("Background work needs attention. " + ids + ". Check these results now with agent-delegate "
                "task-result (task), agent-delegate result (delegate), agent-review status (review), "
                "or procwatch status (process, use agent-delegate process in orchestrator mode). "
                "For waiting check dependency status. For service_lost inspect state before any retry. "
                "Never resubmit or approve from a notification. Defer workspace file checks while busy. "
                + hint + "Report the outcome and continue the user's work."), 0
    return ("Automatic delivery is not confirmed. Background work is still running. " + ids
            + ". Continue independent work. If waiting for results, "
            "run `agent-delegate wait-any --timeout 300` alone in the foreground "
            "with a tool timeout above 300 seconds. This wakes on any change without a workspace lease. "
            "On await_notice end the turn. On wait_again check for input and repeat only if needed. "
            "No Monitor, sleep loops or status polling. If asked to leave work in the background or stop, "
            "end the turn."), 0
