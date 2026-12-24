#!/usr/bin/env python3
"""Record which workspace files changed after each tool call, one JSON line per file.

Runs after file-edit tools and after shell commands, so edits made with sed, redirects,
scripts or git are caught as well as the CLI's own edit tools. It does not read the
tool's arguments: it compares the files themselves with what it saw last time (or with
HEAD for a file it has not seen), so it costs the agent nothing and prints nothing.

Each line in /runs/live/events.jsonl:
  {"ts": ..., "event": "file_change", "file": "src/a.py", "added": 3, "removed": 1}
plus "created": true / "deleted": true / "binary": true when that applies.

agentrun's own files are not the agent's edits and are never copied: the runs folder
(.agent-runs/, with every run's home and its login files) and .agentrun.lock. A file larger than
TEXT_LIMIT is not read: it is known by its size and modification time, reported as "binary" when
those change, and never copied. On the first call of a run, files that were already changed
before the run started (older than RUN/live/exit_code.txt, which agentrun creates empty when it
sets the run up and fills only when the run ends) become the reference without an event.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

RUN = Path(os.environ.get("AGENTRUN_DIR", "/runs"))
WORKSPACE = Path(os.environ.get("AGENTRUN_WORKSPACE", "/workspace"))
# Last-seen copies of changed files; kept in the run's scratch, never in the workspace.
STORE = RUN / "scratch/.file-changes"
TEXT_LIMIT = 2 * 1024 * 1024  # larger files are not read: reported as changed by size and time
MAX_FILES = 2000  # a command that touches more than this is summarized as one line
# agentrun's own files in a repository: the runs folder and the launch lock.
RUNS_FOLDER = ".agent-runs"
LOCK_FILE = ".agentrun.lock"


def local_now() -> str:
    """ISO time in Japan time (AGENTRUN_TIMEZONE to change), like the rest of agentrun's logs."""
    try:
        from zoneinfo import ZoneInfo

        zone = ZoneInfo(os.environ.get("AGENTRUN_TIMEZONE") or "Asia/Tokyo")
    except Exception:  # noqa: BLE001 - no tz database in the image: use Japan time
        zone = timezone(timedelta(hours=9))
    return datetime.now(zone).isoformat(timespec="seconds")


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(WORKSPACE), "-c", "core.quotepath=false", *args],
                          capture_output=True, timeout=20, check=False)


def changed_paths() -> list[str] | None:
    """Tracked and untracked files that differ from HEAD; None outside a Git repository."""
    result = git("status", "--porcelain=v1", "-z", "--untracked-files=all")
    if result.returncode:
        return None
    paths, entries = [], result.stdout.decode("utf-8", "surrogateescape").split("\0")
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4:
            continue
        status, path = entry[:2], entry[3:]
        if "R" in status or "C" in status:
            index += 1  # the next entry is the old name of a rename or copy
        paths.append(path)
    return paths


class Large:
    """A file too large to read, known by its size and modification time."""

    def __init__(self, key: str):
        self.key = key

    def __eq__(self, other) -> bool:
        return isinstance(other, Large) and other.key == self.key

    def __hash__(self) -> int:
        return hash(self.key)


def run_relative() -> str | None:
    """RUN as a path inside WORKSPACE, when it is there (outside the container it can be)."""
    try:
        return RUN.resolve().relative_to(WORKSPACE.resolve()).as_posix()
    except (OSError, ValueError):
        return None


def not_an_edit(path: str, run: str | None) -> bool:
    parts = Path(path).parts
    if not parts or {".git", "__pycache__"} & set(parts):
        return True  # Git internals and Python's bytecode cache are not edits
    if RUNS_FOLDER in parts or parts[-1] == LOCK_FILE:
        # agentrun's runs folder (homes with login files, this store) and its lock, also those of
        # a run started from a folder below the repository root (sub/.agent-runs/...).
        return True
    return run is not None and (path == run or path.startswith(run + "/"))


def current_content(target: Path):
    """bytes, Large for a big file, or None when it is not a regular file now."""
    try:
        info = target.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    if info.st_size > TEXT_LIMIT:
        return Large(f"large:{info.st_size}:{info.st_mtime_ns}")
    try:
        return target.read_bytes()
    except OSError:
        return None


def head_content(path: str):
    """The file at HEAD: bytes, Large("head") when it is too big to read, or None."""
    size = git("cat-file", "-s", "HEAD:" + path)
    if size.returncode:
        return None
    try:
        if int(size.stdout.strip() or 0) > TEXT_LIMIT:
            return Large("head")
    except ValueError:
        pass
    result = git("show", "HEAD:" + path)
    return result.stdout if result.returncode == 0 else None


def lines(data) -> list[str] | None:
    if not isinstance(data, bytes) or len(data) > TEXT_LIMIT or b"\0" in data[:8192]:
        return None
    return data.decode("utf-8", "replace").splitlines()


def started_ns() -> int | None:
    """When this run was set up, for files changed before it: RUN/live/exit_code.txt is created
    empty with the run folder and written only when the run ends. None when it is missing or
    already filled in (then every change is compared with HEAD, as before)."""
    try:
        info = (RUN / "live/exit_code.txt").stat()
    except OSError:
        return None
    return info.st_mtime_ns if info.st_size == 0 else None


def write_index(index_path: Path, seen: dict) -> None:
    """Replace index.json whole. The temporary file has its own name, so two tool calls that
    finish together (parallel PostToolUse hooks) never rename each other's half-written file."""
    descriptor, temporary = tempfile.mkstemp(dir=str(index_path.parent), prefix=index_path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(json.dumps(seen))
        os.replace(temporary, index_path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def shell_finished(payload):
    if os.environ.get("AGENTRUN_SHARED_JOB") == "1":
        try:
            from session_log import runtime
            runtime("resource_activity").mark(RUN, payload, False)
        except Exception:
            pass


def main() -> int:
    if os.environ.get("AGENTRUN_ROLE") == "orchestrator":
        sys.path.insert(0, "/opt/agentrun")
        from shared_lease import parent_hook
        payload = json.load(sys.stdin)
        shell_finished(payload)
        context = parent_hook(payload, False)
        if not payload.get("agent_id"):
            import parent_policy
            import inbox
            hint = parent_policy.after(RUN, payload)
            if payload.get("hook_event_name") == "PostToolUse":
                inbox.parent_activity(RUN / "live", "PostToolUse")
            context = "\n".join(part for part in (context, hint) if part)
        if context:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                                      "additionalContext": context}}, ensure_ascii=False))
        return 0
    # Native reads and failure events are registered just to release the parent lease.
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        payload = {}
    shell_finished(payload)
    if isinstance(payload, dict) and (payload.get("hook_event_name") in ("PostToolUseFailure", "PermissionDenied")
            or payload.get("tool_name") in ("Read", "Glob", "Grep", "read_file", "view_file", "view_file_outline",
                                            "view_code_item", "view_content_chunk", "list_dir", "find_by_name",
                                            "grep_search")):
        return 0
    live = RUN / "live"
    live.mkdir(parents=True, exist_ok=True)
    index_path = STORE / "index.json"
    first = not index_path.exists()
    try:
        seen = json.loads(index_path.read_text())
        if not isinstance(seen, dict):
            seen = {}
    except (OSError, ValueError):
        seen = {}
    paths = changed_paths()
    if paths is None:
        return 0  # not a Git workspace: nothing to compare against
    run = run_relative()
    for path in [p for p in seen if not_an_edit(p, run)]:
        # An index from before agentrun's own files were left out: forget them and their copies.
        seen.pop(path)
        (STORE / "files" / hashlib.sha256(path.encode()).hexdigest()).unlink(missing_ok=True)
    # Files seen before but now back at HEAD (or deleted) must be checked too.
    candidates = sorted({p for p in paths if not not_an_edit(p, run)} | set(seen))
    now = local_now()
    events = []
    if len(candidates) > MAX_FILES:
        events.append({"ts": now, "event": "file_change", "file": None, "files": len(candidates),
                       "note": "too many changed files to count line by line"})
        candidates = []
    STORE.mkdir(parents=True, exist_ok=True)
    started = started_ns() if first else None
    for path in candidates:
        target = WORKSPACE / path
        current = current_content(target)
        stored = STORE / "files" / hashlib.sha256(path.encode()).hexdigest()
        # seen: "copy" = last content kept in the store, "absent" = last seen deleted,
        # "large:SIZE:MTIME" = a file too large to read, as it was last seen.
        # HEAD is read only when it is needed: an unchanged stored copy needs no `git show`.
        state = seen.get(path)
        known = state == "absent" or state == "copy" or (isinstance(state, str) and state.startswith("large:"))
        if known:
            if state == "copy":
                try:
                    previous = stored.read_bytes()
                except OSError:
                    previous = None
            else:
                previous = None if state == "absent" else Large(state)
            if current == previous:
                continue
            head = head_content(path)
        else:
            head = previous = head_content(path)
            if current == previous:
                continue
            if started is not None and current is not None:
                try:
                    before_run = target.lstat().st_mtime_ns < started
                except OSError:
                    before_run = False
                if before_run:
                    # Changed before this run started: not the agent's edit, only the reference from now on.
                    stored.unlink(missing_ok=True)
                    if isinstance(current, Large):
                        seen[path] = current.key
                    else:
                        stored.parent.mkdir(parents=True, exist_ok=True)
                        stored.write_bytes(current)
                        seen[path] = "copy"
                    continue
        event = {"ts": now, "event": "file_change", "file": path}
        old, new = lines(previous or b""), lines(current or b"")
        if old is None or new is None:
            event["binary"] = True
        else:
            diff = list(difflib.unified_diff(old, new, lineterm="", n=0))
            event["added"] = sum(1 for line in diff if line.startswith("+") and not line.startswith("+++"))
            event["removed"] = sum(1 for line in diff if line.startswith("-") and not line.startswith("---"))
        if previous is None:
            event["created"] = True
        if current is None:
            event["deleted"] = True
        events.append(event)
        stored.unlink(missing_ok=True)
        if current == head:
            seen.pop(path, None)  # back to HEAD: HEAD is the reference again
        elif current is None:
            seen[path] = "absent"
        elif isinstance(current, Large):
            seen[path] = current.key  # never copied
        else:
            stored.parent.mkdir(parents=True, exist_ok=True)
            stored.write_bytes(current)
            seen[path] = "copy"
    write_index(index_path, seen)
    if events:
        with (live / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.writelines(json.dumps(event, ensure_ascii=False) + "\n" for event in events)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:  # noqa: BLE001 - a bookkeeping hook must never stop the agent's work
        try:
            with (RUN / "live/events.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"ts": local_now(),
                                         "event": "file_change_error", "error": str(error)[:300]}) + "\n")
        except OSError:
            pass
        sys.exit(0)
