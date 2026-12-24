"""Fixed, read-only view of a shared allocation. Sizes are bytes. No commands or names."""

import json
import math
import os
import re
import socket
import struct
import time

import safe_files

FRESH = 20
INTERVAL = 5
STATE = "live/.agentrun-resources.json"
ACTIVITY = "live/.resource-activity.json"
LIMIT = 128 * 1024
MIB = 1024 ** 2
GIB = 1024 ** 3
STEP = re.compile(r"[0-9]{1,10}")
TICKET = re.compile(r"[0-9a-f]{48}")
PRESSURE = ("normal", "low", "critical", "unknown")
AGENTS = ("codex", "claude", "antigravity")
COUNTERS = ("foreground", "processes", "delegates")


def capacity(sample, reserved=0):
    """Reserve space for the OS and interactive work before admitting any new allocation."""
    total, free = sample.get("memory_total"), sample.get("memory_available")
    reserve = min(16 * GIB, total // 5, max(256 * MIB, total // 10)) if total else None
    headroom, state = None, "unknown"
    bound = sample.get("memory_available_upper_bound") if free is None else free
    if bound is not None and reserve is not None:
        if free is not None:
            headroom = max(0, free - reserve - reserved)
        pressure = sample.get("memory_psi") or 0
        if (bound <= reserve or (bound <= 2 * reserve and pressure >= 10)
                or (free is None and bound <= reserve + reserved)):
            state = "critical"
            if headroom is not None:
                headroom = 0
        elif bound - reserved <= 2 * reserve or pressure >= 1:
            state = "low"
        elif free is not None:
            state = "normal"
    return dict(memory_margin=reserve, memory_reserved=reserved, memory_headroom=headroom, pressure=state)


def startup_memory(info):
    return min(512 * MIB, (info.get("memory_total") or 0) // 64)


def blocked(info, amount=None):
    free = info.get("memory_headroom")
    return info.get("pressure") == "critical" or (free is not None and free < (amount or startup_memory(info)))


def address(job):
    if not isinstance(job, str) or not STEP.fullmatch(job):
        raise ValueError("Invalid Slurm job")
    return f"\0agentrun.resources.v1.{os.getuid()}.{job}"


def same_user(sock):
    fmt = "iII"
    data = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize(fmt))
    return struct.unpack(fmt, data)[1] == os.getuid()


def fresh(at, limit=FRESH):
    now = time.time()
    return type(at) in (int, float) and now - limit <= at <= now + 1


def load(root, relative, limit=LIMIT):
    try:
        raw = safe_files.read(root / relative, root, limit, single_link=True)
    except safe_files.UnsafePath:
        # An atomic replacement can drop st_nlink to zero while the old
        # descriptor is open. Repeat the same strict checks on the new file.
        raw = safe_files.read(root / relative, root, limit, single_link=True)
    if len(raw) > limit:
        raise ValueError("Oversize resource record")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("Invalid resource record")
    return value


def count(value, high=2 ** 63 - 1):
    return value if type(value) is int and 0 <= value <= high else None


def decimal(value, high=10 ** 6):
    return value if type(value) in (int, float) and 0 <= value <= high and math.isfinite(value) else None


def public(raw, job, step=None):
    """Project an allowlist even if a session rewrites its own copy of the snapshot."""
    if (raw.get("version") != 1 or raw.get("job") != job or not fresh(raw.get("at"))
            or not isinstance(raw.get("steps"), dict) or len(raw["steps"]) > 512):
        return None
    steps = {}
    for key, row in raw["steps"].items():
        if not isinstance(key, str) or not STEP.fullmatch(key) or not isinstance(row, dict):
            continue
        item = dict(agent=row.get("agent") if row.get("agent") in AGENTS else None,
                    cpu_cores=decimal(row.get("cpu_cores")), memory_used=count(row.get("memory_used")),
                    memory_reserved=count(row.get("memory_reserved")))
        item.update({name: count(row.get(name), 10 ** 6) for name in COUNTERS})
        steps[key] = item
    if step is not None and (step not in steps or raw.get("self") != step):
        return None
    gpus = None
    if isinstance(raw.get("gpus"), list):
        gpus = []
        for card in raw["gpus"][:256]:
            if not isinstance(card, dict) or count(card.get("index"), 9999) is None:
                continue
            owners = card.get("steps")
            owner = card.get("reserved_by")
            gpus.append(dict(index=card["index"], utilization=decimal(card.get("utilization"), 100),
                             memory_used=count(card.get("memory_used")), memory_total=count(card.get("memory_total")),
                             busy=card["busy"] if type(card.get("busy")) is bool else None,
                             steps=[s for s in owners if isinstance(s, str) and s in steps][:512]
                             if isinstance(owners, list) else [],
                             reserved_by=owner if isinstance(owner, str) and owner in steps else None))
    result = dict(job=job, self=step, age=max(0, int(time.time() - raw["at"])), steps=steps, gpus=gpus,
                  cpu_total=count(raw.get("cpu_total"), 10 ** 6), cpu_cores=decimal(raw.get("cpu_cores")),
                  memory_psi=decimal(raw.get("memory_psi"), 100),
                  pressure=raw.get("pressure") if raw.get("pressure") in PRESSURE else "unknown")
    for key in ("memory_total", "memory_used", "memory_available", "memory_reserved", "memory_margin",
                "memory_headroom"):
        result[key] = count(raw.get(key))
    return result


def render(data):
    """Human-readable output for the login host and the in-session command."""
    def num(n, scale=1):
        return "?" if n is None else f"{n / scale:.2f}".rstrip("0").rstrip(".")

    def gb(n):
        return num(n, GIB)

    lines = [
        f"Slurm {data['job']}  {data['age']}s ago  RAM {data['pressure']}",
        f"CPU {num(data['cpu_cores'])}/{num(data['cpu_total'])} cores  "
        f"RAM {gb(data['memory_used'])}/{gb(data['memory_total'])} GiB  "
        f"available {gb(data['memory_available'])} GiB",
        f"RAM margin {gb(data['memory_margin'])} GiB  outstanding reservations "
        f"{gb(data['memory_reserved'])} GiB  new work {gb(data['memory_headroom'])} GiB",
    ]
    for key, step in sorted(data["steps"].items(), key=lambda pair: int(pair[0])):
        mark = "*" if key == data["self"] else " "
        lines.append(f"{mark} S{key} {step['agent'] or '?'}  CPU {num(step['cpu_cores'])}  "
                     f"RAM {gb(step['memory_used'])} GiB  reserved peak {gb(step['memory_reserved'])} GiB  "
                     f"shell {num(step['foreground'])}  procwatch {num(step['processes'])}  "
                     f"delegate {num(step['delegates'])}")
    if data["gpus"] is None:
        lines.append("GPU inventory unknown")
    for card in data["gpus"] or []:
        state = {True: "busy", False: "idle", None: "?"}[card["busy"]]
        owners = ", ".join("S" + key for key in card["steps"])
        if card["reserved_by"]:
            state += " reserved S" + card["reserved_by"]
        lines.append(f"GPU{card['index']} {state} {owners}  {num(card['utilization'])}%  "
                     f"VRAM {gb(card['memory_used'])}/{gb(card['memory_total'])} GiB")
    return "\n".join(lines)
