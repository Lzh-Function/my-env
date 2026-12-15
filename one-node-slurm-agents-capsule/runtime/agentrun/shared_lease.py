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
HOOK_SETUP = (f"Run `{PROBE}` alone in the parent shell tool, then check delegate_policy. "
              "If hooks_ready is still false, check PreToolUse and PostToolUse before retrying.")
READS = {"Read", "read_file", "view_file", "view_file_outline", "view_code_item",
         "view_content_chunk", "list_dir", "find_by_name", "grep_search"}
CONTROL = re.compile(r"""agent-delegate (?:policy|read|task(?:-status|-result|-control)?)"""
                     r"""(?: (?:[a-zA-Z0-9_./=-]+|'[^'\n]*'|"[^"\n$`\\]*"))*""")


class WorkspaceBusy(ValueError):
    kind = "workspace_busy"


def parent_state(run):
    # A first policy command can reach PreToolUse before the service creates its directory.
    if not os.path.lexists(run / "orchestration"):
        return {}
    try:
        return json.loads(safe_files.read(run / "orchestration/parent.json", run, 4096))
    except FileNotFoundError:
        return {}


def hooks_ready(run):
    return parent_state(run).get("ready") is True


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
            raise WorkspaceBusy("Workspace busy. Use delegate_read during investigations, "
                                "or wait with delegate_task_status.") from error
        yield parent_state(run)
    finally:
        os.close(fd)


@contextlib.contextmanager
def parent_read(run):
    """Share with readers only. Scoped editors also use shared locks, but have writer markers."""
    with gate(run, False) as state:
        if state.get("quarantine") or state.get("active") or any((run / "orchestration").glob("owner-d-*")):
            raise ValueError("Workspace busy or ownership uncertain. Wait for the writer or inspect task status.")
        yield


def parent_hook(payload, before, run=None):
    run = run or Path(os.environ.get("AGENTRUN_DIR", "/runs"))
    name = payload.get("tool_name")
    args = payload.get("tool_input") or {}
    command = args.get("command", "").strip()
    # Only plain control invocations, never pipelines, redirects, expansions or multiple commands.
    if name == "Bash" and CONTROL.fullmatch(command):
        # Let the first policy query prove the shell hook pair too. Subsequent control calls
        # must stay available while delegated work holds the workspace.
        if command != "agent-delegate policy" or hooks_ready(run):
            return
    if name in READS:
        with parent_read(run):
            return  # these native read tools have no matching post hook
    if name == "Bash" and args.get("run_in_background"):
        raise ValueError("Parent background work cannot hold a workspace lease")
    token = hashlib.sha256(json.dumps([name, args, payload.get("tool_use_id")],
                                      sort_keys=True).encode()).hexdigest()
    probe = name == "Bash" and command == PROBE
    first_pair = False
    with gate(run, True) as state:
        if state.get("quarantine") or any((run / "orchestration").glob("owner-*")):
            raise ValueError("Workspace ownership uncertain. Inspect the run before resuming.")
        if before:
            if state.get("active"):
                raise ValueError("Previous parent command has no matching PostToolUse. Check before resuming.")
            state["active"] = token
        elif state.get("active") == token:
            state.pop("active")
            # Any real, matched foreground shell invocation demonstrates both hooks, even
            # if the parent combined the probe with another command. Never infer this at startup.
            if name == "Bash" and command:
                first_pair = state.get("ready") is not True
                state["ready"] = True
        else:
            return
        safe_files.write(run / "orchestration/parent.json", json.dumps(state), run)
    if probe and not before:
        return context(run, force=True)
    if first_pair:
        # A policy query inside this very command saw the state before PostToolUse.
        return "Parent shell hooks verified (hooks_ready=true). Check delegate_policy before dispatch."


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
                raise ValueError("Check parent workspace state. " + HOOK_SETUP)
            if not state.get("active"):
                yield
                return
        if time.monotonic() >= deadline:
            raise WorkspaceBusy("Parent tool still owns workspace. Check the missing PostToolUse.")
        stop.wait(.1)
    raise InterruptedError("Cancelled before acquisition")
