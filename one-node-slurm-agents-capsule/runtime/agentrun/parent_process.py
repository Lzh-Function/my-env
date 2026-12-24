"""Parent-only view of this run's procwatch records. Never execute procwatch or change its records."""
import json
import os
import re
import socket
import stat
import time
from contextlib import closing
from pathlib import Path

import inbox
import parent_artifact
import safe_files
from review_snapshot import private, read_file
from routing import require, unique

PREFIX = "/runs/live/processes/"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
CHUNK = 256 * 1024


def _alive(pid, ticks):
    if type(pid) is not int or not 0 < pid < 2**31:
        return False
    try:
        fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
        return fields[0] != b"Z" and (ticks is None or int(fields[19]) == ticks)
    except (OSError, ValueError, IndexError):
        return False


def _status(record):
    # Mirror agent_procwatch.store.status. The optional extension is not on the
    # service's Python path. Read its data only, never load code from the run.
    code, sig = record.get("exit_code"), record.get("signal")
    if code is not None:
        require(type(code) is int and 0 <= code <= 255 and sig is None, "Invalid procwatch exit code")
        return "exited"
    if sig is not None:
        require(type(sig) is int and 0 < sig <= 127, "Invalid procwatch signal")
        return "killed"
    if record.get("host") and record["host"] != socket.gethostname():
        return "elsewhere"
    if (_alive(record.get("supervisor_pid"), record.get("supervisor_ticks"))
            or _alive(record.get("pid"), record.get("pid_ticks"))):
        return "running"
    started = record.get("started_epoch")
    if record.get("pid") is None and type(started) in (int, float) and time.time() - 10 < started <= time.time():
        return "running"
    return "lost"


def _record(run, name):
    require(isinstance(name, str) and NAME.fullmatch(name) and not private(name.lower())
            and not parent_artifact.SENSITIVE_NAME.search(name.lower()), "Supply one non-private procwatch name")
    try:
        raw = read_file(run / "live/processes" / (name + ".json"), (run,), limit=1024 * 1024, single_link=True)
        record = json.loads(raw, object_pairs_hook=unique)
    except (OSError, ValueError, RecursionError):
        raise ValueError("Cannot read this run's procwatch record. Supply an existing process name.") from None
    require(isinstance(record, dict) and record.get("name") == name, "Mismatched procwatch record")
    return record


def generation(record):
    """An acknowledgement follows this specific execution, never the next use of its name."""
    return [inbox.moment(record.get("started_epoch")), inbox.moment(record.get("ended_epoch")),
            record.get("exit_code"), record.get("signal")]


def inspected(run, record, status):
    # Keep the extension's own seen flag and primary notification semantics intact.
    # Only a successful read of a terminal state suppresses our recovery reminder.
    if status == "running" or not inbox.moment(record.get("started_epoch")):
        return
    try:
        safe_files.write(run / "live/.process-checked" / record["name"], json.dumps(generation(record)), run)
        inbox.process_read(run / "live", record, status)
    except (OSError, ValueError):
        pass


def _chunks(run, filename):
    """Pin the default log. Stop at the initial EOF even when output is streaming."""
    parent = safe_files.open_dir(run, ("live", "processes"))
    try:
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        start = os.fstat(fd)
        require(stat.S_ISREG(start.st_mode) and start.st_nlink == 1, "Expected a single-link regular procwatch log")
        remaining = start.st_size
        while remaining:
            raw = os.read(fd, min(CHUNK, remaining))
            require(raw, "Process log truncated during read")
            remaining -= len(raw)
            yield raw
        end = os.fstat(fd)
        unchanged = end.st_size == start.st_size and end.st_ctime_ns == start.st_ctime_ns
        require(end.st_nlink == 1 and (end.st_size > start.st_size or unchanged), "Process log changed during read")
    finally:
        os.close(fd)


def _inspect(run, name, *, status_only=False, **page):
    record = _record(run, name)
    filename = name + ".log"
    # The JSON is untrusted. Compare its log field, but never use it as a path.
    default = record.get("log") in (PREFIX + filename, str(run / "live/processes" / filename))
    result = {
        "name": name, "status": _status(record), "exit_code": record.get("exit_code"),
        "signal": record.get("signal"), "default_log": default, "parent_only": True,
    }
    # A signal alone cannot distinguish a user stop from a RAM limit. Keep
    # these bounded fields available even with a custom log or tail=0.
    for key in ("ram_bytes", "ram_limit_bytes", "ram_observed_bytes"):
        value = record.get(key)
        if type(value) is int and 0 < value < 2**63:
            result[key] = value
    if record.get("ram_limit_exceeded") is True:
        result["ram_limit_exceeded"] = True
    gpu = record.get("gpu")
    if isinstance(gpu, str) and re.fullmatch(r"auto|0|[1-9][0-9]{0,3}", gpu):
        result["gpu"] = gpu
    if status_only:
        inspected(run, record, result["status"])
        return result
    require(default, "Only the default procwatch log is available. Use process with tail=0 for status only.")
    try:
        with closing(_chunks(run, filename)) as chunks:
            result.update(parent_artifact.stream_page(chunks, PREFIX + filename, **page))
    except OSError:
        raise ValueError("Cannot read the default procwatch log. Use process with tail=0 for status only.") from None
    # Names can be reused. Do not pair the previous job's exit code with a new job's output.
    current = _record(run, name)
    require(all(current.get(key) == record.get(key) for key in ("started_epoch", "log")),
            "Process changed during read. Check its current status.")
    inspected(run, record, result["status"])
    return result


def process(run: Path, name: str, *, tail: int = 4096) -> dict:
    """Show the process state and last characters of its default log. Zero reads just the record."""
    require(type(tail) is int and 0 <= tail <= parent_artifact.PAGE,
            f"Expected a tail of 0-{parent_artifact.PAGE} characters")
    return _inspect(run, name, status_only=tail == 0, tail=tail)


def read_artifact(run: Path, path: str, *, offset=0, tail=None, sha256=None) -> dict:
    """Accept exactly the path printed in a default interactive procwatch notice."""
    require(isinstance(path, str) and path.startswith(PREFIX) and path.endswith(".log"),
            "Expected /runs/live/processes/NAME.log")
    return _inspect(run, path[len(PREFIX):-4], offset=offset, tail=tail, sha256=sha256)
