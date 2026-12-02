"""Records of the processes started with `procwatch start`, one JSON file per name.

A record is written by `start` (command, log, cwd) and completed by the detached supervisor
that runs the command (pid, then exit code or signal). Whether a process still runs is read
from /proc (pid plus its start time, so a reused pid is not mistaken for it), never guessed
from its log.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import socket
import time
from datetime import datetime
from pathlib import Path

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
OLD = "old"  # earlier records and logs of a reused name


def state_dir() -> Path:
    configured = os.environ.get("PROCWATCH_DIR")
    if configured:
        return Path(configured).expanduser()
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(base) / "agent-procwatch"


def check_name(name: str) -> str:
    if not NAME.fullmatch(name or ""):
        raise ValueError(f"名前に使えるのは英数字と . _ - で、64 文字までです（英数字で始める）: {name!r}")
    return name


def record_path(name: str) -> Path:
    return state_dir() / f"{check_name(name)}.json"


def now_text() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def read(name: str) -> dict | None:
    try:
        value = json.loads(record_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def write(record: dict) -> None:
    path = record_path(record["name"])
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    temporary.write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    temporary.replace(path)


@contextlib.contextmanager
def names_locked():
    """Held while a name is checked and taken (`start`, `run`): two launches at once never share a record."""
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / ".names.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def create(record: dict) -> bool:
    """Write a new record; False when the name already has one."""
    path = record_path(record["name"])
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False, indent=1) + "\n")
    return True


def update(name: str, **fields) -> dict:
    record = read(name) or {"name": name}
    record.update(fields)
    write(record)
    return record


def records() -> list[dict]:
    directory = state_dir()
    found = []
    for path in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(value, dict) and value.get("name") == path.stem:
            found.append(value)
    found.sort(key=lambda r: r.get("started_epoch") or 0)
    return found


def start_ticks(pid: int) -> int | None:
    """The process's start time in clock ticks since boot (field 22 of /proc/PID/stat)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return int(stat.rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def alive(pid, ticks) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    current = start_ticks(pid)
    if current is None:
        return False
    if ticks is not None and current != ticks:
        return False  # the pid was reused by another process
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state != "Z"


def status(record: dict) -> str:
    """running, exited (with exit_code), killed (with signal), lost, or elsewhere (another host)."""
    if record.get("exit_code") is not None:
        return "exited"
    if record.get("signal") is not None:
        return "killed"
    if record.get("host") and record["host"] != socket.gethostname():
        return "elsewhere"
    if alive(record.get("supervisor_pid"), record.get("supervisor_ticks")) or \
            alive(record.get("pid"), record.get("pid_ticks")):
        return "running"
    if record.get("pid") is None and time.time() - (record.get("started_epoch") or 0) < 10:
        return "running"  # the supervisor is still starting the command
    return "lost"


def finished(state: str) -> bool:
    return state in ("exited", "killed", "lost")


def describe(record: dict, state: str | None = None) -> str:
    """One line in Japanese for people and agents alike."""
    state = state or status(record)
    elapsed = duration((record.get("ended_epoch") or time.time()) - (record.get("started_epoch") or time.time()))
    if state == "exited":
        what = f"終了（exit {record['exit_code']}）"
    elif state == "killed":
        what = f"シグナル {record['signal']} で停止"
    elif state == "running":
        what = "実行中"
    elif state == "elsewhere":
        what = f"別のマシン（{record.get('host')}）で開始"
    else:
        what = "行方不明（終了の記録がないまま、プロセスが見つかりません）"
    return f"{record['name']}: {what}、経過 {elapsed}、ログ {record.get('log')}"


def duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}時間{minutes:02d}分" if hours else f"{minutes}分{seconds:02d}秒"


def tail(path, lines: int) -> str:
    try:
        with open(path, "rb") as stream:
            size = stream.seek(0, 2)
            stream.seek(max(0, size - 256 * 1024))
            text = stream.read().decode("utf-8", errors="replace")
    except (OSError, TypeError):
        return ""
    # Progress bars rewrite one line with carriage returns: keep what is shown last.
    shown = [line.rsplit("\r", 1)[-1] for line in text.replace("\r\n", "\n").split("\n")]
    if shown and shown[-1] == "":
        shown.pop()
    return "\n".join(shown[-lines:]) if lines > 0 else ""
