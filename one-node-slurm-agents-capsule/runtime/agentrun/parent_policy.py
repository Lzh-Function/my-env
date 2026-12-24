"""Cooperative parent-work checks. Observe tool metadata without reading the workspace.

Requests have short-lived counters and direct-work exceptions. A review obligation
outlives the request, including a relaunch. Hooks do no RPCs and hold no workspace
lease. No command, tool output, user prompt or patch text is saved.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import shlex
import stat
import time
from pathlib import Path

import delegate_config
import safe_files
from review_snapshot import read_file
from routing import Policy, require, unique
from shared_lease import READS, patch_directory, shell_command
from shared_workspace import validate_paths

NATIVE_WRITES = {"Edit", "Write", "NotebookEdit", "write_file", "edit_file", "write_to_file",
                 "replace_file_content", "multi_replace_file_content", "sed_file", "notebook_edit"}
READ_COMMANDS = {"cat", "head", "tail", "rg", "grep", "find", "sed", "awk", "wc", "nl"}
DOCS = {".md", ".mdx", ".rst", ".tex", ".adoc", ".txt"}
HEADERS = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.MULTILINE)
LIMIT = 256
STATE = "orchestration/parent-work.json"
ERRORS = (ValueError, OSError, RecursionError)
HANDOFF = ("Delegate substantial work under the live policy. For necessary direct work record a "
           "short non-sensitive reason with `agent-delegate parent --reason 'REASON'` for this request.")
REVIEW = ("Before claiming completion, inspect `agent-delegate parent` and arrange independent review "
          "with `agent-delegate task --capability code_review --parent-review --path FILE --task '...'`. "
          "Include all relevant paths. Use --plan-id PLAN for related work in an open plan. "
          "Check the result before confirming. Do not duplicate a pending review.")


def _policy(policy):
    try:
        return policy or Policy(delegate_config.skills_dir() / "delegate/routing.json")
    except ERRORS:
        return None  # existing routing checks report the error, parent tools stay available


def _delegable(policy, capability):
    if not policy or not policy.enabled:
        return False
    # File extensions cannot tell us the user's language. If any applicable
    # rule assigns the work to the parent, avoid a speculative intervention.
    languages = {rule["when"].get("language") for rule in policy.rules
                 if rule["enabled"] and rule["when"]["capability"] == capability}
    routed = False
    for language in languages | {"unspecified"}:
        try:
            route = policy.resolve(capability, "standard", language)
        except ValueError:
            continue
        if route["executor"] == "parent":
            return False
        routed = True
    return routed


def _root(run, store):
    if store is not None:
        return Path(store)
    if Path(run) == Path("/runs") and Path("/reviewer-sessions").is_dir():
        return Path("/reviewer-sessions")
    return Path(run)


def _fresh(run, previous=None, request=""):
    info = Path(run).lstat()
    state = {"run": f"{info.st_dev}-{info.st_ino}", "request": request, "reason": "",
             "reads": 0, "sources": [], "edits": 0, "chars": 0, "lines": 0, "targets": [],
             "delegations": 0, "substantial": False, "advised": False, "pending": "",
             "revision": "", "review_due": False, "paths": [], "partial": False}
    if previous and previous["review_due"]:
        for key in ("revision", "review_due", "paths", "partial"):
            state[key] = previous[key]
    return state


def _read(run, store):
    root = _root(run, store)
    fresh = _fresh(run)
    if not os.path.lexists(root / STATE):
        return fresh
    data = json.loads(read_file(root / STATE, (root,), limit=512 * 1024, single_link=True), object_pairs_hook=unique)
    require(isinstance(data, dict) and data.keys() == fresh.keys()
            and all(type(data[k]) is type(v) for k, v in fresh.items()),
            "Invalid parent work record")
    require(all(isinstance(s, str) and re.fullmatch("[0-9a-f]{64}", s)
                for key in ("sources", "targets") for s in data[key])
            and (not data["revision"] or re.fullmatch("[0-9a-f]{32}", data["revision"]))
            and (not data["review_due"] or data["revision"]), "Invalid parent work scope")
    validate_paths(data["paths"], max_files=LIMIT)
    return data if fresh["run"] == data["run"] else _fresh(run, data)


def _lock_file(directory, name, cleanup):
    fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
    cleanup.callback(os.close, fd)
    info = os.fstat(fd)
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Unsafe parent work lock")
    return fd


def _try_lock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _acquire(fd, directory, marker, burst):
    """Allow up to one second for an active writer. Stop after 250 ms without evidence of one."""
    deadline = time.monotonic() + (1 if burst else .25)
    check = previous = None
    while not _try_lock(fd):
        now = time.monotonic()
        if now >= deadline:
            raise ValueError("Parent work record busy")
        if burst and (check is None or now >= check):
            # Atomic replacements show progress including older hooks. A new hook
            # also holds a zero-byte advisory marker during the first slow write.
            try:
                info = os.stat("parent-work.json", dir_fd=directory, follow_symlinks=False)
                version = info.st_ino, info.st_ctime_ns
            except FileNotFoundError:
                version = None
            if check is not None and version == previous and (marker is None or _try_lock(marker)):
                raise ValueError("Parent work record busy")
            previous, check = version, now + .25
        time.sleep(.005)


@contextlib.contextmanager
def _update(run, store, *, burst=False):
    root = _root(run, store)
    with contextlib.ExitStack() as cleanup:
        directory = safe_files.open_dir(root, ("orchestration",), create=True)
        cleanup.callback(os.close, directory)
        fd = _lock_file(directory, "parent-work.lock", cleanup)
        marker = None
        with contextlib.suppress(*ERRORS):
            marker = _lock_file(directory, "parent-work.writing", cleanup)
        _acquire(fd, directory, marker, burst)
        if marker is not None:
            with contextlib.suppress(OSError):
                _try_lock(marker)
        state = _read(run, root)
        original = state.copy()
        yield state
        if state != original:
            safe_files.write(root / STATE, json.dumps(state), root)
            with contextlib.suppress(*ERRORS):
                _record(Path(run), original, state)


def _record(run, old, new):
    """A new request can clear the reason and counters. Keep just the transitions.

    Never log inspected names, request hashes, commands, prompts or patch text.
    Clearing a review obligation may mean an explicit exclusion, not approval.
    """
    if new["reason"] and new["reason"] != old["reason"]:
        event = dict(kind="direct", reason=new["reason"])
    elif new["revision"] and new["revision"] != old["revision"]:
        event = {k: new[k] for k in ("revision", "partial", "review_due", "substantial", "edits")}
        event.update(kind="edit", added_paths=sorted(set(new["paths"]) - set(old["paths"])))
    elif old["review_due"] and not new["review_due"]:
        event = dict(kind="cleared", revision=old["revision"], review_due=False)
    else:
        return
    safe_files.append(run / "orchestration/parent-history.jsonl",
                      json.dumps(dict(event, at=time.time()), ensure_ascii=False) + "\n", run, single_link=True)


def _hash(value):
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()


def begin(run, request_key, *, store=None, policy=None):
    """Only an actual user request starts a new scope. Replayed calls are idempotent."""
    if not isinstance(request_key, str) or not request_key:
        return
    with contextlib.suppress(*ERRORS), _update(run, store) as state:
        key = _hash(request_key)
        if state["request"] != key:
            state.update(_fresh(run, state, key))


def status(run, *, store=None, policy=None):
    """Explicit parent inspection. Never interpolate paths or the exception text into a hook."""
    current = _policy(policy)
    state = _read(run, store)
    details = {key: state[key] for key in ("reads", "edits", "delegations", "substantial", "review_due",
                                            "paths", "partial")}
    return dict(details, enabled=bool(current and current.enabled), direct=bool(state["reason"]),
                revision=state["revision"] or None,
                enforcement=current.orchestration["enforcement"] if current else None)


def allow(run, reason, *, store=None, policy=None):
    """Record a parent-authored exception. It never satisfies a review or authorizes external actions."""
    require(isinstance(reason, str) and 4 <= len(reason.strip()) <= 320 and reason.isprintable(),
            "Give a short non-sensitive reason (4-320 characters)")
    current = _policy(policy)
    require(current and current.enabled, "Check routing policy before recording a direct-work exception")
    with _update(run, store) as state:
        state.update(reason=reason.strip(), pending="")
    return status(run, store=store, policy=current)


def delegated(run, capability, *, store=None, policy=None):
    """A new handoff starts a fresh observation window. Preserve outstanding review scope."""
    with contextlib.suppress(*ERRORS), _update(run, store) as state:
        state.update(delegations=state["delegations"] + 1, reads=0, sources=[], advised=False)
        if state["pending"] == "investigation":
            state["pending"] = ""
        if capability in ("implementation", "documentation"):
            state.update(edits=0, lines=0, chars=0, targets=[], substantial=False, pending="")


def reviewed(run, revision, *, store=None, policy=None):
    """The service verifies approval and coverage first. A concurrent edit invalidates the receipt."""
    with _update(run, store) as state:
        if not state["review_due"] or not revision or state["revision"] != revision:
            return False
        state.update(revision="", review_due=False, paths=[], partial=False, edits=0, targets=[],
                     lines=0, chars=0, substantial=False, pending="")
        return True


def _shell(text):
    """Conservative hints for common simple commands. Never infer edits from arbitrary scripts."""
    if not text or len(text) > 1024 * 1024:
        return None
    directory = patch_directory(text)
    if directory is not None:
        kind, paths, chars, lines = _patch(text)
        return kind, [os.path.join(directory, item) for item in paths], chars, lines
    first = text.split("\n", 1)[0]
    try:
        argv = shlex.split(first)
    except ValueError:
        return None
    if not argv:
        return None
    program, args = os.path.basename(argv[0]), argv[1:]
    # The delegation service observes list/read/search for both CLI and MCP.
    if program not in READ_COMMANDS | {"printf", "echo", "tee"}:
        return None
    if not any(c in first for c in "|;&$`"):
        if program == "sed" and len(args) >= 3 and args[0] in ("-i", "--in-place"):
            paths = args[3:] if args[1] in ("-e", "--expression") else args[2:]
            if paths and paths[0] == "--":
                paths = paths[1:]
            if paths and not any(t.startswith("-") or set(t) & set("*?[]") for t in paths):
                return "edit", paths, len(first), 1
            return None
        if program in ("cat", "printf", "echo", "tee"):
            match = re.search(r"(?:^|\s)>>?\s*([\w./-]+)(?=\s*(?:$|<<))", first)
            if match or (program == "tee" and len(args) == 1 and not args[0].startswith("-")):
                return "edit", [match[1] if match else args[0]], len(text), text.count("\n") + 1
    return ("read", [text], 0, 0) if program in READ_COMMANDS else None


def _patch(text):
    names = [m[1].strip() for m in HEADERS.finditer(text)]
    changes = [line for line in text.splitlines() if line.startswith(("+", "-"))]
    return "edit", names, sum(map(len, changes)), len(changes)


def _signal(payload):
    if payload.get("agent_id"):
        return None
    name, args = payload.get("tool_name"), payload.get("tool_input") or {}
    if not isinstance(name, str) or not isinstance(args, dict):
        return None
    path = args.get("file_path") or args.get("path") or args.get("notebook_path")
    if name in READS:
        return "read", [path or args.get("pattern") or name], 0, 0
    if name in NATIVE_WRITES:
        chunks = [x for k in ("content", "new_string", "old_string", "new_source")
                  if isinstance(x := args.get(k), str)]
        chars, lines = args.get("edit_chars"), args.get("edit_lines")
        return ("edit", [path], chars if type(chars) is int else sum(map(len, chunks)),
                lines if type(lines) is int else sum(x.count("\n") + 1 for x in chunks))
    if name == "apply_patch":
        return _patch(shell_command(args))
    if name == "Bash":
        return _shell(shell_command(args))
    return None


def _workspace_paths(payload, targets):
    """Lexical paths only. Do not resolve symlinks or copy files to detect an edit."""
    root = os.environ.get("AGENTRUN_WORKSPACE", "/workspace")
    args = payload["tool_input"]
    cwd = args.get("cwd") or payload.get("cwd") or root
    names, partial = set(), False
    for item in targets:
        if not isinstance(item, str) or not item:
            partial = True
            continue
        path = os.path.normpath(os.path.join(cwd if isinstance(cwd, str) else root, item))
        if not path.startswith(root.rstrip("/") + "/"):
            continue  # scratch, the run's session log, temporary files
        relative = os.path.relpath(path, root)
        if relative.endswith((".log", ".out", ".err")):
            continue
        try:
            validate_paths([relative])
        except ValueError:
            partial = True
            continue
        if len(names) < LIMIT:
            names.add(relative)
        else:
            partial = True
    return sorted(names), partial


def _edit(state, payload, signal, policy):
    _, targets, chars, lines = signal
    names, partial = _workspace_paths(payload, targets)
    if not names:
        return None
    capability = ("documentation" if names and all(Path(p).suffix.lower() in DOCS for p in names)
                  else "implementation")
    if not _delegable(policy, capability):
        return None
    settings = policy.orchestration
    touched = sorted(set(state["targets"]) | {_hash(p) for p in names})
    edits = state["edits"] + 1
    significant = len(names) > 1 or chars >= 512 or lines >= 12
    chars, lines = state["chars"] + chars, state["lines"] + lines
    substantial = (state["substantial"] or not settings["allow_parent_small_edits"]
                   or len(touched) >= 3 or chars >= 4096 or lines >= 80
                   or edits >= 6 and (chars >= 512 or lines >= 24)
                   or settings["enforcement"] == "strict" and significant)
    all_paths = sorted(set(state["paths"]) | set(names))
    state.update(targets=touched[:LIMIT], edits=edits, chars=chars, lines=lines,
                 revision=secrets.token_hex(16), partial=state["partial"] or partial or len(all_paths) > LIMIT,
                 paths=all_paths[:LIMIT], review_due=state["review_due"] or substantial and settings["require_review"],
                 substantial=substantial)
    return significant


def before(run, payload, *, store=None, policy=None):
    """A denial must happen before acquiring a lease. Never block reads, tests or bookkeeping."""
    with contextlib.suppress(*ERRORS):
        signal = _signal(payload)
        if not signal or signal[0] != "edit":
            return None
        current = _policy(policy)
        if not current or not current.enabled or current.orchestration["enforcement"] == "advisory":
            return None
        state = _read(run, store)
        if state["reason"]:
            return None
        previous = state["substantial"]
        significant = _edit(state, payload, signal, current)
        if significant is None:
            return None
        if (not current.orchestration["allow_parent_small_edits"]
                or current.orchestration["enforcement"] == "strict" and not previous and state["substantial"]
                or previous and significant):
            return "Orchestrator. " + HANDOFF
    return None


def _claim(state):
    kind = state["pending"]
    state["pending"] = ""
    if kind == "investigation":
        return ("Orchestrator. If substantial investigation remains, hand off independent investigations "
                "together. Continue ordinary reads, integration checks and tests as needed.")
    if kind == "edit":
        note = "" if state["reason"] else HANDOFF
        if state["review_due"]:
            note = (note + " " + REVIEW).strip()
        return "Orchestrator. " + note if note else None
    return None


def guidance(run, *, store=None, policy=None):
    """Antigravity receives PostToolUse guidance at the following PreInvocation."""
    with contextlib.suppress(*ERRORS):
        if not _read(run, store)["pending"]:
            return None
        current = _policy(policy)
        if current and current.enabled:
            with _update(run, store) as state:
                return _claim(state)
    return None


def inspected(run, action, args, *, store, policy):
    """One successful lookup per first page, regardless of transport. Persist only digests."""
    if action not in ("list", "read", "search") or args.get("offset", 0):
        return None
    source = json.dumps([action, args.get("path"), args.get("query")], ensure_ascii=False)
    return after(run, {"tool_name": "Read", "tool_input": {"path": source}}, store=store, policy=policy)


def after(run, payload, *, store=None, policy=None):
    """Only observe successful calls. Return one reminder per threshold crossing."""
    if payload.get("hook_event_name") in ("PostToolUseFailure", "PermissionDenied") or payload.get("error"):
        return None
    response = payload.get("tool_response")
    if isinstance(response, dict) and (response.get("is_error") or response.get("interrupted")):
        return None
    with contextlib.suppress(*ERRORS):
        signal = _signal(payload)
        current = _policy(policy) if signal else None
        if not current or not current.enabled:
            return None
        # Only tool observations can use the longer burst budget. Administrative
        # calls can run under the scheduler lock and retain the original bound.
        with _update(run, store, burst=True) as state:
            if signal[0] == "read":
                if state["reason"] or state["advised"] or not _delegable(current, "investigation"):
                    return None
                sources = {_hash(x) for x in signal[1] if isinstance(x, str)}
                state["reads"] += 1
                state["sources"] = sorted(sources | set(state["sources"]))[:4]
                if state["reads"] >= 12 and len(state["sources"]) >= 4:
                    state.update(advised=True, pending="investigation")
            else:
                previous = state["substantial"]
                if _edit(state, payload, signal, current) is not None and not previous and state["substantial"]:
                    state["pending"] = "edit"
            if payload.get("agent") != "antigravity":
                return _claim(state)
    return None
