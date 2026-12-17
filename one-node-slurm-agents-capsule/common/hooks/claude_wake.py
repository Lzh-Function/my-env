#!/usr/bin/env python3
"""Wake the interactive Claude parent for a background update, without typing or claiming a message."""

import ctypes
import fcntl
import json
import os
import re
import select
import sys
import time

from session_log import RUN, inbox


def watch_directory(path):
    """Linux local notifications. A timed recheck also covers NFS updates and unavailable inotify."""
    try:
        libc = ctypes.CDLL(None)
        fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        if fd >= 0:
            # IN_MOVED_TO (atomic rename), IN_CLOSE_WRITE, IN_DONT_FOLLOW, IN_ONLYDIR.
            if libc.inotify_add_watch(fd, os.fsencode(path), 0x80 | 0x08 | 0x02000000 | 0x01000000) >= 0:
                return fd
            os.close(fd)
    except (AttributeError, OSError):
        pass
    return None


def supported(module, run):
    # A CLI that doesn't know asyncRewake might run a long-lived hook synchronously.
    info = module.read_mark(run / "artifacts", "agent-cli.json")
    if not isinstance(info, dict) or info.get("agent") != "claude":
        return False
    version = re.match(r"^(\d+)\.(\d+)\.(\d+)\b", str(info.get("version")))
    return bool(version and tuple(map(int, version.groups())) >= (2, 1, 287))


def updates(module, live):
    """A previous wake for one unclaimed update must not hide a later arrival."""
    paths = module.pending(live)
    if not paths:
        return None
    mark = module.read_mark(live, module.WAKE_REQUEST)
    covered = (mark.get("ids") if isinstance(mark, dict) and module.moment(mark.get("at")) else None)
    # procwatch can post independently of the ordinary queue bound. Check the
    # newest slice so a full inbox of older requests cannot mask another exit.
    ids = [p.stem for p in paths if module.IDENT.fullmatch(p.stem)
           and (module.read(p) or {}).get("kind") in module.BACKGROUND][-module.PENDING_LIMIT:]
    if not ids:
        return None
    retry = isinstance(covered, list) and all(ident in covered for ident in ids)
    # Prefer the guarded relay after a missed native wake. If unavailable
    # and another listener is running, request one last native wake.
    if retry and (mark.get("retry") or 0 <= time.time() - mark["at"] < module.WAKE_GRACE
                  or module.terminal_available(live)):
        return None
    return {"at": time.time(), "ids": ids, "retry": retry}


def wait(module, live, deadline):
    box = module.folder(live)
    if not module.safe_dir(box):
        return False
    box.mkdir(exist_ok=True)
    parent = os.getppid()
    fd = watch_directory(box)
    reported = None
    try:
        # Register before checking, including a message that arrived during startup. The ordinary
        # Stop hook has first refusal, and a burst of completions needs only one model turn.
        while time.monotonic() < deadline and os.getppid() == parent:
            if reported is None or time.monotonic() - reported >= 30:
                try:
                    module.write_json(live / module.WAKE_STATUS, time.time())
                except OSError:
                    pass  # do not advertise a route without its heartbeat
                reported = time.monotonic()
            if updates(module, live):
                time.sleep(0.35)
                mark = updates(module, live)
                if mark:
                    module.write_json(live / module.WAKE_REQUEST, mark)
                    return True
            if fd is None:
                time.sleep(1)
            elif select.select([fd], [], [], 5)[0]:
                os.read(fd, 65536)
    finally:
        if fd is not None:
            os.close(fd)
    return False


def main():
    role = os.environ.get("AGENTRUN_ROLE")
    if role not in ("worker", "orchestrator") or os.environ.get("AGENTRUN_TERMINAL_RELAY") == "0":
        return 0
    payload = json.load(sys.stdin)
    if (not isinstance(payload, dict) or payload.get("agent_id")
            or payload.get("hook_event_name") not in ("SessionStart", "UserPromptSubmit", "Stop")
            or (RUN / "overseer.json").exists()):
        return 0
    module = inbox()
    if not module or not supported(module, RUN) or not module.interactive(RUN):
        return 0
    live = RUN / "live"
    lock = module.wake_lock(live, create=True)
    try:
        # There is at most one listener per run, even across consecutive stop hooks.
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not wait(module, live, time.monotonic() + 604740):
            return 0
    finally:
        os.close(lock)
    # Exit 2 is a system reminder. Never insert text or commands from a writable inbox here.
    # Leave the actual messages pending for an ordinary hook, or the guarded terminal fallback.
    probe = "agent-delegate wait-any --timeout 1" if role == "orchestrator" else "true agentrun-inbox"
    print("agentrun has a background update. Check the attached hook context. Only if missing, run "
          + probe + " alone in Bash once for delivery. Show the receipt once in a normal visible reply "
          "and continue the pending work.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001 - fail open to regular hooks and terminal delivery, never emit an error wake
        sys.exit(0)
