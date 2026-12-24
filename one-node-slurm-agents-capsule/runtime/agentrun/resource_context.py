"""Passive, bounded resource hints for the existing parent hooks and child prompts.

The resource client validates the job and freshness. Only counters, numeric step
IDs and fixed labels may cross into a model prompt. Never include CLI arguments,
process names, paths or any other free text from another session.
"""

import hashlib
import math
import os
import time

import inbox
import resource_client
from resource_policy import COUNTERS, GIB, PRESSURE, STEP


MARK = ".resource-context.json"
LOCK = ".resource-context.lock"
COOLDOWN = 60
AGENTS = {"codex": "codex", "claude": "claude", "antigravity": "agy"}


def _number(value):
    return type(value) in (int, float) and 0 <= value <= 2 ** 63


def _format(value, scale=1):
    if not _number(value):
        return "?"
    # Do not advertise more headroom than the collector reported.
    truncated = math.floor(value * 10 / scale) / 10
    return "<0.1" if 0 < value and not truncated else f"{truncated:g}"


def _step(key):
    return isinstance(key, str) and STEP.fullmatch(key)


def _peers(data):
    return [(key, row) for key, row in data["steps"].items() if _step(key) and key != data["self"]]


def _pressure(data):
    pressure = data.get("pressure")
    return pressure if pressure in PRESSURE else "unknown"


def _peer_line(item):
    key, row = item
    title = "S" + key + " " + AGENTS.get(row.get("agent"), "session")
    parts = []
    for name, label in (("foreground", "shell"), ("processes", "procwatch"), ("delegates", "delegate")):
        count = row.get(name)
        if type(count) is int and 0 < count <= 1000000:
            parts.append(f"{count} {label}")
    if all(row.get(k) == 0 for k in COUNTERS):
        parts.append("no tracked commands")
    if _number(row.get("cpu_cores")):
        parts.append(_format(row["cpu_cores"]) + " cores")
    if _number(row.get("memory_used")):
        parts.append(_format(row["memory_used"], GIB) + " GiB")
    if _number(row.get("memory_reserved")) and row["memory_reserved"]:
        parts.append(_format(row["memory_reserved"], GIB) + " GiB reserved peak")
    return title + (" (" + ", ".join(parts) + ")" if parts else "")


def _gpu_line(gpu):
    owner = gpu.get("reserved_by")
    state = {True: "busy", False: "idle"}.get(gpu.get("busy"), "?")
    if _step(owner):
        state = "reserved S" + owner
    elif steps := [key for key in gpu.get("steps") or [] if _step(key)]:
        state = "busy " + ",".join("S" + key for key in steps[:3])
    return (f'GPU{_format(gpu.get("index"))} {state} {_format(gpu.get("utilization"))}% '
            f'{_format(gpu.get("memory_used"), GIB)}/{_format(gpu.get("memory_total"), GIB)} GiB')


def _lines(data, *, child=False, guide=False):
    peers = _peers(data)
    peers.sort(key=lambda p: max(p[1].get("memory_used") or 0, p[1].get("memory_reserved") or 0),
               reverse=True)
    gpus = data.get("gpus") or []
    pressure = _pressure(data)
    own = "you S" + data["self"] + ", " if _step(data.get("self")) else ""
    parts = [f'Shared job snapshot ({own}{_format(data.get("age"))}s old, advisory). '
             f'CPU {_format(data.get("cpu_cores"))}/{_format(data.get("cpu_total"))} cores. '
             f'RAM {_format(data.get("memory_used"), GIB)}/{_format(data.get("memory_total"), GIB)} GiB. '
             f'Launch headroom {_format(data.get("memory_headroom"), GIB)} GiB ({pressure}).']
    limit = 2 if child else 4
    if peers:
        parts.append("Other steps — " + " | ".join(map(_peer_line, peers[:limit]))
                     + (f" | +{len(peers)-limit}" if len(peers) > limit else ""))
    if gpus:
        parts.append("Job GPU IDs — " + " | ".join(map(_gpu_line, gpus[:limit]))
                     + (f" | +{len(gpus)-limit}" if len(gpus) > limit else ""))
    if pressure in ("low", "critical"):
        parts.append("Memory pressure. Defer heavy starts or reduce parallelism. Light work and cleanup can continue.")
    if child:
        parts.append("Use only your assigned devices and keep checks small.")
    else:
        parts.append("Check agent-resources before heavy work.")
        if guide and os.environ.get("PROCWATCH_DIR"):  # set by the procwatch extension
            parts.append("Example reservation `procwatch start NAME --ram 8G --gpu auto -- COMMAND`. "
                         "Estimate peak RAM and omit --gpu for CPU jobs. "
                         "Only on explicit user request, replace --ram 8G with --ram-limit 8G to reserve "
                         "RAM and stop just this job on observed excess.")
    return "\n".join(parts)


def for_child(run):
    """Get a fresh first-turn hint without consuming the parent's next change."""
    try:
        data = resource_client.snapshot(run)
        return _lines(data, child=True) if data else ""
    except Exception:  # noqa: BLE001 - monitoring can never prevent a delegation
        return ""


def _fraction(data, used, total):
    part, whole = data.get(used), data.get(total)
    return min(1, part / whole) if _number(part) and _number(whole) and whole else None


def _state(data):
    # Utilization noise and time alone must not make a new prompt. Keep only a
    # digest of peer activity and GPU occupancy, even in a very large job.
    peers = sorted((key, row.get("foreground"), row.get("processes"), row.get("delegates"),
                    row.get("memory_reserved")) for key, row in _peers(data))
    gpus = [(gpu.get("index"), gpu.get("busy"), gpu.get("reserved_by"), gpu.get("steps"))
            for gpu in data.get("gpus") or []]
    return dict(pressure=_pressure(data), signature=hashlib.sha256(repr((peers, gpus)).encode()).hexdigest(),
                cpu=_fraction(data, "cpu_cores", "cpu_total"),
                memory=_fraction(data, "memory_headroom", "memory_total"))


def _changed(previous, state, now):
    if state["pressure"] != previous.get("pressure") and state["pressure"] != "unknown":
        return True
    last = previous.get("at")
    if _number(last) and 0 <= now - last < COOLDOWN:
        return False
    if previous.get("signature") != state["signature"] or state["pressure"] != previous.get("pressure"):
        return True
    for name, delta in (("memory", .15), ("cpu", .30)):
        value, old = state[name], previous.get(name)
        if _number(value) != _number(old) or (_number(value) and abs(value - old) >= delta):
            return True
    return False


def reminder(run, payload):
    """One update across concurrent hooks. No Stop, shell command, wait or inbox post."""
    event = payload.get("hook_event_name")
    if (os.environ.get("AGENTRUN_ROLE") not in ("worker", "orchestrator") or payload.get("agent_id")
            or event not in ("SessionStart", "UserPromptSubmit", "PostToolUse", "PreInvocation")):
        return None
    live = run / "live"
    with inbox.listener(live, LOCK) as locked:
        if not locked:
            return None
        previous = inbox.read_mark(live, MARK)
        if not isinstance(previous, dict):
            previous = {}
        # Agy exposes step counters instead of SessionStart. A new user turn
        # alone can reset invocationNum without shrinking the conversation.
        steps = payload.get("initialNumSteps", payload.get("invocationNum"))
        old = previous.get("steps")
        restored = (event == "SessionStart" or (event == "PreInvocation" and _number(steps)
                                                and _number(old) and steps < old))
        data = resource_client.snapshot(run)
        if not data:
            # Preserve the restoration request across a missing or stale sample.
            # An identical next sample still belongs in the restored context.
            if restored and previous:
                inbox.write_json(live / MARK, {})
            return None
        now = time.time()
        state = _state(data)
        send = restored or _changed(previous, state, now)
        mark = dict(state, at=now) if send else previous.copy()
        if event == "PreInvocation" and _number(steps):
            mark["steps"] = steps
        if mark != previous:
            inbox.write_json(live / MARK, mark)
        return _lines(data, guide=restored or not previous.get("signature")) if send else None
