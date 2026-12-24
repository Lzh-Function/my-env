#!/usr/bin/env python3
"""Block dangerous shell commands and file-tool access to secret resources.

Handles all agent tool formats:
  - Claude/Codex Bash:      tool_input.command (Antigravity run_command, via worker_hook.py)
  - Claude Read/Edit/Write: tool_input.file_path
  - Codex apply_patch:      tool_input.command (the patch text; only its file headers are checked)

Shell commands are checked twice. First the whole text the v1.0 way (the regular expressions
below), then command by command (shell_words.py): every line, every part of a pipeline or a
list, $( ), backquotes and `bash -c`, with env/timeout/nohup/... prefixes and absolute program
paths seen through, and words with quotes, globs (`.cred*`, `.en[v]`) or brace lists removed
the way the shell would expand them. What either check refuses is refused. When a quote or
$( ) is left open, or the line cannot be split, the whole text is also searched for ssh/sudo
at the start of any line. Like the other guards it prevents mistakes; it is not the isolation
boundary (the container is).
"""

from __future__ import annotations

import fnmatch
import json
import os
import posixpath
import re
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ beside the hooks (the folder is shared, often read-only)
from shell_words import COMMAND_START, commands, name, unclosed, words

# Secret and auth files, matched as paths. Kept to concrete file names so that
# ordinary words such as "token" (tokenizer, --max-new-tokens) or "secret" are
# not blocked. Environment variables are not covered: values passed into the
# capsule are readable by the agent by design.
SECRET_PATH_RE = re.compile(
    r"(\.ssh/|\bid_rsa\b|\bid_ed25519\b|\bauth\.json\b|\.credentials\.json\b"
    r"|(^|[\s/'\"=:])\.env(\.[\w.-]+)?($|[\s/'\";|&)])"
    r"|(^|[\s/'\"=:])secrets/|\.bashrc\b|\.workspace_rc\b)",
    re.IGNORECASE,
)
# The same files as names, for a glob or a brace list that would expand to one (.cred*, .en[v], .{env,x}).
SECRET_NAMES = (".env", ".credentials.json", "auth.json", "id_rsa", "id_ed25519", ".bashrc", ".workspace_rc",
                ".ssh", "secrets")
GLOB_CHARS = set("*?[")
DESTROY_RE = re.compile(
    r"rm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+[/~]"
    r"|rm\s+-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*\s+[/~]"
    r"|\bmkfs\b"
)
# ssh and sudo are forbidden regardless of arguments
FORBIDDEN_CMD_RE = re.compile(r"(^|[|;&]\s*)\s*(ssh|sudo)\s")
FORBIDDEN_PROGRAMS = {"ssh", "sudo"}
# For a line with an open quote or $( ): ssh/sudo at any command start of any line.
FORBIDDEN_TEXT_RE = re.compile(COMMAND_START + r"(ssh|sudo)(\s|$)", re.MULTILINE)
# rm -r of these (or of everything in them) is refused even without -f.
CONTAINER_HOME = "/home/sandbox"
PROTECTED_DIRS = {"/", "/home", CONTAINER_HOME, "/workspace", "/runs", "/scratch"}
HOME_WORDS = ("${HOME}", "$HOME", "~")

# Codex apply_patch file headers: "*** Add File: path", "*** Move to: path", ...
PATCH_PATH_RE = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.MULTILINE)


def _get_targets(payload: dict) -> tuple[str, list[str]]:
    """Return (shell command, file paths) from any hook payload format."""
    inp = payload.get("tool_input", {})
    command = inp.get("command", "")
    if not isinstance(command, str):
        command = " ".join(map(str, command))
    if payload.get("tool_name") == "apply_patch" or command.lstrip().startswith("*** Begin Patch"):
        # The patch body is file content, not a command: only check the files it touches.
        return "", [m.strip() for m in PATCH_PATH_RE.findall(command)]
    path = inp.get("file_path", "") or (inp.get("path", "") if payload.get("tool_name") in ("Grep", "Glob") else "")
    return command, [path] if path else []


def _braces(word: str, limit: int = 64) -> list[str]:
    """The words a brace list expands to: `.{env,x}` -> `.env`, `.x` (bounded)."""
    out, todo = [], [word]
    while todo and len(out) < limit:
        current = todo.pop()
        match = re.search(r"\{([^{}]*,[^{}]*)\}", current)
        if not match:
            out.append(current)
            continue
        for part in match.group(1).split(","):
            todo.append(current[:match.start()] + part + current[match.end():])
    return out + todo


def _glob_names_secret(word: str) -> bool:
    """A path whose glob part could match a secret file name (`.cred*`, `.en[v]`, `auth*.json`).

    A pattern must start with at least two plain characters and say enough to aim at a secret:
    a hidden name (`.b*`), three plain characters first (`id_*`, `sec*`) or four in all (`au*.json`).
    So `*.json`, `a*`, `id*` or `se*` stay allowed."""
    for part in word.split("/"):
        if not GLOB_CHARS & set(part):
            continue
        prefix = re.split(r"[*?\[]", part, maxsplit=1)[0]
        plain = re.sub(r"\[[^\]]*\]|[*?]", "", part)
        if len(prefix) < 2 or not (prefix.startswith(".") or len(prefix) >= 3 or len(plain) >= 4):
            continue
        if any(fnmatch.fnmatchcase(secret, part) for secret in SECRET_NAMES):
            return True
    return False


def is_secret_word(word: str) -> bool:
    """A shell word (quotes already removed) naming a secret file, a pattern the shell expands to
    one, or the ssh folder itself (`cd ~/.ssh`). `grep "auth.*"` or `find -name 'id_*'` are text:
    their * ? [ { are inside quotes, so the shell does not expand them."""
    if ".ssh" in word.rstrip("/").split("/"):
        return True
    if not getattr(word, "expands", False):
        return bool(SECRET_PATH_RE.search(word))
    return any(SECRET_PATH_RE.search(each) or _glob_names_secret(each) for each in _braces(word))


def _home_target(target: str) -> str:
    for home in HOME_WORDS:
        if target == home or target.startswith(home + "/"):
            return CONTAINER_HOME + target[len(home):]
    return target


def _protected_target(target: str) -> bool:
    """`/`, `~`, `$HOME`, `/workspace`, `/runs`, ... themselves (or `.../*`), however they are written."""
    target = _home_target(target)
    if not target.startswith("/"):
        return False
    while True:  # "dir/*", "dir/.*" and "dir/." remove what is in dir
        stripped = re.sub(r"/(\*|\.\*|\.)$", "", target)
        if stripped == target:
            break
        target = stripped or "/"
    target = "/" + posixpath.normpath(target).lstrip("/")
    return target in PROTECTED_DIRS


def _destroys(argv: list[str]) -> bool:
    """mkfs; `rm -r -f` (however the options are written) of a path from / or the home, as
    DESTROY_RE refuses in the plain text; and `rm -r` of /, the home, /workspace, /runs, ..."""
    program = name(argv[0])
    if program.startswith("mkfs"):
        return True
    if program != "rm":
        return False
    recursive = force = False
    targets, options = [], True
    for arg in argv[1:]:
        if options and arg == "--":
            options = False
        elif options and arg.startswith("--"):
            recursive = recursive or arg == "--recursive"
            force = force or arg == "--force"
        elif options and arg.startswith("-") and arg != "-":
            recursive = recursive or "r" in arg or "R" in arg
            force = force or "f" in arg
        else:
            targets.append(arg)
    if not recursive:
        return False
    if force and any(_home_target(t).startswith("/") for t in targets):
        return True
    return any(_protected_target(t) for t in targets)


def unbounded_wait(cmd, checked, argvs):
    """Catch literal foreground heartbeat loops before a parent shell reserves the workspace."""
    if "done" not in checked or not re.search(
            r"(?:while\s+(?:true|:)|until\s+false)\s*(?:;|\n)\s*do\b|for\s*\(\(\s*;\s*;\s*\)\)", cmd):
        return False
    programs = {name(argv[0]) for argv in argvs}
    return ("sleep" in programs and not programs.intersection({"break", "exit", "return"})
            and not any(name(word) == "timeout" for word in checked))


def main() -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
        cmd, paths = _get_targets(payload)
    except json.JSONDecodeError:
        cmd, paths, payload = raw, [], {}

    def block(reason: str) -> int:
        print(json.dumps({"decision": "block", "reason": reason}))
        print(reason, file=sys.stderr)
        return 2

    # The line command by command. A line this cannot split is searched as plain text instead.
    argvs, checked, plain = [], [], False
    if cmd:
        try:
            argvs, checked, plain = commands(cmd), words(cmd), unclosed(cmd)
        except Exception:  # noqa: BLE001 - fall back to the plain-text search, never let it through
            plain = True

    if cmd and (SECRET_PATH_RE.search(cmd) or any(is_secret_word(word) for word in checked)):
        return block("Secret and auth files must not be accessed.")
    if cmd and (DESTROY_RE.search(cmd) or any(_destroys(argv) for argv in argvs)):
        return block("Destructive system commands are not allowed.")
    if cmd and (FORBIDDEN_CMD_RE.search(cmd) or any(name(argv[0]) in FORBIDDEN_PROGRAMS for argv in argvs)
                or (plain and FORBIDDEN_TEXT_RE.search(cmd))):
        return block("ssh and sudo are not allowed.")
    for path in paths:
        if SECRET_PATH_RE.search(path):
            return block("Reading or writing secret files is forbidden.")
    if os.environ.get("AGENTRUN_ROLE") == "orchestrator":
        try:
            # A denied tool may never emit a Post event. Providers can run
            # sibling guards in parallel, so check them here before reserving.
            if payload.get("tool_name") in ("Bash", "Monitor"):
                import check_login_node
                import check_pip_forbidden
                import check_sbatch_forbidden
                import git_branch_guard
                for guard in (check_login_node, check_pip_forbidden, check_sbatch_forbidden, git_branch_guard):
                    if guard.check(raw):
                        return 2
                # A parallel procwatch PreToolUse denial also has no matching Post.
                # Use the same parser, only from the managed read-only extension.
                extension = Path("/opt/agentrun-extensions/agent-procwatch")
                if (os.environ.get("PROCWATCH_GUARD") != "off" and
                        (extension / "agent_procwatch/shellscan.py").is_file()):
                    sys.path.insert(0, str(extension))
                    from agent_procwatch import shellscan
                    args = payload.get("tool_input") or {}
                    # Inspect the very same payload as the parallel extension,
                    # including argv and stdin that happens to look like patch text.
                    # An older mounted extension converts argv with str().
                    if hasattr(shellscan, "pretool_denial"):
                        refused = shellscan.pretool_denial(args.get("command"), args.get("run_in_background"))
                    else:
                        refused = shellscan.backgrounding(str(args.get("command") or ""))
                    if refused:
                        return block("Use procwatch start NAME -- COMMAND for background work, "
                                     "then finish the turn for notifications. Only if the listener is unavailable, "
                                     "use agent-delegate wait-any --timeout 300.")
            sys.path.insert(0, "/opt/agentrun")
            from shared_lease import WAIT_HINT, parent_hook
            if payload.get("tool_name") == "Bash" and unbounded_wait(cmd, checked, argvs):
                return block("An unbounded sleep loop would keep the parent workspace busy. " + WAIT_HINT)
            if not payload.get("agent_id"):
                import parent_policy
                denial = parent_policy.before(Path(os.environ.get("AGENTRUN_DIR", "/runs")), payload)
                if denial:
                    return block(denial)
            parent_hook(payload, True)
        except Exception as error:
            return block("Shared workspace unavailable: " + str(error))
    if os.environ.get("AGENTRUN_SHARED_JOB") == "1" and cmd:
        try:
            from session_log import runtime
            runtime("resource_activity").mark(Path(os.environ.get("AGENTRUN_DIR", "/runs")), payload, True)
        except Exception:
            pass  # telemetry is optional and the lease may already be held
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
