"""Cooperative exclusion between interactive tool hooks and the shared task service.
The host's existing .agentrun.lock still owns exclusion between managed runs.
"""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import time
from pathlib import Path

import safe_files

PROBE = "true agentrun-orchestrator-probe"
READS = {"Read", "read_file", "view_file", "view_file_outline", "view_code_item",
         "view_content_chunk", "list_dir", "find_by_name", "grep_search"}
CONTROL = re.compile(r"""agent-delegate (?:policy|task(?:-status|-result|-control)?)"""
                     r"""(?: (?:[a-zA-Z0-9_./=-]+|'[^'\n]*'|"[^"\n$`\\]*"))*""")


@contextlib.contextmanager
def gate(run, exclusive):
    path = run / "orchestration"
    path.mkdir(exist_ok=True)
    if path.is_symlink():
        raise ValueError("Unsafe orchestration directory")
    fd = os.open(path / "lease", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("Workspace busy. Use delegate_task_status or wait for a notice.") from error
        try:
            state = json.loads(safe_files.read(path / "parent.json", run, 4096))
        except FileNotFoundError:
            state = {}
        yield state
    finally:
        os.close(fd)


def parent_hook(payload, before, run=None):
    run = run or Path(os.environ.get("AGENTRUN_DIR", "/runs"))
    name = payload.get("tool_name")
    args = payload.get("tool_input") or {}
    command = args.get("command", "").strip()
    # Only plain control invocations, never pipelines, redirects, expansions or multiple commands.
    if name == "Bash" and CONTROL.fullmatch(command):
        return
    if name == "Bash" and args.get("run_in_background"):
        raise ValueError("Parent background work cannot hold a workspace lease")
    token = hashlib.sha256(json.dumps([name, args, payload.get("tool_use_id")],
                                      sort_keys=True).encode()).hexdigest()
    probe = name == "Bash" and command == PROBE
    with gate(run, True) as state:
        if state.get("quarantine") or any((run / "orchestration").glob("owner-d-*")):
            raise ValueError("Workspace ownership uncertain. Inspect the run before resuming.")
        if name in READS:
            return  # these CLI tools have no matching post hook
        if before:
            if state.get("active"):
                raise ValueError("Previous parent command has no matching PostToolUse. Check before resuming.")
            state["active"] = token
        elif state.get("active") == token:
            state.pop("active")
            if probe:
                state["ready"] = True
        else:
            return
        safe_files.write(run / "orchestration/parent.json", json.dumps(state), run)
    if probe and not before:
        return context(run, force=True)


def context(run, force=False):
    """A short reminder on the probe, or when agy's next model call sees a changed policy."""
    import delegate_config
    from routing import Policy

    try:
        policy = Policy(delegate_config.skills_dir() / "delegate/routing.json")
        if not force:
            marker = run / "orchestration/context"
            if marker.is_file() and safe_files.read(marker, run, 64) == policy.digest.encode():
                return None
            safe_files.write(marker, policy.digest, run)
        if not policy.enabled:
            return "Orchestrator disabled in ROUTING.json. Do not delegate."
        return ("Orchestrator. Read delegate_policy before dispatch. Use only approved routes. "
                "Policy " + policy.digest + ". " + json.dumps(policy.classification, ensure_ascii=False)[:1500])
    except (ValueError, OSError):
        return "Cannot read ROUTING.json. Stop automatic delegation and check delegate_policy."


@contextlib.contextmanager
def child_lease(run, write, stop):
    deadline = time.monotonic() + 30
    while not stop.is_set():
        with gate(run, write) as state:
            if not state.get("ready") or state.get("quarantine"):
                raise ValueError("Check hook readiness: run " + PROBE)
            if not state.get("active"):
                yield
                return
        if time.monotonic() >= deadline:
            raise ValueError("Parent tool still owns workspace. Check the missing PostToolUse.")
        stop.wait(.1)
    raise InterruptedError("Cancelled before acquisition")
