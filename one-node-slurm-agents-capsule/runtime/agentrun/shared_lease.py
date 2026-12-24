"""Cooperative exclusion between interactive tool hooks and the shared task service.
The host's existing .agentrun.lock still owns exclusion between managed runs.
"""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import shlex
import time
from pathlib import Path

import safe_files

PROBE = "true agentrun-orchestrator-probe"
HOOK_SETUP = (f"Run `{PROBE}` alone in the parent shell tool, then check delegate_policy. "
              "If hooks_ready is still false, check PreToolUse and PostToolUse before retrying.")
READS = {"Read", "Grep", "Glob", "read_file", "view_file", "view_file_outline", "view_code_item",
         "view_content_chunk", "list_dir", "find_by_name", "grep_search"}
WAIT_HINT = ("Finish the turn for event delivery when idle. If unavailable, use "
             "agent-delegate wait-any --timeout 300 as one foreground command without a lease. "
             "Do not start a heartbeat loop.")
CONTROL = re.compile(r"""agent-delegate (?:policy|plan|parent|list|search|process|wait-any|read(?:-artifact)?|session-log|task(?:-status|-wait|-result|-control)?)"""
                     r"""(?:[ \t]+(?:\\\n[ \t]*)?(?:[\w./=、。・-]+|(?:--[a-z-]+=)?(?:'[^'\n]*'|"[^"\n$`\\]*")))*""")
PATCH_WRAPPER = re.compile(r"(?:^|&&)\s*(?:apply_patch|applypatch)\s*<<")


class WorkspaceBusy(ValueError):
    kind = "workspace_busy"


PREVIOUS_OWNER = ("Workspace busy or ownership uncertain. Check agent-delegate policy. With legacy_parent_actions, "
                  "use standalone agent-delegate list, search, read or process while an old investigation runs.")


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


def verification_available(run):
    """Nonblocking hint only. Actual reads and confirmation always take their own leases."""
    if not os.path.lexists(run / "orchestration"):
        return True
    try:
        with parent_read(run):
            return True
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        return False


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
                    if any(path.glob("owner-read-*")):
                        raise WorkspaceBusy(PREVIOUS_OWNER) from error
                    hint = ("Wait for the writer's notice without polling status."
                            if any(path.glob("owner-*")) else
                            "A capture or publication can briefly block a command. "
                            "Try delegate_list, delegate_search or delegate_read for workspace inspection.")
                    raise WorkspaceBusy("Workspace busy. " + hint + " Run-local delegate_process, task controls "
                                        "and agent-delegate session-log remain available.") from error
                time.sleep(.01)
        yield parent_state(run)
    finally:
        os.close(fd)


@contextlib.contextmanager
def parent_read(run, *, service=False):
    """Capture readers share this gate. Exclude publication until the last read ends."""
    root = run / "orchestration"
    with gate(run, False) as state:
        if any(root.glob("owner-read-*")):
            raise WorkspaceBusy(PREVIOUS_OWNER)
        if state.get("quarantine") or (root / "quarantine").exists() or state.get("active") or any(root.glob("owner-*")):
            raise WorkspaceBusy("Workspace busy or ownership uncertain. Wait for the writer or inspect task status.")
        if not service:
            yield
            return
        # Like native reads, register with scoped publishers, allowing other
        # readers to proceed and keeping expensive I/O out of the scheduler.
        marker = root / ("reader-service-" + secrets.token_hex(16))
        with gate(run, True, name="native-reads", wait=.2):
            safe_files.write(marker, b"", run)
        try:
            yield
        finally:
            marker.unlink(missing_ok=True)


def session_key(payload):
    return hashlib.sha256(str(payload.get("session_id", "")).encode()).hexdigest()


def turn_key(payload):
    if payload.get("turn_id"):
        return hashlib.sha256(str(payload["turn_id"]).encode()).hexdigest()
    return None


def shell_command(args):
    """Only unwrap a complete shell argv. Arbitrary argv never becomes a trusted control via its last argument."""
    command = args.get("command")
    if isinstance(command, str):
        return command.strip()
    if isinstance(command, list) and command and all(isinstance(word, str) for word in command):
        if (len(command) == 3 and command[0] in ("sh", "bash", "/bin/sh", "/bin/bash", "/usr/bin/bash")
                and command[1] in ("-c", "-lc")):
            return command[2].strip()
        return shlex.join(command)
    return ""


def patch_directory(command):
    """Recognize Codex's apply_patch heredoc, optionally preceded by a cd."""
    match = PATCH_WRAPPER.search(command)
    if match:
        if not match.start():
            return ""
        with contextlib.suppress(ValueError):
            prefix = shlex.split(command[:match.start()])
            if len(prefix) == 2 and prefix[0] == "cd":
                return prefix[1]
    return None


def _call_key(ident):
    if isinstance(ident, str) and ident:
        return hashlib.sha256(ident.encode()).hexdigest()
    return None


def _patch_rejected(payload, call):
    """Codex issues no PostToolUse for invalid patches. Only accept a matching terminal result.

    Check a bounded tail only after a missing Post, never infer release by elapsed time.
    Keep all transcript content out of state, diagnostics and hook output.
    """
    from history_export import open_transcript

    try:
        path = Path(payload.get("transcript_path") or "")
        root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
        if not path.name.endswith(f"-{payload['session_id']}.jsonl"):
            return False
        with open_transcript(path, root) as stream:
            info = os.fstat(stream.fileno())
            if info.st_nlink != 1:
                return False
            start = max(0, info.st_size - 65536)
            data = os.pread(stream.fileno(), 65536, start)
            if start:
                data = data.partition(b"\n")[2]
        for line in reversed(data.splitlines()):
            if b'"call_id"' not in line:
                continue
            item = json.loads(line)
            if not isinstance(item, dict):
                continue
            result = item.get("payload")
            if (item.get("type") != "response_item" or not isinstance(result, dict)
                    or _call_key(result.get("call_id")) != call):
                continue
            meta = result.get("internal_chat_message_metadata_passthrough")
            return (result.get("type") in ("function_call_output", "custom_tool_call_output")
                    and isinstance(meta, dict) and meta.get("turn_id") == payload["turn_id"]
                    and isinstance(result.get("output"), str)
                    and result["output"].startswith(("apply_patch verification failed:", "patch rejected:")))
    except (OSError, TypeError, ValueError, RecursionError):
        pass
    return False


def recover_rejected_patch(payload, run):
    """On the next tool, including a delegate control, release a provably rejected Codex patch."""
    turn = turn_key(payload)
    if not turn or not payload.get("session_id") or not payload.get("transcript_path") or payload.get("agent_id"):
        return
    with contextlib.suppress(OSError, ValueError, RecursionError):
        previous = parent_state(run)
        call = previous.get("patch_call")
        if (call and previous.get("active_session") == session_key(payload)
                and previous.get("active_turn") == turn and _patch_rejected(payload, call)):
            with gate(run, True, wait=.2) as state:
                if previous == state:
                    clear_active(state)
                    safe_files.write(run / "orchestration/parent.json", json.dumps(state), run)


def clear_active(state):
    for key in ("active", "active_session", "active_turn", "patch_call", "patch_wrapper"):
        state.pop(key, None)


def end_parent_turn(payload, run):
    """A terminal event can close abandoned foreground calls from this parent only."""
    if not payload.get("session_id") or payload.get("agent_id") or not (run / "orchestration").is_dir():
        return
    session = session_key(payload)
    turn = turn_key(payload)
    interrupted = payload.get("hook_event_name") == "Interrupt"
    if interrupted and not turn:
        return
    readers = list((run / "orchestration").glob("reader-" + session + "-*"))
    if readers and not interrupted:  # Codex Interrupt applies to Bash/apply_patch only.
        with gate(run, False, wait=2):
            for marker in readers:
                marker.unlink(missing_ok=True)
    if parent_state(run).get("active_session") == session:
        with gate(run, True, wait=2) as state:
            if (state.get("active_session") == session
                    and (state.get("active_turn") == turn or (not interrupted and not state.get("active_turn")))):
                clear_active(state)
                safe_files.write(run / "orchestration/parent.json", json.dumps(state), run)


def parent_hook(payload, before, run=None):
    run = run or Path(os.environ.get("AGENTRUN_DIR", "/runs"))
    name = payload.get("tool_name")
    args = payload.get("tool_input") or {}
    command = shell_command(args)
    if before:
        recover_rejected_patch(payload, run)
    # Claude also matches shell monitors against Bash, but never emits their
    # corresponding Bash PostToolUse. Match Monitor explicitly in PreToolUse.
    if name == "Monitor":
        if not command or re.fullmatch(r"agent-delegate wait-any(?: --timeout [0-9]+)?", command):
            return  # WebSocket or a bounded run-local wait
        raise ValueError("Monitor shell commands cannot hold a workspace lease. " + WAIT_HINT)
    # Only plain control invocations, never pipelines, redirects, expansions or multiple commands.
    # Let the first policy query prove the shell hook pair too. Subsequent
    # control calls must stay available while delegated work holds the workspace.
    if name == "Bash" and command in ("agent-resources", "agent-resources --json", "agent-delegate resources"):
        return
    if name == "Bash" and CONTROL.fullmatch(command) and (command != "agent-delegate policy" or hooks_ready(run)):
        return
    if name == "Bash" and args.get("run_in_background"):
        raise ValueError("Parent background work cannot hold a workspace lease. " + WAIT_HINT)
    token = hashlib.sha256(json.dumps([name, args, payload.get("tool_use_id")],
                                      sort_keys=True).encode()).hexdigest()
    session = session_key(payload)
    turn = turn_key(payload)
    call = _call_key(payload.get("tool_use_id")) if turn and payload.get("session_id") else None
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
            # Only registration races with a publisher. A finished tool must
            # be able to retire its marker even during a long parent lookup.
            with gate(run, False, wait=2):
                marker.unlink(missing_ok=True)
        return
    probe = name == "Bash" and command == PROBE
    failed = payload.get("hook_event_name") in ("PostToolUseFailure", "PermissionDenied")
    first_pair = False
    # Absorb the brief acquisition of a snapshot instead of making the model
    # handle a spurious failure on its first command after dispatch.
    with gate(run, True, wait=.35 if before else 2) as state:
        if before:
            if state.get("quarantine") or (root / "quarantine").exists() or any(root.glob("owner-*")):
                raise ValueError("Workspace ownership uncertain. Inspect the run before resuming.")
            if any(root.glob("reader-*")):
                raise WorkspaceBusy("Workspace busy. Wait for the parent read to complete.")
            if state.get("active"):
                # Codex redirects Bash apply_patch heredocs internally. Only the
                # nested tool gets a Post, with a different tool_use_id. Transfer
                # this exact parent call atomically, never grant a second lease.
                outer = state.get("patch_call")
                linked = (outer and call and state.get("active_session") == session
                          and state.get("active_turn") == turn)
                if (linked and name == "apply_patch" and state.get("patch_wrapper")
                        and _call_key(payload.get("parent_tool_use_id")) == outer):
                    state.pop("patch_wrapper")
                else:
                    raise ValueError("Previous parent command has no matching PostToolUse. "
                                     "Finish the current foreground call or end this turn for cleanup. " + WAIT_HINT)
            elif call and name == "apply_patch":
                state["patch_call"] = call
            elif call and name == "Bash" and patch_directory(command) is not None:
                state.update(patch_call=call, patch_wrapper=True)
            state["active"] = token
            state["active_session"] = session
            if turn:
                state["active_turn"] = turn
        elif (state.get("active") == token and state.get("active_session", session) == session
              and (not state.get("active_turn") or state["active_turn"] == turn_key(payload))):
            clear_active(state)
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
                if (state.get("quarantine") or (run / "orchestration/quarantine").exists()
                        or any((run / "orchestration").glob("owner-read-*"))):
                    raise ValueError("Workspace ownership uncertain. Check the interrupted tasks.")
                if not state.get("ready"):
                    raise ValueError(HOOK_SETUP)
                readers = (write or scoped) and any((run / "orchestration").glob("reader-*"))
                if not state.get("active") and not readers:
                    yield
                    return
        if time.monotonic() >= deadline:
            raise WorkspaceBusy("Parent tool still owns workspace. Check the missing PostToolUse.")
        stop.wait(.1)
    raise InterruptedError("Cancelled before acquisition")
