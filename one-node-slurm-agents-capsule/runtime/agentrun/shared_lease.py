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
READS = {"Read", "Grep", "Glob", "read_file", "view_file", "view_file_outline", "view_code_item",
         "view_content_chunk", "list_dir", "find_by_name", "grep_search"}
CONTROL = re.compile(r"""agent-delegate (?:policy|read(?:-artifact)?|session-log|task(?:-status|-wait|-result|-control)?)"""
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
def gate(run, exclusive, *, name="lease", wait=0):
    path = run / "orchestration"
    path.mkdir(exist_ok=True)
    if path.is_symlink():
        raise ValueError("Unsafe orchestration directory")
    fd = os.open(path / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if time.monotonic() >= deadline:
                    raise WorkspaceBusy("Workspace busy. Use delegate_read during investigations or "
                                        "delegate_read_artifact for an exact experiment log. "
                                        "For a hook log use only agent-delegate session-log 'summary'. "
                                        "Wait for a task notice without polling status.") from error
                time.sleep(.01)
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


def session_key(payload):
    return hashlib.sha256(str(payload.get("session_id", "")).encode()).hexdigest()


def end_parent_turn(payload, run):
    """A terminal event can close abandoned foreground calls from this parent only."""
    if not payload.get("session_id") or payload.get("agent_id") or not (run / "orchestration").is_dir():
        return
    session = session_key(payload)
    readers = list((run / "orchestration").glob("reader-" + session + "-*"))
    if readers:
        with gate(run, False, wait=2), gate(run, True, name="native-reads", wait=2):
            for marker in readers:
                marker.unlink(missing_ok=True)
    if parent_state(run).get("active_session") == session:
        with gate(run, True, wait=2) as state:
            if state.get("active_session") == session:
                state.pop("active", None)
                state.pop("active_session")
                safe_files.write(run / "orchestration/parent.json", json.dumps(state), run)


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
    if name == "Bash" and args.get("run_in_background"):
        raise ValueError("Parent background work cannot hold a workspace lease")
    token = hashlib.sha256(json.dumps([name, args, payload.get("tool_use_id")],
                                      sort_keys=True).encode()).hexdigest()
    session = session_key(payload)
    root = run / "orchestration"
    if name in READS:
        # Scoped editors hold a shared lock on this second file throughout
        # publication. Register the native read before returning from Pre.
        marker = root / ("reader-" + session + "-" + token)
        if before:
            with parent_read(run), gate(run, True, name="native-reads", wait=.2):
                if marker.exists():
                    raise WorkspaceBusy("Identical read already running. Use delegate_read.")
                safe_files.write(marker, token, run)
        else:
            with gate(run, False, wait=2), gate(run, True, name="native-reads", wait=2):
                marker.unlink(missing_ok=True)
        return
    probe = name == "Bash" and command == PROBE
    failed = payload.get("hook_event_name") == "PostToolUseFailure"
    first_pair = False
    with gate(run, True, wait=0 if before else 2) as state:
        if before:
            if state.get("quarantine") or any(root.glob("owner-*")):
                raise ValueError("Workspace ownership uncertain. Inspect the run before resuming.")
            if any(root.glob("reader-*")):
                raise WorkspaceBusy("Workspace busy. Wait for the parent read to complete.")
            if state.get("active"):
                raise ValueError("Previous parent command has no matching PostToolUse. Check before resuming.")
            state["active"] = token
            state["active_session"] = session
        elif state.get("active") == token and state.get("active_session", session) == session:
            state.pop("active")
            state.pop("active_session", None)
            # Any real, matched foreground shell invocation demonstrates both hooks, even
            # if the parent combined the probe with another command. Never infer this at startup.
            if name == "Bash" and command and not failed:
                first_pair = state.get("ready") is not True
                state["ready"] = True
        else:
            return
        safe_files.write(run / "orchestration/parent.json", json.dumps(state), run)
    if probe and not before and not failed:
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
def child_lease(run, write, stop, *, scoped=False, timeout=30):
    deadline = time.monotonic() + timeout
    while not stop.is_set():
        with contextlib.ExitStack() as stack:
            try:
                state = stack.enter_context(gate(run, write))
                if scoped:
                    stack.enter_context(gate(run, False, name="native-reads"))
            except WorkspaceBusy:
                pass  # release any partially acquired locks before waiting
            else:
                if not state.get("ready") or state.get("quarantine"):
                    raise ValueError("Check parent workspace state. " + HOOK_SETUP)
                readers = (write or scoped) and any((run / "orchestration").glob("reader-*"))
                if not state.get("active") and not readers:
                    yield
                    return
        if time.monotonic() >= deadline:
            raise WorkspaceBusy("Parent tool still owns workspace. Check the missing PostToolUse.")
        stop.wait(.1)
    raise InterruptedError("Cancelled before acquisition")
