#!/usr/bin/env python3
"""Block dangerous shell commands and file-tool access to secret resources.

Handles all agent tool formats:
  - Claude/Codex Bash:      tool_input.command (Antigravity run_command, via worker_hook.py)
  - Claude Read/Edit/Write: tool_input.file_path; NotebookEdit notebook_path; Grep/Glob path (and glob)
  - Claude Grep (and agy's grep tools): also refused over a folder that holds the CLIs' login
    files (/, the home, /runs, ~/.codex, ~/.claude, ...) unless its glob leaves those files out
  - Codex apply_patch:      tool_input.command (the patch text; only its file headers are checked)

Shell commands are split into the commands they run (shell_words.py): every line, every part
of a pipeline or a list, $( ) and `bash -c`, with env/timeout/nohup/... prefixes and absolute
program paths seen through. When a quote or $( ) is left open, the whole text is also searched
the plain way. A payload this hook cannot read is blocked, not let through.
Like the other guards it prevents mistakes; it is not the isolation boundary.
"""

from __future__ import annotations

import fnmatch
import json
import os
import posixpath
import re
import sys

from shell_words import COMMAND_START, command_text, commands, name, unclosed, words

# Secret and auth files, matched as paths. Kept to concrete file names so that
# ordinary words such as "token" (tokenizer, --max-new-tokens) or "secret" are
# not blocked. Environment variables are not covered: values passed into the
# capsule are readable by the agent by design.
SECRET_PATH_RE = re.compile(
    r"(\.ssh/|\bid_rsa\b|\bid_ed25519\b|\bauth\.json\b|\.credentials\.json\b"
    r"|(^|[\s/'\"=:])\.env(\.[\w.-]+)?($|[\s/'\";|&)])"
    r"|(^|[\s/'\"=:])secrets/|\.bashrc\b|\.workspace_rc\b|\bantigravity-oauth-token\b)",
    re.IGNORECASE,
)
# The same files as names, for a glob or a brace list that would expand to one (.cred*, .en[v], .{env,x}).
SECRET_NAMES = (".env", ".credentials.json", "auth.json", "id_rsa", "id_ed25519", ".bashrc", ".workspace_rc",
                ".ssh", "secrets", "antigravity-oauth-token")
GLOB_CHARS = set("*?[")
SECRET_DIRS = {".ssh", "secrets"}
# The CLIs' login files in a home (runtime/agentrun/lib/basics.sh AUTH_FILES) and the ssh folder.
# A content search (Grep) rooted at one of these or at a folder above them is refused.
HOME_SECRETS = (".claude/.credentials.json", ".codex/auth.json", ".gemini/antigravity-cli/antigravity-oauth-token",
                ".ssh")
RUN_HOME = "/runs/home"  # the run's home, as the run folder shows it
RUNS_FOLDER = ".agent-runs"  # agentrun's runs folder in a repository: every run's home
# ssh and sudo are forbidden regardless of arguments
FORBIDDEN_PROGRAMS = {"ssh", "sudo"}
# For a line with an open quote or $( ): the v1 search over the whole text, at any command start.
FORBIDDEN_TEXT_RE = re.compile(COMMAND_START + r"(ssh|sudo)(\s|$)", re.MULTILINE)
# rm -r of these (or of everything in them) is refused; anything below them is the agent's to clean.
CONTAINER_HOME = "/home/sandbox"
PROTECTED_DIRS = {"/", "/home", CONTAINER_HOME, "/workspace", "/runs", "/scratch"}

# Codex apply_patch file headers: "*** Add File: path", "*** Move to: path", ...
PATCH_PATH_RE = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.MULTILINE)
# File tools name their target differently: Read/Edit/Write file_path, NotebookEdit notebook_path,
# Grep/Glob path (Grep's glob filter too).
PATH_KEYS = ("file_path", "notebook_path", "path", "glob")


def _get_targets(payload) -> tuple[str, list[str]]:
    """Return (shell command, file paths) from any hook payload format."""
    command = command_text(payload)
    if isinstance(payload, dict) and (payload.get("tool_name") == "apply_patch"
                                      or command.lstrip().startswith("*** Begin Patch")):
        # The patch body is file content, not a command: only check the files it touches.
        return "", [m.strip() for m in PATCH_PATH_RE.findall(command)]
    tool_input = payload.get("tool_input") if isinstance(payload, dict) else None
    paths = []
    for key in PATH_KEYS:
        value = tool_input.get(key) if isinstance(tool_input, dict) else None
        if isinstance(value, str) and value:
            paths.append(value)
        elif value is not None and not isinstance(value, str):
            raise ValueError(f"tool_input.{key} is not text")
    return command, paths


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


def is_secret_path(word: str) -> bool:
    """A secret file, or a pattern that expands to one. A shell word is a pattern only when its
    * ? [ { are outside quotes (`grep "auth.*"`, `find -name 'id_*'` are text); a tool's path or
    glob, which has no `expands`, is always taken as a pattern."""
    if not getattr(word, "expands", True):
        return bool(SECRET_PATH_RE.search(word))
    return any(SECRET_PATH_RE.search(each) or _glob_names_secret(each) for each in _braces(word))


def is_secret_word(word: str) -> bool:
    """A shell word naming a secret file, or the ssh folder itself (`cd ~/.ssh`, `ls /home/sandbox/.ssh`)."""
    return is_secret_path(word) or ".ssh" in word.rstrip("/").split("/")


def is_secret_tool_path(path: str) -> bool:
    """A file tool's target: also the secret folders themselves (Grep or Glob over ~/.ssh, secrets)."""
    return is_secret_path(path) or bool(SECRET_DIRS & set(path.rstrip("/").split("/")))


def _search_root(path: str, cwd) -> str:
    """The absolute, normalized folder a search starts from (the tool's cwd when no path is given)."""
    base = cwd if isinstance(cwd, str) and cwd.startswith("/") else "/workspace"
    home = os.environ.get("HOME") or CONTAINER_HOME
    if path == "~" or path.startswith("~/"):
        path = home + path[1:]
    return posixpath.normpath(posixpath.join(base, path or "."))


def _glob_leaves_out(glob, secret: str) -> bool:
    """Grep's glob filter cannot match the secret file (`*.py` leaves out auth.json).
    A negated glob (`!*.py`) keeps everything else, so it leaves nothing out."""
    if not isinstance(glob, str) or not glob:
        return False
    for pattern in _braces(glob):
        if pattern.startswith("!") or any(fnmatch.fnmatchcase(candidate, pattern) for candidate in (
                posixpath.basename(secret), secret, secret.lstrip("/"))) or fnmatch.fnmatchcase(secret, "*/" + pattern):
            return False
    return True


def search_covers_secrets(path: str, cwd, glob) -> bool:
    """A content search from `path` would read a CLI login file or the ssh folder (B-safety#8):
    the search starts at one of them or above them, and its glob does not leave them out.
    Anywhere in a repository's .agent-runs (other runs' homes) counts as above them."""
    root = _search_root(path, cwd)
    if RUNS_FOLDER in root.split("/"):
        locations = [posixpath.join(root, "home", secret) for secret in HOME_SECRETS]
    else:
        locations = [posixpath.join(home, secret) for home in sorted(_home_dirs() | {RUN_HOME})
                     for secret in HOME_SECRETS]
        locations = [each for each in locations
                     if root == "/" or each == root or each.startswith(root + "/")]
    return any(not _glob_leaves_out(glob, each) for each in locations)


def _content_search(payload) -> bool:
    tool = payload.get("tool_name") if isinstance(payload, dict) else None
    return isinstance(tool, str) and (tool == "Grep" or "grep" in tool.lower())


def _home_dirs() -> set[str]:
    homes = {CONTAINER_HOME}
    home = os.environ.get("HOME")
    if home and home.startswith("/"):
        homes.add(posixpath.normpath(home))
    return homes


def _protected_target(target: str) -> bool:
    """`/`, `~`, `$HOME`, `/workspace`, `/runs` themselves (or `.../*`), however they are written."""
    for home in ("${HOME}", "$HOME", "~"):
        if target == home or target.startswith(home + "/"):
            target = CONTAINER_HOME + target[len(home):]
            break
    if not target.startswith("/"):
        return False
    while True:  # "dir/*", "dir/.*" and "dir/." remove what is in dir
        stripped = re.sub(r"/(\*|\.\*|\.)$", "", target)
        if stripped == target:
            break
        target = stripped or "/"
    target = "/" + posixpath.normpath(target).lstrip("/")
    return target in PROTECTED_DIRS | _home_dirs()


def _destroys(argv: list[str]) -> bool:
    program = name(argv[0])
    if program.startswith("mkfs"):
        return True
    if program != "rm":
        return False
    recursive, targets, options = False, [], True
    for arg in argv[1:]:
        if options and arg == "--":
            options = False
        elif options and arg.startswith("--"):
            recursive = recursive or arg == "--recursive"
        elif options and arg.startswith("-") and arg != "-":
            recursive = recursive or "r" in arg or "R" in arg
        else:
            targets.append(arg)
    return recursive and any(_protected_target(t) for t in targets)


def main() -> int:
    raw = sys.stdin.read()

    def block(reason: str) -> int:
        print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
        print(reason, file=sys.stderr)
        return 2

    try:
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = raw
        cmd, paths = _get_targets(payload)
        argvs = commands(cmd) if cmd else []
        checked = words(cmd) if cmd else []
        open_quote = bool(cmd) and unclosed(cmd)
        search = None
        if _content_search(payload):
            tool_input = payload.get("tool_input") or {}
            search = (tool_input.get("path") or tool_input.get("file_path") or "", payload.get("cwd"),
                      tool_input.get("glob"))
    except Exception as error:  # noqa: BLE001 - an unreadable call is refused, never let through
        return block(f"安全確認のフックがこの呼び出しを読めなかったので止めました（{type(error).__name__}）。")

    if cmd and (SECRET_PATH_RE.search(cmd) or any(is_secret_word(word) for word in checked)):
        return block("Secret and auth files must not be accessed.")
    if any(_destroys(argv) for argv in argvs):
        return block("Destructive system commands are not allowed.")
    if any(name(argv[0]) in FORBIDDEN_PROGRAMS for argv in argvs) or (open_quote and FORBIDDEN_TEXT_RE.search(cmd)):
        return block("ssh and sudo are not allowed.")
    for path in paths:
        if is_secret_tool_path(path):
            return block("Reading or writing secret files is forbidden.")
    if search and search_covers_secrets(*search):
        return block("この場所の下には CLI の認証ファイル（または ~/.ssh）があるため、ここからの検索は止めました。"
                     "path を作業に要るフォルダに絞るか、glob で対象のファイルを絞ってください。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
