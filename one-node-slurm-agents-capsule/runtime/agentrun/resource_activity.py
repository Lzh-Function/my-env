"""Aggregate activity in the capsule PID namespace. No command text leaves a hook."""
import hashlib
import json
import os
import time

import inbox
import resource_policy as policy
import safe_files

SHELLS = "live/.resource-shells.json"
TTL = 30 * 60  # stale unmatched Pre hooks, independent of the workspace lease


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:24]


def _active(run):
    try:
        raw = policy.load(run, SHELLS, 16384)
        return {key: at for key, at in raw.items() if len(key) == 48 and policy.fresh(at, TTL)}
    except (OSError, ValueError, OverflowError, RecursionError):
        return {}


def _update(run, payload, before):
    if (os.environ.get("AGENTRUN_SHARED_JOB") != "1" or payload.get("agent_id")
            or os.environ.get("AGENTRUN_ROLE") not in ("worker", "orchestrator")):
        return
    if before is not None and payload.get("tool_name") != "Bash":
        return
    session = _digest(payload.get("session_id"))
    # Some CLIs omit the tool-use ID. Store only a digest locally for matching.
    ident = session + _digest(payload.get("tool_use_id") or (payload.get("tool_input") or {}).get("command"))
    with inbox.listener(run / "live", ".resource-shells.lock") as locked:
        if not locked:
            return
        active = _active(run)
        if before is None:
            active = {key: value for key, value in active.items() if not key.startswith(session)}
        elif before and len(active) < 128:
            active[ident] = time.time()
        else:
            active.pop(ident, None)
        safe_files.write(run / SHELLS, json.dumps(active), run, create_dirs=False)


def mark(run, payload, before):
    try:
        _update(run, payload, before)
    except Exception:  # a missing record must never deny an already allowed shell or leak its lease
        pass


def clear(run, payload):
    mark(run, payload, None)


def publish(live, active):
    """Called by the capsule's existing watcher. It already checks procwatch PID identities."""
    if os.environ.get("AGENTRUN_SHARED_JOB") != "1":
        return
    try:
        run = live.parent
        data = dict(at=time.time(), foreground=len(_active(run)),
                    processes=sum(row["kind"] == "process" for row in active),
                    delegates=sum(row["kind"] in ("task", "delegate", "review")
                                  and row["status"] in ("running", "installing", "reviewing") for row in active))
        safe_files.write(run / policy.ACTIVITY, json.dumps(data), run, create_dirs=False)
    except Exception:  # preserve delivery of notifications even on a full filesystem
        pass
