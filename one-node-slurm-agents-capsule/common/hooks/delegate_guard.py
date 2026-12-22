#!/usr/bin/env python3
"""PreToolUse guard for a delegated worker (AGENTRUN_ROLE=delegate); inert in every other role.

A delegate (`agent-delegate start`, runtime/agentrun/delegate.py) works in a private copy of the
repository under /runs/delegations/<id>/work; the requesting agent reviews and applies its changes.
An in_place delegation works in /workspace itself instead: the service sets AGENTRUN_DELEGATE_WORKDIR
to /workspace (to the work copy otherwise; unset, the work copy is assumed). Its delegate may write in
/workspace, but not Git's data, agentrun's own files or the settings and instructions agent CLIs read
(IN_PLACE_PROTECTED, at any depth), may cd within /workspace, and may not run the git commands that
write the repository's index, objects, refs or settings (IN_PLACE_GIT_DENIED, a branch or reflog that is
not only listed, checkout TREE-ISH --); every other rule below applies to it alike, with /workspace in
place of the work copy.
This hook keeps it from the mistakes that would break that arrangement:

- starting another agent or agentrun service (agent-delegate, agent-review, agentrun, claude,
  codex, agy), or anything in the background (nohup, setsid, disown, a trailing `&` also in a script the
  line runs, coproc, tmux, screen, Claude's `run_in_background` and Monitor). procwatch is allowed only when the session has the procwatch
  extension, which the service then sets up with this delegation's own records folder (PROCWATCH_DIR is
  /runs/delegations/<id>/runtime/processes): its run, start, wait, status, tail, list and stop, with
  procwatch's options written in full, `--log FILE` checked as a write, and the command after `--` checked as
  any command. What procwatch starts keeps AGENTRUN_DELEGATION_ID, so the service stops it when the turn ends;
  a line may therefore not set or unset AGENTRUN_DELEGATION_ID, PROCWATCH_DIR or PROCWATCH_NOTIFY_INBOX, nor
  run a command with an empty environment (env -i, exec -c);
- git operations that change history, branches or settings (commit, push, checkout <branch>,
  switch, stash but `stash list` / `stash show`, reset, clean, rebase, merge, worktree, update-ref, config,
  remote, tag, ...), a git alias (a subcommand that is not one of git's commands),
  `gh` and git-remote-agentrun;
- touching the original repository (`git -C /workspace`, GIT_DIR=/workspace/.git and the other git
  location variables, a tool call whose working directory is under /workspace or /runs) and writing
  under /workspace, /runs (its own work copy and its scratch folder $AGENTRUN_DIR/scratch, where Claude
  Code's scratchpad is, excepted), /home/sandbox (its own HOME excepted, but not the instructions and
  settings agentrun writes there: HOME_OWNED), the delegation service's /tmp/agentrun-delegate or the session
  store's /reviewer-sessions (agentrun's records of delegations and the CLIs' conversations; its own CLI's
  STORE_TOOL_WRITTEN folder excepted), through a file tool, a Codex patch (also the apply_patch helper run
  from the shell), an output redirection or a common file command (cp, mv, tee, sed -i, patch, `cp -t DIR`
  and a copy into a folder as DIR/basename(SOURCE), `tar -C DIR`, `make -C DIR`, `unzip -d DIR`, perl -i,
  `awk -i inplace`, sort -o, curl -o, wget -O / -P, tar -cf, zip, uniq's and split's output, ...); restoring
  them in place (git restore / checkout -- PATH); removing them (rm, the sources of mv); a link to them (ln, cp -s / -l); find -exec /
  -execdir / -ok / -okdir / -delete from a starting point in or above them;
- a cd / pushd / env -C / uv --directory / --project to anything but a literal path outside those protected
  folders (and not /). The line is followed as bash runs it (_Walk): each relative word is checked against
  each directory its command may run in. After `cd X &&` the rest of that && chain runs only in X; after
  `;` or a newline the cd may have failed; ( ) and pipeline elements keep the directory; inside if / case /
  loops / { } and in a line that defines a function nothing is narrowed. `function NAME { ... }` and
  `NAME() { ... }` bodies, the here-string or here-document a shell (also `bash /dev/stdin`) or
  `source /dev/stdin` runs, and the $( ) and `...` of a here-document whose delimiter is not quoted, are split
  as commands. env's options are read as getopt_long does (`--ch` =
  `--chdir`, `-vC DIR`);
- what the guard could not follow: a command word that is not literal (a variable, $( ), `...`, $'...',
  glob or brace), a script built at run time (eval, bash -c, a here-string with $( ), <( )), a shell
  reading its script from a pipe, a process substitution (`< <(...)`) or another descriptor (`<&3`), an
  ambiguous or unknown env option, setting HOME / CDPATH / DIRSTACK / BASH_ALIASES / BASHOPTS in any form,
  alias, trap with a command, shopt cdable_vars / expand_aliases;
- reading other processes' environment (/proc/<pid>/environ).

Not followed: scripts in files (`bash x.sh`, `source x.sh`), what programs write by themselves, a
variable in a path argument (`rm -rf "$d"`), the files find -L reaches through links, the files inside a
folder copied recursively and those of rsync's trailing-slash source, sed's `w` command, and an
arithmetic `(( $x ))` whose first word is a variable is refused (write `(( x ))`).

The runtime asks the delegate to make `true agentrun-guard-canary-<hex>` its first command. When
this hook sees that token it creates $AGENTRUN_DIR/canary/<token>: the runtime's proof that the
guards really run in the delegate's CLI. Missing, the delegation stops as guards_inactive.

Payloads: Claude Code and Codex hand theirs directly (tool_name, tool_input, cwd) and read a block
from exit status 2; Antigravity's come through worker_hook.py, which translates them. `cwd` is the
directory the call runs in: Codex reports an exec call's `workdir` there (checked with codex 0.174),
and worker_hook.py puts run_command's `Cwd` there. Like the other
guards this prevents mistakes; it is not the isolation boundary. On an internal error the call is
denied with the error (never let through).
"""

from __future__ import annotations

import fnmatch
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys

sys.dont_write_bytecode = True  # no __pycache__ beside the hooks (the folder is shared, often read-only)
# _Splitter and _unwrap (split() below runs them as shell_words._split does) give each command with the
# words dropped before it (nohup, setsid, env ... are wrappers the public commands() sees through) and
# its redirection targets; the heredoc helpers find body text.
import shell_words
from shell_words import (
    ASSIGNMENT,
    COMMAND_START,
    MAX_DEPTH,
    SHELLS,
    UV_VALUE_OPTIONS,
    _backquote_end,
    _closing,
    _heredoc_delimiter,
    _join,
    _skip_here_bodies,
    _Splitter,
    _State,
    _unwrap,
    name,
)

CANARY = re.compile(r"agentrun-guard-canary-[0-9a-f]{8,128}(?![0-9A-Za-z_-])")
DELEGATION_ID = re.compile(r"d-[0-9]{8}-[0-9]{6}-[0-9a-f]{6}")
WORKSPACE = "/workspace"
RUNS = "/runs"
CONTAINER_HOME = "/home/sandbox"
# The delegation service's socket folder (runtime/agentrun/agent-delegate).
SERVICE = "/tmp/agentrun-delegate"
# The session store's reviewers folder: the delegations' persistent copies (delegates/, whose state.json and
# threads.jsonl continue_from and answers for earlier runs read) and the delegate CLIs' own conversations
# (delegate-<p>, which the CLI mostly writes itself, not through a tool call; the folders in STORE_TOOL_WRITTEN
# it fills through its file tools).
STORE = "/reviewer-sessions"
# The folders of the delegate's own conversation store that its CLI fills through ordinary file tools (relative
# to STORE/delegate-<AGENTRUN_AGENT>, which prepare_home links into the delegate's HOME): agy's per-conversation
# artifacts (task.md, implementation_plan.md, ...; not its generated .system_generated/ records) and Claude
# Code's plan files.
STORE_TOOL_WRITTEN = {"antigravity": ".gemini/antigravity-cli/brain", "claude": ".claude/plans"}
# Where the delegate works, as the service sets it (agent_cli.DELEGATE_WORKDIR): its work copy, or /workspace
# for an in_place delegation.
WORKDIR_VARIABLE = "AGENTRUN_DELEGATE_WORKDIR"
# Names an in_place delegate may not write in /workspace, in any folder: Git's data, agentrun's own files, and
# the settings and instructions agent CLIs read (Claude Code and Codex read CLAUDE.md / AGENTS.md of subfolders
# too, Codex repository skills from .agents/, Antigravity workspace rules from .agent/, direnv a .envrc in any
# folder).
IN_PLACE_PROTECTED = {".git", ".agentrun.lock", ".agent-runs", ".claude", ".codex", ".gemini", ".agents", ".agent",
                      ".mcp.json", ".envrc", "CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", "AGENTS.override.md",
                      "GEMINI.md"}
# git commands that write the repository's own index, objects, refs, reflogs or settings: in place, that is the
# requesting agent's /workspace/.git. (apply --index / --cached / --3way / -N / --intent-to-add, restore --staged,
# checkout TREE-ISH --, a branch that is not only listed and a reflog that is not only shown are refused as well:
# check_git.)
IN_PLACE_GIT_DENIED = {"add", "stage", "rm", "mv", "update-index", "read-tree", "fetch", "gc", "prune", "repack",
                       "notes", "replace", "symbolic-ref", "sparse-checkout", "submodule", "maintenance",
                       "commit-graph", "multi-pack-index", "pack-refs", "rerere", "lfs", "hash-object", "write-tree",
                       "commit-tree", "mktree", "mktag", "unpack-objects", "pack-objects", "prune-packed",
                       "checkout-index", "bisect", "filter-branch", "fast-import", "index-pack", "update-server-info",
                       "init", "init-db", "subtree", "merge-index", "merge-octopus", "merge-one-file", "merge-ours",
                       "merge-recursive", "merge-recursive-ours", "merge-recursive-theirs", "merge-resolve",
                       "merge-subtree"}
# The options of `git branch` that only list branches (any other word renames, deletes, creates or configures
# one; a cluster of the short ones, `-avv`, is read as they are), and the prefixes of those written with their value
# or negated.
BRANCH_LIST_OPTIONS = {"-a", "--all", "-r", "--remotes", "-l", "--list", "-v", "-vv", "--verbose", "--show-current",
                       "-i", "--ignore-case"}
BRANCH_LIST_PREFIXES = ("--list", "--format=", "--sort=", "--contains", "--merged", "--no-merged", "--points-at",
                        "--color", "--column", "--abbrev", "--no-color", "--no-column", "--no-abbrev",
                        "--no-contains")
# The `git reflog` forms that only read (`git reflog` alone shows HEAD's, and so does one that starts with an
# option: `git reflog -n 5` is `git reflog show -n 5`).
REFLOG_READ = ([], ["show"], ["list"], ["exists"])

AGENTS = {"agent-delegate", "agent-review", "agentrun", "claude", "codex", "agy"}
BACKGROUND = {"nohup", "setsid", "disown", "tmux", "screen"}
GIT_DENIED = {"commit", "push", "switch", "stash", "reset", "clean", "rebase", "merge", "worktree", "update-ref",
              "config", "remote", "tag", "pull", "cherry-pick", "revert", "am"}
# git options that take their value as the next word (before the subcommand).
GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env",
                     "--super-prefix", "--list-cmds", "--attr-source"}
GIT_TARGET_OPTIONS = {"-C", "--git-dir", "--work-tree"}
# git_commands() fills it.
GIT_COMMANDS: set[str] | None = None
FORBIDDEN_PROGRAMS = {"gh", "git-remote-agentrun"}
# For a line with an open quote or $( ) (its split may have swallowed the rest): these programs at any
# command start of any line, as the other guards search such a line.
FALLBACK_RE = re.compile(COMMAND_START + r"(agent-delegate|agent-review|agentrun|claude|codex|agy|gh|nohup|setsid"
                         r"|disown|tmux|screen|procwatch)(\s|$)", re.MULTILINE)

# The delegate HOME's instructions and settings, relative to it: agentrun writes them (delegate_config) and
# every later delegation of the same agent in the session reads them, so the delegate may not write them.
HOME_OWNED = (".codex/config.toml", ".codex/AGENTS.md", ".codex/AGENTS.override.md", ".codex/hooks.json",
              ".codex/rules", ".codex/prompts", ".codex/skills", ".gemini/GEMINI.md", ".gemini/config",
              ".claude/settings.json", ".claude/settings.local.json", ".claude/CLAUDE.md", ".claude/skills",
              ".claude.json")
# Environment variables that point git at another repository, index or object store (like git -C).
GIT_LOCATIONS = {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"}
# Builtins whose VAR=value arguments set variables for the rest of the line.
DECLARE = {"export", "declare", "typeset", "local", "readonly"}
# Variables the guard's path checks depend on, which a line may therefore not set in any form (VAR=, env, export
# and the other DECLARE builtins, printf -v, read, mapfile, for, unset, ${VAR:=...}, a nameref): the reason.
VARIABLES = {
    "HOME": "Setting or unsetting HOME is not allowed for delegated work: ~, $HOME and a bare cd would then lead "
            "somewhere the guard does not check. Use absolute paths.",
    "CDPATH": "Setting CDPATH is not allowed for delegated work: cd would then go somewhere other than the path it "
              "names. Use cd with an absolute path.",
    "DIRSTACK": "Setting DIRSTACK is not allowed for delegated work: popd would then go somewhere the guard does not "
                "see. Use cd with an absolute path.",
    "BASH_ALIASES": "Setting BASH_ALIASES is not allowed for delegated work: it defines aliases, which can run "
                    "commands the guard does not see. Write the command directly.",
    "BASHOPTS": "Setting BASHOPTS is not allowed for delegated work: it turns on shell options (cdable_vars, "
                "expand_aliases) that let cd and aliases go where the guard does not see.",
    "AGENTRUN_DELEGATION_ID": "Setting or unsetting AGENTRUN_DELEGATION_ID is not allowed for delegated work: agentrun "
                              "finds the processes of your delegation by it, to stop them when your turn ends.",
    "PROCWATCH_DIR": "Setting PROCWATCH_DIR is not allowed for delegated work: procwatch keeps your delegation's "
                     "records in the folder agentrun gave it. Use procwatch as it is set up.",
    "PROCWATCH_NOTIFY_INBOX": "Setting PROCWATCH_NOTIFY_INBOX is not allowed for delegated work: the inbox belongs to "
                              "the requesting agent's session. Wait for your processes with procwatch wait.",
}
if os.environ.get("AGENTRUN_ORCHESTRATOR_CHILD") == "1":
    for key in ("CUDA_VISIBLE_DEVICES", "NVIDIA_VISIBLE_DEVICES", "AGENTRUN_ORCHESTRATOR_CHILD"):
        VARIABLES[key] = "Keep the assigned GPU visibility. Return any additional GPU checks in parent_runs."
# Builtins that set the variables they name, with their options that take a value (letters).
NAME_SETTERS = {"read": "adinNptu", "mapfile": "dnOsuCc", "readarray": "dnOsuCc", "unset": "", "getopts": ""}
# shopt options that let cd or an alias go where the guard does not see.
SHELL_OPTIONS = {"cdable_vars", "expand_aliases"}
# The files through which `source` / `.` read their script from standard input; a shell (bash FILE) reads it
# through the same files, but takes `-` after `--` as a file named `-`.
STDIN_FILES = {"/dev/stdin", "/dev/fd/0", "/proc/self/fd/0", "-"}
STDIN_SCRIPTS = STDIN_FILES - {"-"}
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# ${VAR:=value} / ${VAR=value} assign VAR when it is unset or empty.
DEFAULT_ASSIGNMENT = re.compile(r"\$\{(" + "|".join(VARIABLES) + r"):?=")
# The most directories one line may be in after its cd / pushd (each relative cd after `;` can double them).
MAX_DIRECTORIES = 64
# Compound commands, by the reserved word that opens or closes them (`for` and `select` are command words to
# shell_words); inside one the guard does not narrow where a command runs (_Walk). `do` opens nothing after a
# loop's own head.
COMPOUND_OPENERS, COMPOUND_CLOSERS = {"if", "case", "{", "while", "until"}, {"fi", "esac", "}", "done"}
LOOP_HEADS = {"while", "until", "for", "select"}
# Words before a cd that still run it in the line's own shell (builtin cd, command cd, time cd, ! cd); any
# other wrapper (env, nice, timeout, xargs, ...) runs an external cd, which moves nothing.
CD_IN_SHELL = {"builtin", "command", "time", "-p", "--", "!"}
# GNU env 9.x's long options (getopt_long also takes any unambiguous prefix): the short option each stands for
# ("" when it has none) and whether it takes a value ("required", "optional" or "").
ENV_LONG_OPTIONS = {"argv0": ("a", "required"), "ignore-environment": ("i", ""), "null": ("0", ""),
                    "unset": ("u", "required"), "chdir": ("C", "required"), "default-signal": ("", "optional"),
                    "ignore-signal": ("", "optional"), "block-signal": ("", "optional"),
                    "list-signal-handling": ("", ""), "debug": ("v", ""), "split-string": ("S", "required"),
                    "help": ("", ""), "version": ("", "")}
# env's short options that take a value (the rest of the word, or the next word), and those that take none.
ENV_SHORT_VALUES, ENV_SHORT_FLAGS = "aCSu", "iv0"
EMPTY_ENVIRONMENT = ("Running a command with an empty environment (`env -i`, `env -`, `exec -c`) is not allowed for "
                     "delegated work: it drops HOME, so ~ and a bare cd would lead somewhere the guard does not check, "
                     "and AGENTRUN_DELEGATION_ID, by which agentrun finds your delegation's processes to stop them "
                     "when your turn ends. Unset only the variables you need to.")
NOT_LITERAL = ("the guard follows a directory change only to a literal path: no variable (other than $HOME), "
               "$( ), `...`, $'...', glob, ~user, `cd -` or `pushd +N`, and not inside a script built from "
               "those. Use an absolute literal path, or paths relative to the current directory without cd.")
NOT_LITERAL_COMMAND = ("the guard follows only a command word written literally: no variable (other than $HOME), "
                       "$( ), `...`, $'...', glob or brace expansion. Write the program name as it is.")
COMPUTED_SCRIPT = ("A script built while the line runs (`eval \"$(...)\"`, `bash -c \"...$(...)...\"`, a here-string "
                   "or <( ) with $( ), or a variable as the script) is not allowed for delegated work: the guard follows "
                   "only literal text. Run the commands directly, or put the script in single quotes.")
BACKGROUND_AMPERSAND = ("Starting processes in the background (a trailing `&`) is not allowed for delegated work: "
                        "run commands in the foreground and wait for them.")

# procwatch (the agent-procwatch extension, agent_procwatch/cli.py): the subcommands a delegate may use, and their
# options as procwatch's argparse defines them, each with whether it takes a value. --log names a file procwatch
# writes; an abbreviated option (argparse takes `--lo` for --log) is refused rather than guessed.
PROCWATCH_ACTIONS = {"run", "start", "wait", "status", "tail", "list", "stop"}
PROCWATCH_OPTIONS = {"--log": True, "--name": True, "--detach-after": True, "--running": False, "-n": True,
                     "--lines": True, "--timeout": True, "--signal": True, "--grace": True, "-h": False,
                     "--help": False}
GLOB_CHARACTERS = re.compile(r"([*?\[\]{}])")

# Tools that only read; any other tool that names a file (Write, Edit, NotebookEdit, agy's write_file,
# replace_file_content, ...) is treated as writing it.
READ_TOOLS = {"Read", "Glob", "Grep", "LS", "read_file", "view_file", "view_file_outline", "view_code_item",
              "view_content_chunk", "view_image", "list_dir", "find_by_name", "grep_search"}
BACKGROUND_TOOLS = {"Monitor"}
# Codex apply_patch file headers: "*** Add File: path", "*** Move to: path", ...
PATCH_PATH_RE = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.MULTILINE)
# A shell command running Codex's apply_patch helper (or its alias applypatch): its patch (a here-document,
# here-string or argument) names the files it writes.
PATCH_PROGRAM_RE = re.compile(r"(?<![\w.-])(?:apply_patch|applypatch)(?![\w.-])")
ENVIRON = re.compile(r"^/proc/[^/]+/environ$")

# File commands whose path arguments are all written, and those that write only their last one.
WRITE_ALL = {"tee", "touch", "mkdir", "rm", "rmdir", "truncate", "unlink", "chmod", "chown", "shred"}
WRITE_LAST = {"cp", "mv", "install", "ln", "rsync"}
# find actions that run a command or remove what find finds; and those that write a file named by the next word.
FIND_ACTIONS = {"-exec", "-execdir", "-ok", "-okdir", "-delete"}
FIND_COMMANDS = {"-exec", "-execdir", "-ok", "-okdir"}
FIND_WRITES = {"-fprint", "-fprint0", "-fls", "-fprintf"}
# Options that name the folder a command writes into: (short option, long option) per program.
TARGET_DIRECTORY = {"cp": ("-t", "--target-directory"), "mv": ("-t", "--target-directory"),
                    "install": ("-t", "--target-directory"), "ln": ("-t", "--target-directory"),
                    "tar": ("-C", "--directory"), "make": ("-C", "--directory"), "unzip": ("-d", None)}
# patch options whose value is the next word (or the rest of the word), as short letters; the long forms
# map to theirs ("" for those that name no file). -d, -o, -r and -B name what patch writes, -i what it reads.
PATCH_SHORT_VALUES = set("BdDFgioprVxYz")
PATCH_LONG_VALUES = {"--prefix": "B", "--directory": "d", "--ifdef": "D", "--fuzz": "F", "--get": "g",
                     "--input": "i", "--output": "o", "--strip": "p", "--reject-file": "r", "--version-control": "V",
                     "--basename-prefix": "Y", "--suffix": "z", "--quoting-style": "", "--reject-format": "",
                     "--read-only": ""}
# sed options whose value is the next word (or the rest of the word): -e/-f give the script.
SED_SCRIPT_OPTIONS, SED_VALUE_OPTIONS = {"e", "f"}, {"e", "f", "l"}
# Commands that write a file named by an option or an operand (output_files()): the short options of each that take
# a value (the rest of the word or the next word) and its long options that take the next word as one.
OUTPUT_PROGRAMS = {
    "sort": ("kotST", ("--output",)),
    "curl": ("AbcCdDeEFHKmoPQrtTuUwxXyYz", ("--output",)),
    "wget": ("aAbBDeiIlOoPQRtTUwX", ("--output-document", "--directory-prefix")),
    "tar": ("bCfFgHIKLNTVX", ("--file",)),
    "zip": ("bnOPstZ", ("--output-file",)),
    "awk": ("eEfFilv", ("--assign", "--exec", "--field-separator", "--file", "--include", "--load", "--source")),
    "uniq": ("fsw", ("--check-chars", "--skip-chars", "--skip-fields")),
    "split": ("abClnt", ("--additional-suffix", "--bytes", "--filter", "--line-bytes", "--lines", "--number",
                         "--separator", "--suffix-length")),
}
OUTPUT_PROGRAMS["gawk"] = OUTPUT_PROGRAMS["awk"]
# Redirections that only read their target (`<`, a here-string, a duplicated input descriptor).
READ_REDIRECTIONS = {"<", "<<<", "<&"}
# The uv options whose value names only what uv reads (a requirements file, an interpreter, a wheel, ...), and
# xargs' options that take their value as the next word (as shell_words._unwrap skips them).
UV_INPUT_OPTIONS = {"--with", "-w", "--with-editable", "--with-requirements", "--python", "-p", "--env-file",
                    "--config-file", "--find-links", "-f", "--from"}
XARGS_VALUE_OPTIONS = {"-a", "-d", "-E", "-I", "-L", "-n", "-P", "-s", "--arg-file", "--delimiter", "--max-lines",
                       "--max-args", "--max-procs", "--max-chars", "--process-slot-var"}
HOME_WORDS = ("${HOME}", "$HOME", "~")
PATH_STARTS = ("/",) + HOME_WORDS
# Where the file tools put the file they act on (Claude's NotebookEdit says notebook_path).
FILE_KEYS = ("file_path", "notebook_path")


class Denied(Exception):
    """The tool call is refused; the text is the reason the model reads."""


def deny(reason: str) -> int:
    print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
    print(reason, file=sys.stderr)
    return 2


# ---------------------------------------------------------------------------
# paths
# ---------------------------------------------------------------------------

def home() -> str:
    value = os.environ.get("HOME", "")
    return posixpath.normpath(value) if value.startswith("/") else ""


def own_folders() -> tuple[str, ...]:
    """The places under /runs the delegate may write: its work copy (not in place) and its scratch folder
    ($AGENTRUN_DIR/scratch, Claude Code's CLAUDE_CODE_TMPDIR; agent_cli.environment). Never the rest
    of its runtime folder (the guard canary is there). Empty when the delegation is unknown."""
    ident = os.environ.get("AGENTRUN_DELEGATION_ID", "")
    if not DELEGATION_ID.fullmatch(ident):
        return ()
    scratch = f"{RUNS}/delegations/{ident}/runtime/scratch"
    return (scratch,) if in_place() else (f"{RUNS}/delegations/{ident}/work", scratch)


def in_place() -> bool:
    """Whether the delegate works in /workspace itself (WORKDIR_VARIABLE is /workspace). Any other value under
    /workspace or /runs must be this delegation's own work copy; otherwise the call is refused (RuntimeError)."""
    value = os.environ.get(WORKDIR_VARIABLE, "")
    if value == WORKSPACE:
        return True
    if value and (not value.startswith("/") or posixpath.normpath(value) != value):
        raise RuntimeError(f"{WORKDIR_VARIABLE} is not a normalised absolute path: {value!r}")
    ident = os.environ.get("AGENTRUN_DELEGATION_ID", "")
    if (under(value, WORKSPACE) or under(value, RUNS)) and value != f"{RUNS}/delegations/{ident}/work":
        raise RuntimeError(f"{WORKDIR_VARIABLE}={value} is neither this delegation's work copy nor {WORKSPACE}")
    return False


def in_place_protected(path: str) -> str | None:
    """The name of IN_PLACE_PROTECTED that the absolute, normalised path under /workspace runs through, or None."""
    return next((part for part in path[len(WORKSPACE):].split("/") if part in IN_PLACE_PROTECTED), None)


def under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def absolute(word: str, cwd: str) -> str:
    """The absolute, normalised path a word names (~ and $HOME are the delegate's HOME)."""
    for prefix in HOME_WORDS:
        if (word == prefix or word.startswith(prefix + "/")) and home():
            word = home() + word[len(prefix):]
            break
    if not word.startswith("/"):
        word = posixpath.join(cwd, word)
    return posixpath.normpath(word)


def store_tool_folder() -> str | None:
    """The folder of the session store this delegate's CLI fills through its file tools (STORE_TOOL_WRITTEN)."""
    agent = os.environ.get("AGENTRUN_AGENT", "")
    return f"{STORE}/delegate-{agent}/{STORE_TOOL_WRITTEN[agent]}" if agent in STORE_TOOL_WRITTEN else None


def forbidden_write(path: str) -> str | None:
    """Why a write to this absolute, normalised path is refused; None when it may be written."""
    if under(path, WORKSPACE):
        if in_place():
            protected = in_place_protected(path)
            if protected:
                return (f"Writing {path} is not allowed: {protected} is Git's data, agentrun's own file or the "
                        "settings or instructions of an agent CLI, which an in_place delegate leaves as they are. "
                        "Change the project's other files only.")
            return None
        return (f"Writing {path} is not allowed: /workspace is the original repository. Work only in the "
                "current directory (your private copy); the requesting agent reviews and applies your changes.")
    if under(path, RUNS):
        if any(under(path, own) for own in own_folders()):
            return None
        return f"Writing {path} is not allowed: /runs belongs to agentrun and the requesting agent."
    if under(path, SERVICE):
        return f"Writing {path} is not allowed: {SERVICE} belongs to the delegation service."
    if under(path, STORE):
        own = store_tool_folder()
        if own and under(path, own) and "/.system_generated" not in path[len(STORE):]:
            return None
        return (f"Writing {path} is not allowed: {STORE} holds agentrun's records of delegations and the agent CLIs' "
                "conversations, which only agentrun and the CLIs themselves write.")
    if under(path, CONTAINER_HOME):
        mine = home()
        if mine and mine != CONTAINER_HOME and under(mine, CONTAINER_HOME) and under(path, mine):
            owned = next((f"{mine}/{item}" for item in HOME_OWNED if under(path, f"{mine}/{item}")), None)
            if owned:
                return (f"Writing {path} is not allowed: agentrun writes {owned}, the instructions and settings "
                        "every later delegation of this agent reads. Leave it as it is.")
            return None
        return f"Writing {path} is not allowed: only your own HOME ({mine or 'unknown'}) may be written."
    return None


def protected_roots() -> tuple[str, ...]:
    """The folders and files a write may not reach, also through a glob or by removing what holds them."""
    mine = home()
    owned = tuple(f"{mine}/{item}" for item in HOME_OWNED) if mine and under(mine, CONTAINER_HOME) else ()
    if in_place():  # those at the top of /workspace; deeper ones are seen only when a path names them
        owned += tuple(f"{WORKSPACE}/{item}" for item in sorted(IN_PLACE_PROTECTED))
    return (WORKSPACE, RUNS, CONTAINER_HOME, SERVICE, STORE) + owned


def check_write(word: str, cwd: str, removes: bool = False) -> None:
    """Refuse a write to the path a word names. A word the shell expands (`/tmp/*`) is refused when it
    may name a protected folder or one that holds it; with removes (rm), so is such a folder itself."""
    path = absolute(word, cwd)
    for candidate in {path, posixpath.normpath(os.path.realpath(path))}:  # a link in the copy may lead out
        reason = forbidden_write(candidate)
        if reason:
            raise Denied(reason)
        expands = getattr(word, "expands", False)
        # A removal in the store's writable folder may take only what is below one of its folders (agy's
        # brain/<id>/), named literally: brain and brain/<id> also hold the CLI's own records (.system_generated).
        depth = (store_tool_folder() or STORE).count("/") + 2
        if removes and under(candidate, STORE) and (expands or candidate.count("/") < depth):
            raise Denied(f"Removing {word} is not allowed: in {STORE} only a file your tools wrote may be removed, by "
                         "its own name, not a folder that also holds the CLI's own records.")
        for root in protected_roots():
            if under(root, WORKSPACE) and root != WORKSPACE and not os.path.lexists(root):
                continue  # an in_place name that is not there: no glob can expand to it
            parts = root.split("/")
            for folder in ("/".join(parts[:n]) for n in range(2, len(parts) + 1)):  # /tmp, /tmp/agentrun-delegate
                if (expands and fnmatch.fnmatchcase(folder, candidate)) or (removes and under(folder, candidate)):
                    raise Denied(f"Writing {word} is not allowed: it may reach {root}.")


def reaches_protected(path: str) -> bool:
    """The absolute path is in a folder the delegate may not write, or holds one (/, /tmp, its HOME); anywhere in
    the session store (its writable folders hold the CLI's own records too)."""
    return bool(forbidden_write(path)) or under(path, STORE) or any(under(root, path) for root in protected_roots())


def check_read(word: str, cwd: str) -> None:
    if ENVIRON.match(absolute(word, cwd)):
        raise Denied("Reading another process's environment (/proc/<pid>/environ) is not allowed.")


# ---------------------------------------------------------------------------
# shell commands
# ---------------------------------------------------------------------------

def background_ampersand(text: str, *, arithmetic_commands: bool = False) -> bool:
    """A `&` that sends a command to the background, outside quotes, comments and here-documents.
    `&&`, `|&`, `>&`, `<&`, `&>` and `;&` are not. With arithmetic_commands (bash or zsh runs the text), neither is
    one in an arithmetic command `(( ))` at the start of a command; elsewhere (sh, dash) `((x & y))` is two
    subshells, the inner one sending x to the background."""
    i, n = 0, len(text)
    pending: list[tuple[str, bool]] = []
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
        elif c == "'":
            end = text.find("'", i + 1)
            i = n if end < 0 else end + 1
        elif c == "$" and text.startswith("$'", i):
            i += 2
            while i < n and text[i] != "'":
                i += 2 if text[i] == "\\" else 1
            i += 1
        elif c == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            i += 1
        elif c == "$" and text.startswith("$((", i):  # arithmetic: `&` is a bitwise and there
            i = _closing(text, i + 2) + 1
        elif (arithmetic_commands and c == "(" and text.startswith("((", i)
              and re.search(r"(?:^|[;&|(\n]|(?:^|[\s;&|(])(?:for|if|elif|while|until|then|do|else|!|\{))\s*$",
                            text[:i])
              and _closing(text, i + 2) + 1 == _closing(text, i + 1)):  # bash: `((` whose `))` closes as one pair
            i = _closing(text, i + 1) + 1
        elif c == "$" and text.startswith("${", i):
            i = _closing(text, i + 2, "{", "}") + 1
        elif c == "#" and (i == 0 or text[i - 1] in " \t\n;&|("):
            end = text.find("\n", i)
            i = n if end < 0 else end
        elif c == "\n":
            i = _skip_here_bodies(text, i + 1, pending) if pending else i + 1
            pending = []
        elif c == "<" and text.startswith("<<", i) and not text.startswith("<<<", i):
            strip = text.startswith("<<-", i)
            delimiter, i = _heredoc_delimiter(text, i + (3 if strip else 2))
            pending.append((delimiter, strip))
        elif c == "&":
            following = text[i + 1] if i + 1 < n else ""
            before = text[i - 1] if i else ""
            if following == "&":
                i += 2
                continue
            if (before and before in "<>|;") or following == ">":
                i += 1
                continue
            return True
        else:
            i += 1
    return False


def git_subcommand(argv: list[str]) -> tuple[str, list[str], list[str]]:
    """(subcommand, its arguments, the paths given to -C / --git-dir / --work-tree)."""
    i, targets = 1, []
    while i < len(argv):
        arg = argv[i]
        option = arg.split("=", 1)[0]
        if arg in GIT_VALUE_OPTIONS:
            if arg in GIT_TARGET_OPTIONS and i + 1 < len(argv):
                targets.append(argv[i + 1])
            i += 2
        elif arg.startswith("-"):
            if option in GIT_TARGET_OPTIONS and "=" in arg:
                targets.append(arg.split("=", 1)[1])
            i += 1
        else:
            return arg, argv[i + 1:], targets
    return "", [], targets


def git_output_files(argv: list[str]) -> list[str]:
    """The files git writes through --output (diff, log, show, stash list/show and the like)."""
    _subcommand, args, _targets = git_subcommand(argv)
    files, i = [], 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            break
        if arg == "--output":
            files.append(args[i + 1] if i + 1 < len(args) else "")
            i += 1
        elif arg.startswith("--output="):
            files.append(arg.split("=", 1)[1])
        i += 1
    return files


def check_git_location(shown: str, word: str, cwd: str) -> None:
    """Refuse pointing git (-C, --git-dir, GIT_DIR=, ...) under /workspace, or under /runs outside the
    delegate's own folders."""
    path = absolute(word, cwd)
    for candidate in {path, posixpath.normpath(os.path.realpath(path))}:
        if under(candidate, WORKSPACE) and in_place() and forbidden_write(candidate):
            raise Denied(f"git on {candidate} is not allowed ({shown}): run git in /workspace itself.")
        if under(candidate, WORKSPACE) and not in_place():
            raise Denied(f"git on the original repository (/workspace) is not allowed ({shown}): use the "
                         "current directory, your private copy.")
        if under(candidate, RUNS) and forbidden_write(candidate):
            raise Denied(f"git on {candidate} is not allowed ({shown}): /runs belongs to agentrun and the "
                         "requesting agent. Use the current directory, your private copy.")


def git_commands() -> set[str]:
    """git's own commands and the git-* programs on PATH (git --list-cmds), once per process. Aliases (from -c,
    --config-env, GIT_CONFIG_* or any config file) are not among them."""
    global GIT_COMMANDS
    if GIT_COMMANDS is None:
        listed = subprocess.run(["git", "--list-cmds=main,others"], capture_output=True, text=True, check=True)
        GIT_COMMANDS = set(listed.stdout.split())
    return GIT_COMMANDS


def in_place_git_writes(subcommand: str, args: list[str]) -> bool:
    """A git command that writes /workspace/.git beyond IN_PLACE_GIT_DENIED: a branch that is not only listed, a
    reflog that is not only shown, and a checkout with a tree-ish before `--` (it writes the index as well)."""
    if subcommand == "branch":
        return any(a not in BRANCH_LIST_OPTIONS and not a.startswith(BRANCH_LIST_PREFIXES)
                   and not re.fullmatch(r"-[arvli]+", a) for a in args)
    if subcommand == "reflog":
        return args[:1] not in REFLOG_READ and not args[0].startswith("-")
    if subcommand == "checkout" and "--" in args:
        return any(not a.startswith("-") for a in args[:args.index("--")])
    return False


def git_option_given(args: list[str], longs: tuple[str, ...], shorts: str, value_shorts: str) -> bool:
    """Whether args give one of the long options (or a prefix of one, as git's parse-options accepts) or one of
    the short flags, alone or in a cluster (a short option in value_shorts takes the rest of the word)."""
    for a in args:
        if a == "--":
            break
        if a.startswith("--"):
            option = a[2:].split("=", 1)[0]
            if option and any(full.startswith(option) for full in longs):
                return True
        elif a.startswith("-") and len(a) > 1:
            for c in a[1:]:
                if c in shorts:
                    return True
                if c in value_shorts:
                    break
    return False


def in_place_restored(subcommand: str, args: list[str], cwd: str) -> None:
    """In place: refuse a `git restore` / `git checkout -- PATH` that rewrites a protected name (CLAUDE.md,
    .claude/settings.json, ...) or a folder that holds one at the top of /workspace (`.`). A checkout here has
    `--` and no tree-ish (check_git refused the others)."""
    dash = args.index("--") if "--" in args else len(args)
    paths = list(args[dash + 1:])
    if subcommand == "restore":
        skip = False
        for a in args[:dash]:
            if skip:
                skip = False
            elif a in ("-s", "--source"):
                skip = True
            elif a.startswith("--pathspec-from-file"):
                raise Denied("`git restore --pathspec-from-file` is not allowed in an in_place delegation: name the "
                             "files to restore.")
            elif not a.startswith("-"):
                paths.append(a)
    for path in paths:
        if path.startswith(":") or any(c in path for c in "*?["):
            raise Denied(f"`git {subcommand} {path}` is not allowed in an in_place delegation: name the files to "
                         "restore literally, without a pathspec glob or magic.")
        check_write(path, cwd, removes=True)  # a protected name, and `.` or a folder holding one at the top


def check_git(argv: list[str], cwd: str) -> None:
    subcommand, args, targets = git_subcommand(argv)
    if subcommand and subcommand not in git_commands():
        raise Denied(f"`git {subcommand}` is not a git command: git aliases are not allowed for delegated work, "
                     "since they hide which command runs. Write the git command itself.")
    for target in targets:
        check_git_location(f"git -C / --git-dir / --work-tree {target}", target, cwd)
    if subcommand in GIT_DENIED and not (subcommand == "stash" and args[:1] in (["list"], ["show"])):
        raise Denied(f"`git {subcommand}` is not allowed for delegated work: leave commits, branches, "
                     "remotes and settings to the requesting agent. Just change the files.")
    # A checkout restores files only with a path after `--`: git switches, creates or detaches a branch with none.
    if subcommand == "checkout" and ("--" not in args or args[-1] == "--"):
        raise Denied("`git checkout <branch>` is not allowed for delegated work. To restore files use "
                     "`git checkout -- PATH` or `git restore PATH`.")
    staging = (subcommand == "apply" and git_option_given(args, ("index", "cached", "3way", "intent-to-add"), "3N",
                                                          "pC")) or (
        subcommand == "restore" and git_option_given(args, ("staged",), "S", "s"))
    if in_place() and (subcommand in IN_PLACE_GIT_DENIED or staging or in_place_git_writes(subcommand, args)):
        raise Denied(f"`git {subcommand}` is not allowed in an in_place delegation: /workspace/.git belongs to the "
                     "requesting agent, so do not stage, fetch, move branches or otherwise change it. Change the files "
                     "only (plain rm and mv instead of git rm and git mv; `git checkout -- PATH` or `git restore PATH` "
                     "to restore a file; `git branch` and `git reflog` only to list).")
    if in_place() and subcommand in ("restore", "checkout"):
        in_place_restored(subcommand, args, cwd)


def sed_in_place(argv: list[str]) -> bool:
    return any(a == "--in-place" or a.startswith("--in-place=") or (a.startswith("-") and not a.startswith("--")
                                                                    and "i" in a) for a in argv[1:])


def sed_files(argv: list[str]) -> list[str]:
    """The files sed works on: its operands, less the first (the script) when no -e / -f gives it."""
    operands, scripted, i = [], False, 1
    while i < len(argv):
        arg = argv[i]
        i += 1
        if arg == "--":
            operands += argv[i:]
            break
        if arg.startswith("--"):
            option = arg.split("=", 1)[0]
            scripted = scripted or option in ("--expression", "--file")
            if option in ("--expression", "--file", "--line-length") and "=" not in arg:
                i += 1
        elif arg.startswith("-") and arg != "-":
            for position, letter in enumerate(arg[1:], 2):
                if letter == "i":
                    break  # -i[SUFFIX]: the rest of the word is the suffix
                if letter in SED_VALUE_OPTIONS:
                    scripted = scripted or letter in SED_SCRIPT_OPTIONS
                    i += position == len(arg)  # the value is the next word unless it follows the letter
                    break
        else:
            operands.append(arg)
    return operands if scripted else operands[1:]


def target_directories(argv: list[str], short: str, long: str | None) -> list[str]:
    """The values of the option that names the folder a command writes into: `-t DIR`, `-tDIR`,
    `-rt DIR`, `--target-directory DIR`, `--target-directory=DIR` (likewise -C, --directory and -d)."""
    found, i = [], 1
    while i < len(argv):
        arg = argv[i]
        i += 1
        if arg == "--":
            break
        if long and arg == long:
            found += argv[i:i + 1]
            i += 1
        elif long and arg.startswith(long + "="):
            found.append(arg[len(long) + 1:])
        elif arg.startswith("-") and not arg.startswith("--") and short[1] in arg[1:]:
            value = arg[arg.index(short[1], 1) + 1:]
            if value:
                found.append(value)
            else:
                found += argv[i:i + 1]
                i += 1
    return found


def patch_files(argv: list[str]) -> tuple[str | None, list[str], list[str]]:
    """(the folder patch works in (-d), the paths it writes, those it reads). It writes the values of -o,
    -r and -B and the file it patches (its first operand); it reads -i and its second operand."""
    directory, written, read, operands, i = None, [], [], [], 1
    while i < len(argv):
        arg = argv[i]
        i += 1
        letter, value = None, ""
        if arg == "--":
            operands += argv[i:]
            break
        if arg.startswith("--"):
            option, equals, value = arg.partition("=")
            letter = PATCH_LONG_VALUES.get(option)
            if letter is not None and not equals:
                value = argv[i] if i < len(argv) else ""
                i += 1
        elif arg.startswith("-") and arg != "-":
            for position, short in enumerate(arg[1:], 2):
                if short in PATCH_SHORT_VALUES:
                    letter, value = short, arg[position:]
                    if not value:
                        value = argv[i] if i < len(argv) else ""
                        i += 1
                    break
        else:
            operands.append(arg)
        if letter == "d":
            directory = value
        elif letter in ("o", "r", "B") and value not in ("", "-"):
            written.append(value)
        elif letter == "i":
            read.append(value)
    return directory, written + operands[:1], read + operands[1:2]


def command_options(argv: list[str], value_shorts: str, value_longs: tuple[str, ...],
                    permute: bool = True) -> tuple[list[tuple[str, str | None]], list[str]]:
    """(each option as (`-x` or `--name`, its value or None), the operands) of a command read as getopt_long does:
    a short option in value_shorts takes the rest of its word or the next word, a long option `=VALUE` or, when it
    is one of value_longs or a prefix of one, the next word. Options may follow operands unless not permute (then
    they end at the first operand); `--` ends them."""
    options: list[tuple[str, str | None]] = []
    operands, i = [], 1
    while i < len(argv):
        arg = argv[i]
        i += 1
        if arg == "--":
            operands += argv[i:]
            break
        if arg.startswith("--"):
            option, equals, _value = arg.partition("=")
            if equals:
                options.append((option, _slice(arg, len(option) + 1)))
            elif any(full.startswith(option) for full in value_longs):
                options.append((option, argv[i] if i < len(argv) else ""))
                i += 1
            else:
                options.append((option, None))
        elif arg.startswith("-") and arg != "-":
            for position, letter in enumerate(arg[1:], 2):
                if letter in value_shorts:
                    if position < len(arg):
                        options.append((f"-{letter}", _slice(arg, position)))
                    else:
                        options.append((f"-{letter}", argv[i] if i < len(argv) else ""))
                        i += 1
                    break
                options.append((f"-{letter}", None))
        else:
            operands.append(arg)
            if not permute:
                operands += argv[i:]
                break
    return options, operands


def given(options: list[tuple[str, str | None]], shorts: str, longs: tuple[str, ...]) -> list[tuple[str, str | None]]:
    """The options that are one of the short letters or one of the long options (or a prefix of one)."""
    return [(option, value) for option, value in options
            if (not option.startswith("--") and option[1:] in shorts)
            or (option.startswith("--") and any(full.startswith(option) for full in longs))]


def perl_in_place_files(argv: list[str]) -> list[str]:
    """The files `perl -i` (also -pi, -i.bak, -pie) rewrites: its operands after the script (an -e / -E value,
    else the first operand). Options end at the first operand or `--`."""
    in_place, scripted, i = False, False, 1
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            i += 1
            break
        if not arg.startswith("-") or arg == "-":
            break
        i += 1
        j = 1
        while j < len(arg):
            letter = arg[j]
            j += 1
            if letter == "i":
                in_place = True
                break  # the rest of the word is the backup extension
            if letter in "eEI":
                scripted = scripted or letter != "I"
                i += j == len(arg)  # the value is the next word unless it follows the letter
                break
            if letter in "l0C":  # digits follow (-l0, -0777, -0x1F, -C7)
                j += re.match(r"x[0-9a-fA-F]*|[0-9]*" if letter == "0" else r"[0-9]*", arg[j:]).end()
            elif letter in "MmxdDFV":
                break  # the rest of the word is its value
    if not in_place:
        return []
    return argv[i:] if scripted else argv[i + 1:]


def output_files(argv: list[str]) -> list[str]:
    """The files (or folders) a command of OUTPUT_PROGRAMS (or perl -i) writes as named on its command line: sort
    -o, curl -o, wget -O / -P, tar -f when it creates or changes the archive, zip's archive and -O, the files of
    `awk -i inplace`, uniq's OUTPUT and split's PREFIX."""
    program = name(argv[0])
    if program == "perl":
        return perl_in_place_files(argv)
    if program not in OUTPUT_PROGRAMS:
        return []
    value_shorts, value_longs = OUTPUT_PROGRAMS[program]
    options, operands = command_options(argv, value_shorts, value_longs, permute=program not in ("awk", "gawk"))
    if program in ("sort", "curl"):
        return [value for _, value in given(options, "o", ("--output",))]
    if program == "wget":
        return [value for _, value in given(options, "OP", ("--output-document", "--directory-prefix"))]
    if program == "zip":
        return operands[:1] + [value for _, value in given(options, "O", ("--output-file",))]
    if program == "tar":
        old = len(argv) > 1 and not argv[1].startswith("-")  # `tar cf ARCHIVE ...`: each value letter takes a word
        letters = argv[1] if old else ""
        values = [letter for letter in letters if letter in value_shorts]
        if old:
            options += [(f"-{letter}", None) for letter in letters if letter not in value_shorts]
            options += [(f"-{letter}", argv[2 + k] if 2 + k < len(argv) else "") for k, letter in enumerate(values)]
        changes = given(options, "cruA", ("--create", "--append", "--update", "--catenate", "--concatenate",
                                          "--delete"))
        return [value for _, value in given(options, "f", ("--file",))] if changes else []
    if program in ("awk", "gawk"):
        includes = [value for _, value in given(options, "i", ("--include",))]
        if not any(value in ("inplace", "inplace.awk") for value in includes):
            return []
        scripted = given(options, "efE", ("--source", "--file", "--exec"))
        return [word for word in (operands if scripted else operands[1:]) if not ASSIGNMENT.match(word)]
    return operands[1:2]  # uniq INPUT OUTPUT, split INPUT PREFIX


def _slice(word: str, start: int) -> str:
    """word[start:], keeping what the splitter noted about the word (computed, where; expands)."""
    part = shell_words.Word(word[start:])
    part.expands = getattr(word, "expands", False)
    if getattr(word, "computed", False):
        part.computed = True
        part.computed_at = max(0, getattr(word, "computed_at", 0) - start)
    return part


def option_values(argv: list[str], with_value: str) -> tuple[list[tuple[str, str | None]], list[str]]:
    """(each short option letter with its value or None, the operands) of a builtin; options end at `--` or at
    the first operand. with_value: the letters that take a value (`-vNAME` or `-v NAME`)."""
    options, i = [], 1
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            return options, argv[i + 1:]
        if not arg.startswith("-") or arg == "-":
            break
        i += 1
        for position, letter in enumerate(arg[1:], 2):
            if letter in with_value:
                if position < len(arg):
                    options.append((letter, _slice(arg, position)))
                else:
                    options.append((letter, argv[i] if i < len(argv) else ""))
                    i += 1
                break
            options.append((letter, None))
    return options, argv[i:]


def variable_name(word: str) -> str | None:
    """The variable a word sets or names (`NAME`, `NAME=v`, `NAME[i]=v`, `NAME+=v`); None when the name is
    not written literally (a variable, or $( ) / `...` / $'...' in it)."""
    head = re.match(r"[^=\[]*", word).group(0)
    if head.endswith("+") and word[len(head):].startswith("="):
        head = head[:-1]
    if getattr(word, "computed", False) and getattr(word, "computed_at", 0) <= len(head):
        return None
    return head if IDENTIFIER.fullmatch(head) else None


def env_options(extra: list[str]) -> list[tuple[str, str | None]]:
    """The options of each `env` among the words dropped before the program, as (letter, value): C (-C,
    --chdir), u (-u, --unset), i (-i, --ignore-environment, a lone `-`), S (--split-string) and the rest."""
    found: list[tuple[str, str | None]] = []
    longs = {"--chdir": "C", "--unset": "u", "--ignore-environment": "i", "--split-string": "S"}
    for index, word in enumerate(extra):
        if name(word) != "env":
            continue
        i = index + 1
        while i < len(extra):
            arg = extra[i]
            i += 1
            if arg == "-":
                found.append(("i", None))
            elif arg == "--" or not (arg.startswith("-") or ASSIGNMENT.match(arg)):
                break
            elif arg.startswith("--"):
                option, equals, value = arg.partition("=")
                letter = longs.get(option, option)
                if letter in ("C", "u", "S"):
                    if equals:
                        value = _slice(arg, len(option) + 1)
                    else:
                        value, i = (extra[i] if i < len(extra) else ""), i + 1
                found.append((letter, value if letter in ("C", "u", "S") else None))
            elif arg.startswith("-"):
                for position, letter in enumerate(arg[1:], 2):
                    if letter in "CuS":
                        if position < len(arg):
                            found.append((letter, _slice(arg, position)))
                        else:
                            found.append((letter, extra[i] if i < len(extra) else ""))
                            i += 1
                        break
                    found.append((letter, None))
    return found


def uv_directories(extra: list[str]) -> list[tuple[str, str]]:
    """The folders each uv / uvx among the words dropped before the program names with --directory (where uv runs
    the command) or --project (whose environment it makes or syncs), as (option, folder)."""
    found: list[tuple[str, str]] = []
    for index, word in enumerate(extra):
        if name(word) not in ("uv", "uvx"):
            continue
        i = index + 1
        while i < len(extra):
            arg = extra[i]
            option, equals, _value = arg.partition("=")
            if option in ("--directory", "--project"):
                if equals:
                    found.append((option, _slice(arg, len(option) + 1)))
                elif i + 1 < len(extra):
                    found.append((option, extra[i + 1]))
            if arg in UV_VALUE_OPTIONS:
                i += 2
            elif arg.startswith("-") or arg in ("run", "tool"):
                i += 1
            else:
                break
    return found


def input_values(extra: list[str]) -> set[int]:
    """The indexes in extra (the words dropped before the program) of option values that only name what a wrapper
    reads: those of uv's UV_INPUT_OPTIONS (`uv run --with-requirements FILE`, ...) and of xargs -a / --arg-file."""
    found: set[int] = set()
    for index, word in enumerate(extra):
        if name(word) in ("uv", "uvx"):
            i = index + 1
            while i < len(extra) and (extra[i].startswith("-") or extra[i] in ("run", "tool")):
                if extra[i] in UV_INPUT_OPTIONS:
                    found.add(i + 1)
                i += 2 if extra[i] in UV_VALUE_OPTIONS else 1
        elif name(word) == "xargs":
            i = index + 1
            while i < len(extra) and extra[i].startswith("-") and extra[i] != "--":
                if extra[i] in ("-a", "--arg-file"):
                    found.add(i + 1)
                i += 2 if extra[i] in XARGS_VALUE_OPTIONS else 1
    return found


def env_long_option(option: str) -> str:
    """The GNU env long option `--NAME` (or a prefix of it) stands for, as getopt_long reads it."""
    word = option[2:]
    if word in ENV_LONG_OPTIONS:
        return word
    matches = [full for full in ENV_LONG_OPTIONS if word and full.startswith(word)]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise Denied(f"`env {option}` is ambiguous ({', '.join('--' + full for full in matches)}): env would fail. "
                     "Write the option in full.")
    raise Denied(f"`env {option}` is an unknown env option: env would fail. Write the option in full.")


def env_arguments(words: list[str]) -> tuple[list[str], int]:
    """The options of an env (the words after it) rewritten in the forms shell_words reads: `-C DIR` and
    `-u NAME` as two words, `--argv0=NAME`, a flag as `-i`, `-v`, `-0` or its full long name; and how many
    words they took. Read as getopt_long does: an unambiguous prefix of a long option stands for it, a short
    option that takes a value takes the rest of its word or the next word (`-vC DIR`), and options end at `--`,
    `-` or the first other word. An unknown or ambiguous option is refused (env would fail). The string of
    `-S STRING` is split into the words env reads in its place (`env -S'-i make' x` is `env -i make x`), so its
    options and its command are read as any other."""
    out: list[str] = []
    i = 0
    while i < len(words):
        arg = words[i]
        if arg == "--":
            return [*out, arg], i + 1
        if arg == "-" or not arg.startswith("-"):
            return out, i
        i += 1
        pairs: list[tuple[str, str | None]] = []  # (option letter or long name, value)
        if arg.startswith("--"):
            option, equals, value = arg.partition("=")
            full = env_long_option(option)
            letter, takes = ENV_LONG_OPTIONS[full]
            if takes == "required" and not equals:
                if i >= len(words):
                    raise Denied(f"`env {option}` needs a value: env would fail.")
                pairs.append((letter, words[i]))
                i += 1
            elif takes == "required":
                pairs.append((letter, _slice(arg, len(option) + 1)))
            elif equals and not takes:
                raise Denied(f"`env {option}` takes no value: env would fail.")
            else:
                pairs.append((letter or f"--{full}{equals}{value}", None))
        else:
            for position, letter in enumerate(arg[1:], 2):
                if letter in ENV_SHORT_VALUES:
                    if position < len(arg):
                        pairs.append((letter, _slice(arg, position)))
                    elif i < len(words):
                        pairs.append((letter, words[i]))
                        i += 1
                    else:
                        raise Denied(f"`env -{letter}` needs a value: env would fail.")
                    break
                if letter not in ENV_SHORT_FLAGS:
                    raise Denied(f"`env -{letter}` is an unknown env option: env would fail.")
                pairs.append((letter, None))
        for letter, value in pairs:
            if letter == "S":
                if getattr(value, "computed", False):
                    raise Denied(COMPUTED_SCRIPT)
                # env reads `\_` as a word separator and `\c`, `\t`, ... as its own escapes; shlex does not.
                if re.search(r"\\[^\\\"'$#]", value):
                    raise Denied(f"`env -S {value}` uses a backslash escape (`\\_` and the like) the guard does not "
                                 "split as env does: write the words with spaces.")
                try:
                    split = [shell_words.Word(word) for word in shlex.split(value)]
                except ValueError as error:
                    raise Denied(f"`env -S {value}` cannot be split ({error}): env would fail.") from None
                rest, used = env_arguments(split + words[i:])
                if used >= len(split):
                    return out + rest, i + used - len(split)
                return out + rest + split[used:], i  # the command starts in the string
            if letter == "a":
                out.append(shell_words.Word(f"--argv0={value}"))
            elif value is not None:
                out += [shell_words.Word(f"-{letter}"), value]
            else:
                out.append(shell_words.Word(letter if letter.startswith("--") else f"-{letter}"))
    return out, i


def runs_as_program(words: list[str], index: int) -> bool:
    """words[index] is the program _unwrap would find after the wrappers before it (`nice env ...`), not a
    value of their options (`xargs -I env ...`) or an argument. Nothing is split: the depth is the limit."""
    probe = shell_words.Word("agentrun-guard-probe")
    return any(command and command[0] is probe
               for command, _ in _unwrap([*words[:index], probe], MAX_DEPTH, _State()))


def env_words(words: list[str]) -> list[str]:
    """words with the options of each env that runs as a wrapper rewritten by env_arguments, so that _unwrap
    (which knows only -C, -u, -S and their full long names) finds the program env really runs."""
    out, index = list(words), 0
    while index < len(out):
        if name(out[index]) == "env" and runs_as_program(out, index):
            options, used = env_arguments(out[index + 1:])
            out[index + 1:index + 1 + used] = options
            index += len(options)
        index += 1
    return out


def check_variable(word: str) -> None:
    """Refuse setting (or naming as a target) one of VARIABLES, or a variable whose name is not literal."""
    variable = variable_name(word)
    if variable is None:
        raise Denied(f"A variable name built at run time (`{word}`) is not allowed for delegated work: the guard "
                     "cannot tell which variable it sets. Write the name literally.")
    if variable in VARIABLES:
        raise Denied(VARIABLES[variable])


def check_assignments(argv: list[str], extra: list[str], cwd: str) -> None:
    """The variables a command sets: VAR=value words (before the program, env's, export's), and the targets of
    printf -v, read, mapfile, for, unset, getopts, a nameref and ${VAR:=...}. None of VARIABLES may be set, a
    variable's name must be literal, and the git location variables may not point at the original repository
    or /runs."""
    program = name(argv[0]) if argv else ""
    targets: list[str] = []
    for word in extra:
        if ASSIGNMENT.match(word):
            targets.append(word)
    for letter, value in env_options(extra):
        if letter == "u":
            targets.append(value or "")
        elif letter == "i":
            raise Denied(EMPTY_ENVIRONMENT)
    for index, word in enumerate(extra):
        if name(word) == "exec":  # exec -c runs the command with an empty environment
            options, _ = option_values(extra[index:], "a")
            if ("c", None) in options:
                raise Denied(EMPTY_ENVIRONMENT)
    if program in DECLARE:
        options, operands = option_values(argv, "")
        targets += operands
        if program != "export" and ("n", None) in options:  # declare -n REF=NAME: setting REF sets NAME
            targets += [_slice(word, word.index("=") + 1) for word in operands if "=" in word]
    elif program == "let":
        targets += [word for word in argv[1:] if ASSIGNMENT.match(word)]
    elif program == "printf":
        options, _ = option_values(argv, "v")
        targets += [value for letter, value in options if letter == "v"]
    elif program in NAME_SETTERS:
        options, operands = option_values(argv, NAME_SETTERS[program])
        if program == "getopts":
            operands = operands[1:2]
        targets += operands + [value for letter, value in options if letter == "a" and program == "read"]
    elif program in ("for", "select") and len(argv) > 1:
        targets.append(argv[1])
    for word in targets:
        check_variable(word)
    for word in argv + extra:
        found = DEFAULT_ASSIGNMENT.search(word)
        if found:
            raise Denied(VARIABLES[found.group(1)])
    for word in extra + (argv[1:] if program in DECLARE else []):
        if not ASSIGNMENT.match(word):
            continue
        variable, value = word.split("=", 1)
        variable = variable.rstrip("+")
        if variable in GIT_LOCATIONS:
            check_git_location(word, value, cwd)


def without(paths: list[str], removed: list[str]) -> list[str]:
    """paths less one occurrence of each of removed (the value of -t among the operands)."""
    rest = list(paths)
    for word in removed:
        if word in rest:
            rest.remove(word)
    return rest


def check_links(argv: list[str], cwd: str, paths: list[str], directories: list[str]) -> None:
    """ln, cp -s / -l: refuse a link to a place in or above a protected folder. Made earlier in the same line,
    the link does not exist yet when the guard resolves the later paths, so its target is checked instead. A
    symbolic link's relative target is resolved from the folder the link is in, a hard link's from cwd."""
    program = name(argv[0])
    shorts = "".join(a[1:] for a in argv[1:] if a.startswith("-") and not a.startswith("--"))
    longs = {a for a in argv[1:] if a.startswith("--")}
    if program == "ln":
        symbolic = "s" in shorts or "--symbolic" in longs
    elif "s" in shorts or "--symbolic-link" in longs:
        symbolic = True
    elif "l" in shorts or "--link" in longs:
        symbolic = False
    else:
        return  # cp copies
    if directories:
        sources, places = without(paths, directories), [absolute(d, cwd) for d in directories]
    elif len(paths) >= 2:
        last = absolute(paths[-1], cwd)
        sources, places = paths[:-1], [posixpath.dirname(last), last]  # a link LAST, or one in the folder LAST
    else:
        sources, places = paths, [cwd]
    for source in sources:
        if not literal(source):
            raise Denied(f"`{program}` to `{source or '$(...)'}` is not allowed for delegated work: the guard follows a "
                         "link only to a path written literally (no variable other than $HOME, $( ), `...`, "
                         "$'...' or glob). Write the path as it is.")
        if symbolic and not source.startswith(PATH_STARTS):
            candidates = [absolute(source, place) for place in places]
        else:
            candidates = [absolute(source, cwd)]
        for candidate in dict.fromkeys(candidates + [posixpath.normpath(os.path.realpath(c)) for c in candidates]):
            if reaches_protected(candidate):
                raise Denied(f"Linking to {candidate} is not allowed for delegated work: later commands would reach "
                             "/workspace, /runs, another HOME, the delegation service or the settings agentrun "
                             "writes through the link. Copy what you need into your private copy instead.")


def check_find(argv: list[str], cwd: str) -> None:
    """find: a starting point in or above a protected folder may not be given an action that runs a command or
    removes (-exec, -execdir, -ok, -okdir, -delete); the commands of -exec & co. are checked as commands run
    there; -fprint & co. write their file."""
    i = 1
    while i < len(argv) and (argv[i] in ("-H", "-L", "-P") or argv[i].startswith("-O") or argv[i] == "-D"):
        i += 2 if argv[i] == "-D" else 1
    if i < len(argv) and argv[i] == "--":  # find -P -- START ...: the options end there
        i += 1
    starts = []
    while i < len(argv) and not argv[i].startswith("-") and argv[i] not in ("(", "!", ","):
        starts.append(argv[i])
        i += 1
    expression = argv[i:]
    folders = [absolute(start, cwd) for start in starts or ["."]]
    if any(word in FIND_ACTIONS for word in expression):
        for start in starts:
            if not literal(start):
                raise Denied(f"`find {start or '$(...)'} ... -exec/-execdir/-ok/-okdir/-delete` is not allowed for "
                             "delegated work: the guard follows such a find only from a starting point written "
                             "literally (no variable other than $HOME, $( ), `...`, $'...' or glob).")
        for folder in folders:
            for candidate in dict.fromkeys((folder, posixpath.normpath(os.path.realpath(folder)))):
                if reaches_protected(candidate):
                    if in_place() and candidate == WORKSPACE:
                        raise Denied(f"`find {candidate} ... -exec/-execdir/-ok/-okdir/-delete` is not allowed in an "
                                     "in_place delegation: from there it can reach /workspace/.git and the files of "
                                     "agentrun and the agent CLIs, which the guard cannot tell apart in a find "
                                     "expression. Start the find from a subfolder (`find src ...`), or list the files "
                                     "with -print and name them in the next command.")
                    raise Denied(f"`find {candidate} ... -exec/-execdir/-ok/-okdir/-delete` is not allowed for delegated "
                                 f"work: {candidate} is in or holds a folder you may not change (/workspace, /runs, "
                                 "another HOME, the delegation service). Run such a find in your private copy, or "
                                 "list the files with -print and name them in the next command.")
    j = 0
    while j < len(expression):
        word = expression[j]
        j += 1
        if word in FIND_WRITES and j < len(expression):
            check_write(expression[j], cwd)
        elif word in FIND_COMMANDS:
            end = j
            while end < len(expression) and expression[end] not in (";", "+"):
                end += 1
            command = expression[j:end]
            j = end + 1
            if any(getattr(w, "computed", False) for w in command):
                raise Denied(COMPUTED_SCRIPT)
            for folder in (folders if word in ("-execdir", "-okdir") else [cwd]):
                check_shell(shell_text(command), folder)


def procwatch_dir() -> str:
    """The procwatch records folder of this delegation ($AGENTRUN_DIR/processes as the service sets it); "" when
    the delegation is unknown."""
    ident = os.environ.get("AGENTRUN_DELEGATION_ID", "")
    return f"{RUNS}/delegations/{ident}/runtime/processes" if DELEGATION_ID.fullmatch(ident) else ""


def shell_text(words: list[str]) -> str:
    """words written back as one shell line that splits into the same words: each quoted, except the glob
    characters of a word the shell expands (`expands`), so that it is still checked as one that may expand."""
    parts = []
    for word in words:
        if getattr(word, "expands", False):
            parts.append("".join(piece if GLOB_CHARACTERS.fullmatch(piece) else shlex.quote(piece)
                                 for piece in GLOB_CHARACTERS.split(word) if piece))
        else:
            parts.append(shlex.quote(word))
    return " ".join(parts)


def check_procwatch(argv: list[str], cwd: str) -> None:
    """procwatch only with this delegation's own records folder (the service sets PROCWATCH_DIR to it when the
    session has the procwatch extension), only PROCWATCH_ACTIONS and PROCWATCH_OPTIONS written in full, `--log`
    checked as a write, and the command after `--` (procwatch runs it in the same directory) checked as a line of
    its own."""
    if os.environ.get("AGENTRUN_ORCHESTRATOR_CHILD") == "1":
        raise Denied("The parent manages long jobs. Put the proposed command and outputs in parent_runs.")
    expected = procwatch_dir()
    if not expected or os.environ.get("PROCWATCH_DIR") != expected:
        raise Denied("`procwatch` is not available for this delegated work (the session has no procwatch extension, "
                     "or this delegation has no procwatch records folder of its own). Run the command directly in "
                     "the foreground and wait for it to end; agentrun sets no time limit on it.")
    words, command = list(argv[1:]), []
    if "--" in words:  # as procwatch reads its arguments: the command is everything after the first --
        index = words.index("--")
        words, command = words[:index], words[index + 1:]
    if not words or words[0] not in PROCWATCH_ACTIONS:
        raise Denied(f"`procwatch {words[0] if words else ''}` is not allowed for delegated work: use procwatch "
                     f"{', '.join(sorted(PROCWATCH_ACTIONS))} only.")
    i = 1
    while i < len(words):
        word = words[i]
        i += 1
        if not word.startswith("-") or word == "-":
            continue  # a process name
        option, equals, value = word.partition("=")
        if option.startswith("-n") and not option.startswith("--") and len(option) > 2:
            option, equals, value = "-n", "", word[2:]  # -n5
        if option not in PROCWATCH_OPTIONS:
            raise Denied(f"`procwatch ... {option}` is not an option the guard knows for delegated work: write "
                         f"procwatch's options in full ({', '.join(sorted(PROCWATCH_OPTIONS))}). Its records "
                         "folder is the one agentrun set up.")
        takes = PROCWATCH_OPTIONS[option]
        if equals and not takes:
            raise Denied(f"`procwatch ... {word}`: {option} takes no value.")
        if takes and not equals and not value:
            value, i = (words[i] if i < len(words) else ""), i + 1
        if option == "--log":
            check_write(_slice(word, len(option) + 1) if equals else value, cwd)
    if command:
        if words[0] not in ("run", "start"):
            raise Denied(f"`procwatch {words[0]}` runs no command: only procwatch run and start take one after --.")
        if any(getattr(word, "computed", False) for word in command):
            raise Denied(COMPUTED_SCRIPT)
        check_shell(shell_text(command), cwd)


def shell_input(argv: list[str]) -> tuple[str, str | None]:
    """Where a shell (bash, sh, ...) takes its script: ("c", SCRIPT) for -c, ("file", FILE), ("stdin", None),
    or ("none", None) for --version / --help."""
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            return ("file", argv[i + 1]) if i + 1 < len(argv) else ("stdin", None)
        if arg == "-":
            return "stdin", None
        if arg in ("--version", "--help"):
            return "none", None
        if not arg.startswith("-"):
            return "file", arg
        if arg in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file"):
            i += 2
            continue
        if not arg.startswith("--") and "c" in arg[1:]:
            return "c", argv[i + 1] if i + 1 < len(argv) else ""
        if not arg.startswith("--") and "s" in arg[1:]:
            return "stdin", None
        i += 1
    return "stdin", None


def reads_script_from_stdin(argv: list[str]) -> bool:
    """A shell without -c or a script file, one given /dev/stdin (/dev/fd/0, /proc/self/fd/0) as its script file,
    or `source /dev/stdin`: it runs what comes on standard input."""
    program = name(argv[0]) if argv else ""
    if program in SHELLS:
        kind, script = shell_input(argv)
        return kind == "stdin" or (kind == "file" and posixpath.normpath(script or ".") in STDIN_SCRIPTS)
    if program in ("source", "."):
        operands = argv[2:] if argv[1:2] == ["--"] else argv[1:]
        return bool(operands) and (operands[0] == "-" or posixpath.normpath(operands[0]) in STDIN_SCRIPTS)
    return False


def check_scripts(argv: list[str], extra: list[str]) -> None:
    """The script a shell, source / . or trap runs must be literal text the guard has split; a shell may not
    read its script from a pipe, and aliases and the shell options that move cd may not be turned on."""
    program = name(argv[0]) if argv else ""
    if program in SHELLS:
        kind, script = shell_input(argv)
        if kind in ("c", "file") and getattr(script, "computed", False):
            raise Denied(COMPUTED_SCRIPT)
        for i in range(1, len(argv) - 1):
            option, value = argv[i], argv[i + 1]
            if option in ("-O", "-o") and value in SHELL_OPTIONS:
                raise Denied(f"`{program} -O {value}` is not allowed for delegated work: cd or an alias would then go "
                             "where the guard does not see.")
    if program in ("source", ".") and any(getattr(word, "computed", False) for word in argv[1:2]):
        raise Denied(COMPUTED_SCRIPT)
    if reads_script_from_stdin(argv):
        if not getattr(argv[0], "stdin_given", False):
            raise Denied(f"`{program}` reading its script from a pipe (or with no input) is not allowed for delegated "
                         "work: the guard cannot see the script. Run the commands directly, or use `bash -c '...'`, a "
                         "here-document or a script file.")
        if any(getattr(word, "herestring", False) and getattr(word, "computed", False) for word in extra):
            raise Denied(COMPUTED_SCRIPT)
        for word in extra:
            operator = getattr(word, "operator", None)
            if operator == "<" and getattr(word, "computed", False):
                raise Denied(f"`{program}` reading its script from a process substitution (`< <(...)`) or a file "
                             "named by $( ) is not allowed for delegated work: the guard cannot see the script. "
                             "Run the commands directly, or use `bash -c '...'`, a here-document or a script file.")
            if operator == "<&" and word not in ("0", "-"):
                raise Denied(f"`{program}` reading its script from another file descriptor (`<&{word}`) is not "
                             "allowed for delegated work: the guard cannot see the script. Run the commands "
                             "directly, or use `bash -c '...'`, a here-document or a script file.")
    if program == "alias" and any(word != "-p" for word in argv[1:]):
        raise Denied("Defining aliases is not allowed for delegated work: an alias can run cd or other commands "
                     "the guard does not see. Write the command directly.")
    if program == "trap":
        _, operands = option_values(argv, "")
        if len(operands) >= 2 and (operands[0] not in ("", "-") or getattr(operands[0], "computed", False)):
            raise Denied("`trap` with a command is not allowed for delegated work: the guard does not see when the "
                         "command runs (a DEBUG trap runs it before every command). Clean up at the end of the line "
                         "instead.")
    if program == "shopt" and "-u" not in argv[1:]:
        for option in SHELL_OPTIONS.intersection(argv[1:]):
            raise Denied(f"`shopt {option}` is not allowed for delegated work: cd or an alias would then go "
                         "somewhere other than the path it names.")


def check_command(argv: list[str], extra: list[str], cwd: str) -> None:
    program = name(argv[0]) if argv else ""
    # The words dropped before the program (wrappers such as nohup, setsid, env -C DIR, timeout 10) and
    # the redirection targets. A path there is checked as written (`> /runs/live/x`, `> ../../x`, and a
    # bare `> AGENTS.md`, which a cd may have moved), unless it is the target of an input redirection
    # (`< /workspace/data.txt`), which only reads it.
    inputs = input_values(extra)
    for index, word in enumerate(extra):
        if name(word) in ("nohup", "setsid"):
            raise Denied(f"Starting processes in the background ({name(word)}) is not allowed for delegated "
                         "work: run commands in the foreground and wait for them.")
        if word.startswith(PATH_STARTS) or not ASSIGNMENT.match(word):
            check_read(word, cwd)
            if not getattr(word, "reads", False) and index not in inputs:
                check_write(word, cwd)
    check_assignments(argv, extra, cwd)
    if argv and not getattr(argv[0], "not_program", False) and not literal_program(argv[0]):
        raise Denied(f"The command word `{argv[0] or '$(...)'}` is not allowed: {NOT_LITERAL_COMMAND}")
    if not program:
        return
    if program in AGENTS:
        raise Denied(f"Starting `{program}` is not allowed for delegated work: a delegate may not start "
                     "another agent or agentrun service. Do the work yourself.")
    if program in FORBIDDEN_PROGRAMS:
        raise Denied(f"`{program}` is not allowed for delegated work: GitHub and remotes are for the "
                     "requesting agent.")
    if program in BACKGROUND:
        raise Denied(f"Starting processes in the background ({program}) is not allowed for delegated work: "
                     "run commands in the foreground and wait for them.")
    if program == "procwatch":
        check_procwatch(argv, cwd)
    if program == "git":
        check_git(argv, cwd)
        for target in git_output_files(argv):
            check_write(target, cwd)
    check_scripts(argv, extra)
    if program == "find":
        check_find(argv, cwd)
    if program == "patch":
        directory, written, read = patch_files(argv)
        base = cwd
        if directory is not None:
            check_write(directory, cwd)
            base = absolute(directory, cwd)  # patch changes to -d DIR before anything else
        for path in written:
            check_write(path, base)
        for path in read:
            check_read(path, base)
    paths = [a for a in argv[1:] if not a.startswith("-")]
    directories = target_directories(argv, *TARGET_DIRECTORY[program]) if program in TARGET_DIRECTORY else []
    for directory in directories:
        check_write(directory, cwd)
    if program in WRITE_ALL:
        for path in paths:
            check_write(path, cwd, removes=program in ("rm", "rmdir"))
    elif program == "sed" and sed_in_place(argv):
        for path in sed_files(argv):
            check_write(path, cwd)
    elif program in WRITE_LAST and len(paths) >= 2 and not directories:
        check_write(paths[-1], cwd)
    if program in WRITE_LAST and (directories or len(paths) >= 2):
        # Into a folder (-t DIR, or a last operand that may be one), each source lands as DIR/basename(SOURCE).
        places = directories or [paths[-1]]
        for source in without(paths, directories) if directories else paths[:-1]:
            base = posixpath.basename(posixpath.normpath(source))
            if base not in ("", ".", ".."):
                for place in places:
                    landed = shell_words.Word(posixpath.join(place, base))
                    landed.expands = getattr(source, "expands", False) or getattr(place, "expands", False)
                    check_write(landed, cwd)
    if program == "mv":  # mv removes its sources: every operand but the destination
        for path in without(paths, directories) if directories else paths[:-1]:
            check_write(path, cwd, removes=True)
    if program in ("ln", "cp"):
        check_links(argv, cwd, paths, directories)
    elif program == "dd":
        for arg in argv[1:]:
            if arg.startswith("of="):
                check_write(arg[3:], cwd)
    for path in output_files(argv):
        check_write(path, cwd)
    for arg in argv[1:]:
        check_read(arg, cwd)


class _Text(str):
    """The command line, noting where the splitter last asked whether `<<<` starts: it asks that only at
    the start of a redirection operator, just before it takes the next word as the target. `ansi`: a
    `$'...'` started since the splitter last ended a word; `owner` (the splitter) is told where."""

    at: int | None = None
    ansi = False
    owner = None

    def startswith(self, prefix, *args):
        if prefix == "<<<" and args:
            self.at = args[0]
        found = str.startswith(self, prefix, *args)
        if prefix == "$'" and found:
            self.ansi = True
            if self.owner is not None:
                self.owner.mark()
        return found


class _RedirectSplitter(_Splitter):
    """shell_words' splitter that also marks the targets of input redirections (`< file`) with
    `reads = True` (a here-string's also with `herestring = True`). A target whose operator it could not
    tell stays unmarked: checked as written. It marks `computed = True` on a word with a $( ), `...` or
    $'...' in it (the text the shell uses is not the word as split) and `computed_at` with where in the
    word the first one is. Every word of a command whose standard input is redirected (`<`, `<<<`, a
    here-document) gets `stdin_given = True`; a here-document's body is noted on the first word of its
    command (`heredocs`), for _split to split when that command runs what comes on its standard input. Every
    redirection target notes its operator (`operator`: `<`, `<&`, `>`, ...; None when not known). bash runs the
    $( ) and `...` of a here-document body whose delimiter is not quoted (`<<EOF`) whatever the command: they are
    split as scripts of their own (`literal`: per pending here-document, whether its delimiter is quoted).

    `tokens` lists, in order, each command (its index in `commands`) and each separator character that ended one
    (`;`, `&`, `|`, `(`, `)` or a newline, with its index in the text), for _split to see how the commands are
    joined (operators())."""

    def __init__(self, text: str, depth: int, state: _State) -> None:
        self.tokens: list[int | tuple[str, int]] = []
        self.reading = False
        self.operator = None
        self.substituted = False
        self.computed_at: int | None = None
        self.given = False
        self.literal: list[bool] = []
        super().__init__(_Text(text), depth, state)
        self.text.owner = self

    def mark(self) -> None:
        if self.computed_at is None:
            self.computed_at = len("".join(self.word))

    def substitute(self, inner: str) -> None:
        self.substituted = True
        self.mark()
        outer = getattr(self.state, "arithmetic", False)
        self.state.arithmetic = inner.startswith("(")  # $(( )): an arithmetic expression, not a command
        try:
            super().substitute(inner)
        finally:
            self.state.arithmetic = outer

    @property
    def redirect(self) -> bool:
        return self._redirect

    @redirect.setter
    def redirect(self, value: bool) -> None:
        if value:
            start, end = self.text.at, self.text.at
            self.text.at = None
            while end is not None and end < len(self.text) and self.text[end] in "<>&|":
                end += 1
            self.operator = str(self.text[start:end]) if start is not None else None
            self.reading = self.operator in READ_REDIRECTIONS
        self._redirect = value

    def end_word(self) -> None:
        target = self.in_word and self.heredoc is None and self._redirect
        heredoc = self.in_word and self.heredoc is not None
        reading, operator = self.reading, self.operator
        computed = self.substituted or self.text.ansi
        at = self.computed_at or 0
        words, targets = len(self.words), len(self.targets)
        if heredoc:
            if self.text.at is None or not str.startswith(self.text, "<<", self.text.at):
                raise RuntimeError("the guard lost a here-document's operator; it cannot follow the line")
            start = self.text.at + (3 if self.heredoc else 2)  # the splitter asked about `<<<` at the `<<`
            _, end = _heredoc_delimiter(self.text, start)
            self.literal.append(any(c in str(self.text[start:end]) for c in "'\"\\"))
        super().end_word()
        self.substituted = self.text.ansi = False
        self.computed_at = None
        if target:
            self.targets[-1].operator = operator
        if target and reading:
            self.targets[-1].reads = True
            self.targets[-1].herestring = operator == "<<<"
            self.given = True
        if heredoc:
            self.given = True
        if computed:
            for word in self.words[words:] + self.targets[targets:]:
                word.computed = True
                word.computed_at = at

    def end_command(self) -> None:
        separator = self.separator(sys._getframe(1))
        self.end_word()
        if self.given:
            for word in self.words:
                word.stdin_given = True
        self.given = False
        count = len(self.commands)
        super().end_command()
        if len(self.commands) > count:
            self.tokens.append(count)
        if separator is not None:
            self.tokens.append(separator)

    def separator(self, caller) -> tuple[str, int] | None:
        """The separator character shell_words' loop (the caller) is at when it ends a command, with its index;
        None at the end of the text. The loop ends a command only at `;`, `&`, `|`, `(`, `)` and a newline, with
        its index in `i`; anything else means shell_words changed, and the guard refuses rather than guess."""
        at = caller.f_locals.get("i") if caller.f_code is _Splitter.run.__code__ else None
        if not isinstance(at, int):
            raise RuntimeError("shell_words ended a command outside its loop; the guard cannot follow the line")  # noqa: TRY004
        if at >= len(self.text):
            return None
        character = str.__getitem__(self.text, at)
        if character not in ";&|()\n":
            raise RuntimeError(f"shell_words ended a command at {character!r}; the guard cannot follow the line")
        return character, at

    def here_documents(self, i: int) -> int:
        """Skip the bodies of the here-documents opened on the line that just ended (shell_words' loop), noting
        each body on the first word of its command; one with no command word is split as a script at once."""
        text, n = self.text, len(self.text)
        for delimiter, strip_tabs, words in self.pending:
            start = body_end = i
            while i < n:
                end = text.find("\n", i)
                end = n if end < 0 else end
                line = text[i:end]
                body_end, i = i, end + 1
                if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                    break
                body_end = i
            body = str(text[start:body_end])
            if not self.literal.pop(0):
                self.body_substitutions(body)
            if words:
                words[0].heredocs = [*getattr(words[0], "heredocs", []), body]
            elif self.depth < MAX_DEPTH:
                self.nested.extend(_split(body, self.depth + 1, self.state))
        self.pending = []
        return min(i, n)

    def body_substitutions(self, body: str) -> None:
        """Split the $( ), $(( )) and `...` of a here-document body as bash expands them (quotes are text there)."""
        i, n = 0, len(body)
        while i < n:
            if body[i] == "\\":
                i += 2
                continue
            if body.startswith("$(", i):
                end = _closing(body, i + 2)
                inner = body[i + 2:end]
            elif body[i] == "`":
                end = _backquote_end(body, i + 1)
                inner = body[i + 1:end]
            else:
                i += 1
                continue
            if end >= n:
                self.state.unclosed = True
            if self.depth < MAX_DEPTH:
                outer = getattr(self.state, "arithmetic", False)
                self.state.arithmetic = inner.startswith("(")  # $(( )): an arithmetic expression, not a command
                try:
                    self.nested.extend(_split(inner, self.depth + 1, self.state))
                finally:
                    self.state.arithmetic = outer
            i = end + 1


def function_body(words: list[str]) -> list[str]:
    """`function NAME { BODY; }` (or `function NAME`, before `()` or a newline): the words less `function NAME`,
    so the body's first command is checked like any other. bash runs the body when NAME is called."""
    lead = 0
    while lead < len(words) and words[lead] in shell_words.RESERVED:
        lead += 1
    if words[lead:lead + 1] == ["function"]:
        return words[:lead] + words[lead + 2:]
    return words


class _Step:
    """One simple command of a script, for _Walk: its leading reserved words (`lead`: if, !, {, ...), its program
    word (`program`), `own`: the commands _unwrap found in it as (argv, extra, wrappers: the words dropped before
    the program), and `children`: the scripts it runs (bash -c, eval, env -S, a here-string or here-document a
    shell reads), whose commands are theirs, not own."""

    def __init__(self, lead: list[str], program: str) -> None:
        self.lead, self.program = lead, program
        self.own: list[tuple[list[str], list[str], list[str]]] = []
        self.children: list[_Script] = []


class _Script(list):
    """What _split gives: the (command, extra) pairs shell_words expects, every one of the text and of the
    scripts in it; and, for _Walk, `items`: its steps (_Step) in order with the operators that join them
    (`&&`, `||`, `|`, `;`, `(`, `)`), and `floating`: the scripts of its $( ), `...` and <( ) and of a
    here-document no command reads, which run in a subshell of their own."""

    def __init__(self) -> None:
        super().__init__()
        self.items: list[_Step | str] = []
        self.floating: list[_Script] = []


def operators(tokens: list[int | tuple[str, int]]) -> list[int | str]:
    """The splitter's tokens with the separator characters read as bash's operators: `&&`, `||`, `|` (also
    `|&`), `(`, `)` and `;` (also a newline, `&`, `;;`, `;&` and `;;&`, which end a command like `;` does)."""
    out: list[int | str] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        i += 1
        if isinstance(token, int):
            out.append(token)
            continue
        character, at = token
        following = tokens[i] if i < len(tokens) else None
        pair = character + following[0] if isinstance(following, tuple) and following[1] == at + 1 else ""
        if pair in ("&&", "||", "|&", ";;", ";&"):
            i += 1
            out.append(pair if pair in ("&&", "||") else "|" if pair == "|&" else ";")
        elif character in "|()":
            out.append(character)
        else:
            out.append(";")
    return out


def _split(text: str, depth: int, state: _State) -> _Script:
    """shell_words._split with this module's splitter. It replaces shell_words._split in this process, so
    the scripts a line holds ($( ), `bash -c '...'`, eval) are split the same way. A script is computed when
    the word that holds it is, or (eval, env -S, watch: their words are joined) any word of its command;
    such a script is refused (COMPUTED_SCRIPT). The here-string or here-document a shell (or `source
    /dev/stdin`) reads is split as a script, right after that command. The first word of an arithmetic
    `$(( ))`, a `[[ ]]` (each part of it the splitter cut at `&&`, `||`, `|`, `(` or `)`), a `case` subject or a
    lone word inside a `case` (a pattern) is marked `not_program`.
    Each script split while this one is (`state.collector`) is noted as a child of the step that runs it or as
    floating; a function definition (`function NAME`, `NAME ()`) is noted on the state (`functions`)."""
    outer = getattr(state, "computed", False)
    arithmetic = getattr(state, "arithmetic", False)
    parent = getattr(state, "collector", None)
    if outer or getattr(text, "computed", False):
        raise Denied(COMPUTED_SCRIPT)
    # A script the line runs (bash -c, eval, watch, env -S, $( ), the here-string or here-document a shell reads)
    # may not send a command to the background either; check_shell searches the line itself.
    # Only the script of `bash -lc SCRIPT` given as an argv (decide()) is known to be bash's.
    if depth and not arithmetic and background_ampersand(
            text, arithmetic_commands=depth == 1 and getattr(state, "bash_argv", False)):
        raise Denied(BACKGROUND_AMPERSAND)
    state.arithmetic = False
    script = _Script()
    splitter = _RedirectSplitter(text, depth, state)
    found = []
    cases = 0  # `case` commands open at this level
    in_test = False  # inside a `[[ ]]` whose `&&`, `||`, `|`, `(` or `)` the splitter took for an operator
    try:
        state.collector = script.floating
        commands = splitter.run()
        for token in operators(splitter.tokens):
            if isinstance(token, str):
                in_test = in_test and token != ";"  # a `;` or newline cannot be inside `[[ ]]`
                script.items.append(token)
                continue
            words, targets = commands[token]
            body = function_body(words)
            if len(body) != len(words):
                state.functions = True
            words = body
            lead = 0
            while lead < len(words) and words[lead] in shell_words.RESERVED:
                lead += 1
            reserved = words[:lead]
            if "coproc" in reserved:
                raise Denied("`coproc` is not allowed for delegated work: it starts the command in the background. "
                             "Run commands in the foreground and wait for them.")
            cases += reserved.count("case")
            test = (arithmetic or in_test or "[[" in reserved or "case" in reserved
                    or (cases > 0 and len(words) - lead == 1))
            if in_test or "[[" in reserved:
                in_test = "]]" not in words
            cases = max(0, cases - reserved.count("esac"))
            state.computed = any(getattr(word, "computed", False) for word in words)
            step = _Step(reserved, words[lead] if lead < len(words) else "")
            state.collector = step.children
            entries = []
            unwrapped = _unwrap(env_words(words), depth, state)
            loose = [word for word in words if word not in shell_words.RESERVED]
            if not unwrapped and (loose or targets):
                # No program: only redirections and assignments (`> log.txt`, `X=1 > f`). Bash still opens
                # the targets, so they are checked like those of a command.
                unwrapped = [([], loose)]
            for command, extra in unwrapped:
                if test and command:
                    command[0].not_program = True
                found.append((command, extra + targets))
                entries.append((command, extra + targets, extra))
                if depth < MAX_DEPTH and command and reads_script_from_stdin(command):
                    scripts = [t for t in targets if getattr(t, "herestring", False)]
                    scripts += [body for word in words for body in getattr(word, "heredocs", [])]
                    for inner in scripts:
                        found.extend(_split(inner, depth + 1, state))
            theirs = {id(command) for child in step.children for command, _ in child}
            step.own = [entry for entry in entries if id(entry[0]) not in theirs]
            script.items.append(step)
            state.computed = outer
    finally:
        state.computed = outer
        state.arithmetic = arithmetic
        state.collector = parent
    for i in range(len(script.items) - 2):  # NAME ( ) { ...; }: a function definition
        if isinstance(script.items[i], _Step) and script.items[i + 1:i + 3] == ["(", ")"]:
            state.functions = True
    script.extend(found + splitter.nested)
    if parent is not None:
        parent.append(script)
    return script


shell_words._split = _split  # _unwrap and the splitter call it for the scripts a line holds


def split(text: str, state: _State) -> _Script:
    return _split(text, 0, state)


def literal(word: str) -> bool:
    """The shell takes the word as written: no variable other than the HOME words, no $( ), `...` or
    $'...', no glob or brace, no ~user, not empty and not `-`."""
    if getattr(word, "computed", False) or getattr(word, "expands", False) or word in ("", "-"):
        return False
    for prefix in HOME_WORDS:
        if word == prefix or word.startswith(prefix + "/"):
            if not home():
                return False
            word = word[len(prefix):]
            break
    return "$" not in word and not word.startswith("~")


def literal_program(word: str) -> bool:
    """A command word the shell takes as written (`[` included); see literal()."""
    return word == "[" and not getattr(word, "computed", False) or literal(word)


def change_directory(argv: list[str], cwds: list[str]) -> list[str]:
    """Where a cd / pushd may take the line: its target resolved against each directory the line may be
    in, with the real path when a link leads elsewhere. Refused unless the target is a literal path that
    is not / and not in a protected folder (forbidden_write)."""
    program, target, options = name(argv[0]), None, True
    for arg in argv[1:]:
        if options and arg == "--":
            options = False
        elif options and arg.startswith("-") and arg != "-" and not arg[1:].isdigit():
            continue  # cd -P / -L / -e / -@, pushd -n
        else:
            target = arg
            break
    shown = program if target is None else f"{program} {target}"
    if target is None:
        if program == "pushd":  # swaps the top two directories of the stack
            raise Denied(f"`pushd` without a directory is not allowed: {NOT_LITERAL}")
        target = "~"
    # A computed command word: the cd comes from a script built while the line runs (`bash -c "cd $(x)"`),
    # whose target the split may have lost.
    if (getattr(argv[0], "computed", False) or not literal(target)
            or (program == "pushd" and re.fullmatch(r"[+-][0-9]+", target))):
        raise Denied(f"`{shown}` is not allowed: {NOT_LITERAL}")
    found = []
    for cwd in cwds:
        path = absolute(target, cwd)
        real = posixpath.normpath(os.path.realpath(path))
        for candidate in dict.fromkeys((path, real)):
            if under(candidate, WORKSPACE) and not in_place():
                raise Denied("Working in the original repository (/workspace) is not allowed: stay in the current "
                             "directory, your private copy.")
            if candidate == "/" or forbidden_write(candidate):
                place = WORKSPACE if in_place() else "your private copy"
                raise Denied(f"`{shown}` is not allowed: {candidate} is outside the folders you may "
                             f"work in. Change directory only within {place}, your scratch folder, your "
                             "HOME or /tmp, or use paths relative to the current directory.")
            found.append(candidate)
    return found


def merged(*groups: list[str]) -> list[str]:
    """The directories of every group, each once, in order."""
    return list(dict.fromkeys(path for group in groups for path in group))


class _Flow:
    """Where each command of one line may run (`where`, by the id of its argv), from the directory the call
    starts in: _Walk follows each script; `seen` is every directory the line may be in at any point. A cd that
    change_directory refuses is noted (`refusals`) and raised when check_shell reaches that command, so the
    refusals come in the order of the line. A function defined anywhere in the line may run any cd of its body
    whenever it is called: then no step is narrowed (`functions`)."""

    def __init__(self, cwd: str, state: _State) -> None:
        self.seen = [cwd]
        self.where: dict[int, list[str]] = {}
        self.refusals: dict[int, Denied] = {}
        self.functions = getattr(state, "functions", False)

    def note(self, argv: list[str], directories: list[str]) -> None:
        self.where[id(argv)] = merged(self.where.get(id(argv), []), directories)

    def change(self, argv: list[str], directories: list[str]) -> list[str]:
        """Where a cd / pushd run in any of directories leads."""
        try:
            targets = merged(change_directory(argv, directories))
        except Denied as refusal:
            self.refusals[id(argv)] = refusal
            return directories
        self.seen = merged(self.seen, targets)
        if len(self.seen) > MAX_DIRECTORIES:
            raise Denied("Too many directory changes in one command for the guard to follow: run them as "
                         "separate commands, or use absolute paths.")
        return targets

    def script(self, script: _Script, start: list[str]) -> list[str]:
        """Follow a script from start; the directories it may end in. Its floating scripts ($( ), <( ), ...)
        may run while any of its commands runs: they start from every directory seen."""
        final = _Walk(self, script.items).sequence(start)
        for inner in script.floating:
            self.script(inner, list(self.seen))
        return final


class _Walk:
    """Follows one script's steps as bash runs them, with the directories a command may run in and, after it,
    where the line may be when it succeeded and when it failed: in `A && B` B runs only where A succeeded, so
    after `cd X &&` only X; in `A || B` only where A failed (for a cd, where it started); after `;` or a newline
    either. A subshell `( ... )` and the elements of a pipeline leave the directory as it was (the last element
    may not: lastpipe, zsh); a cd behind a wrapper (env cd, nice cd) may move nothing; `!` swaps success and
    failure. Inside a compound command (if, case, while, until, for, select, { }), after a function definition,
    a stray operator or a reserved word out of place nothing is narrowed: a command may run in every directory
    seen, as a loop may repeat a cd."""

    def __init__(self, flow: _Flow, items: list[_Step | str]) -> None:
        self.flow, self.items, self.at = flow, items, 0
        self.open: list[str] = []  # the compound commands open: their opening words
        self.loose = False

    def unsure(self) -> bool:
        return self.loose or bool(self.open) or self.flow.functions

    def settle(self, success: list[str], failure: list[str]) -> tuple[list[str], list[str]]:
        if self.unsure():
            return list(self.flow.seen), list(self.flow.seen)
        return success, failure

    def peek(self) -> _Step | str | None:
        return self.items[self.at] if self.at < len(self.items) else None

    def skip_newlines(self) -> None:
        """bash reads on past a newline after `&&`, `||` and `|`."""
        while self.peek() == ";":
            self.at += 1

    def sequence(self, start: list[str], closing: int | None = None) -> list[str]:
        """Commands joined by `;` and newlines, up to the end or (closing: the compound commands open at its
        `(`) the `)` that closes the subshell; the directories the line may be in after them."""
        current = start
        while self.at < len(self.items):
            item = self.items[self.at]
            if item == ")" and closing is not None and len(self.open) <= closing:
                break
            if isinstance(item, _Step) or item == "(":
                current = merged(*self.and_or(current))
                continue
            self.at += 1
            if item in ("&&", "||", "|") or (item == ")" and not self.open):  # a `)` in a case is a pattern's
                self.loose = True
        return self.settle(current, current)[0]

    def and_or(self, start: list[str]) -> tuple[list[str], list[str]]:
        success, failure = self.pipeline(start)
        while self.peek() in ("&&", "||"):
            operator = self.items[self.at]
            self.at += 1
            self.skip_newlines()
            if operator == "&&":
                then_success, then_failure = self.pipeline(success)
                success, failure = then_success, merged(failure, then_failure)
            else:
                else_success, else_failure = self.pipeline(failure)
                success, failure = merged(success, else_success), else_failure
        return self.settle(success, failure)

    def pipeline(self, start: list[str]) -> tuple[list[str], list[str]]:
        success, failure = self.element(start)
        if self.peek() != "|":
            return success, failure
        while self.peek() == "|":
            self.at += 1
            self.skip_newlines()
            success, failure = self.element(start)
        after = merged(start, success, failure)
        return self.settle(after, after)

    def element(self, start: list[str]) -> tuple[list[str], list[str]]:
        item = self.peek()
        if item == "(":
            self.at += 1
            self.sequence(start, len(self.open))
            if self.peek() == ")":
                self.at += 1
            return self.settle(start, start)
        if isinstance(item, _Step):
            self.at += 1
            return self.step(item, start)
        return start, start  # an operator where a command belongs: sequence() reads it

    def compound(self, step: _Step) -> None:
        """Note the compound commands the step's reserved words (and a for / select) open and close."""
        for word in [*step.lead, *([step.program] if step.program in ("for", "select") else [])]:
            if word in COMPOUND_OPENERS or word in ("for", "select"):
                self.open.append(word)
            elif word == "do":
                if not (self.open and self.open[-1] in LOOP_HEADS):
                    self.open.append(word)
            elif word in COMPOUND_CLOSERS:
                if self.open:
                    self.open.pop()
                else:
                    self.loose = True
            elif word in ("then", "elif", "else") and not self.open or word == "coproc":
                self.loose = True

    def step(self, step: _Step, start: list[str]) -> tuple[list[str], list[str]]:
        unsure = self.unsure()
        self.compound(step)
        unsure = unsure or self.unsure()
        flow = self.flow
        here = list(flow.seen) if unsure else start
        reached: list[str] = []
        for child in step.children:  # a script the command runs: eval and source run it in this shell
            reached = merged(reached, flow.script(child, here))
        success = failure = here
        for argv, _extra, wrappers in step.own:
            flow.note(argv, here)
            program = name(argv[0]) if argv else ""
            if program in ("cd", "pushd"):
                targets = flow.change(argv, here)
                in_shell = len(step.own) == 1 and all(ASSIGNMENT.match(w) or w in CD_IN_SHELL for w in wrappers)
                success = targets if in_shell else merged(here, targets)
            elif program == "popd":  # back to a directory pushed earlier: any seen
                success = failure = list(flow.seen)
        if "!" in step.lead:
            success = failure = merged(success, failure)
        if reached:
            success, failure = merged(success, reached), merged(failure, reached)
        return self.settle(success, failure)


def check_shell(text: str, cwd: str, bash_argv: bool = False) -> None:
    """Refuse the line (Denied). bash_argv: the text is the argv `bash -lc SCRIPT` (or zsh's) joined, so bash
    runs SCRIPT; the line itself is a Bash tool's, which bash or zsh runs."""
    state = _State()
    state.bash_argv = bash_argv
    script = split(text, state)
    flow = _Flow(cwd, state)
    flow.script(script, [cwd])
    for argv, extra in script:
        directories = flow.where.get(id(argv))
        if directories is None:
            raise RuntimeError(f"the guard lost where `{_join(argv)}` runs")
        for directory in directories:
            check_command(argv, extra, directory)
        for letter, target in env_options(extra):
            if letter == "C":  # env -C DIR runs the command in DIR (checked like a cd that lasts for it)
                option = shell_words.Word("env -C")
                for directory in change_directory([option, target], directories):
                    check_command(argv, [], directory)
        for option, target in uv_directories(extra):  # checked like env -C DIR
            for directory in change_directory([shell_words.Word(f"uv {option}"), target], directories):
                check_command(argv, [], directory)
        if id(argv) in flow.refusals:
            raise flow.refusals[id(argv)]
    found = FALLBACK_RE.search(text) if state.unclosed else None
    if found:
        raise Denied(f"`{found.group(1)}` is not allowed for delegated work (in a line with an unclosed quote "
                     "or $( ), where it may start another agent or a background process).")
    if background_ampersand(text, arithmetic_commands=True):
        raise Denied(BACKGROUND_AMPERSAND)


# ---------------------------------------------------------------------------
# the hook
# ---------------------------------------------------------------------------

def record_canary(text: str) -> None:
    tokens = set(CANARY.findall(text))
    if not tokens:
        return
    runtime = os.environ.get("AGENTRUN_DIR", "")
    if not runtime.startswith("/"):
        raise RuntimeError("AGENTRUN_DIR is not set; the guard canary cannot be recorded")
    folder = os.path.join(runtime, "canary")
    os.makedirs(folder, exist_ok=True)
    for token in tokens:
        descriptor = os.open(os.path.join(folder, token), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(descriptor)


def working_directory(tool_input: dict, cwd: str) -> str:
    """The directory the call runs in: a `workdir` / `cwd` the tool call gives (relative to cwd), else
    cwd. Refused under /workspace and under /runs (the delegate's work copy and scratch folder excepted):
    a command run there writes what it names relatively, which the checks cannot all see."""
    for key in ("workdir", "cwd"):
        value = tool_input.get(key)
        if value is None or value == "":
            continue
        if not isinstance(value, str):
            raise ValueError(f"tool_input.{key} is not text")  # noqa: TRY004 -- invalid hook input
        cwd = absolute(value, cwd)
    for candidate in {cwd, posixpath.normpath(os.path.realpath(cwd))}:
        if (under(candidate, WORKSPACE) or under(candidate, RUNS)) and forbidden_write(candidate):
            place = WORKSPACE if in_place() else "your private copy of the repository"
            raise Denied(f"Running a command in {candidate} is not allowed: stay in {place} (the directory you "
                         "started in) and use paths relative to it.")
    return cwd


def decide(payload: dict) -> None:
    """Raise Denied when the call is refused."""
    tool = payload.get("tool_name", "")
    tool_input = payload.get("tool_input")
    if not isinstance(tool, str) or not isinstance(tool_input, dict):
        raise ValueError("the hook input has no tool_name / tool_input")  # noqa: TRY004 -- invalid hook input
    cwd = payload.get("cwd")
    if not (isinstance(cwd, str) and cwd.startswith("/")):
        cwd = os.getcwd()  # the CLI runs its hooks in its working directory
    cwd = working_directory(tool_input, cwd)
    if tool in BACKGROUND_TOOLS or tool_input.get("run_in_background") is True:
        raise Denied("Background commands and monitors are not allowed for delegated work: run commands in the "
                     "foreground and wait for them.")
    command = tool_input.get("command", "")
    readings = [command]
    bash_argv = False
    if isinstance(command, list):
        # The words of a line, or an argv (["bash", "-lc", "cd .. && ..."]): both readings are checked.
        words = list(map(str, command))
        command = " ".join(words)
        readings = [command, _join(words)]
        if len(words) == 3 and name(words[0]) in SHELLS and re.fullmatch(r"-[a-z]*c", words[1]):
            readings = [_join(words)]  # an argv (bash -lc SCRIPT): its words joined with spaces mean nothing
            bash_argv = name(words[0]) in ("bash", "zsh")
    if not isinstance(command, str):
        raise ValueError("tool_input.command is not text")  # noqa: TRY004 -- invalid hook input
    if tool == "apply_patch" or command.lstrip().startswith("*** Begin Patch"):
        for path in PATCH_PATH_RE.findall(command):  # the patch body is file content, not a command
            check_write(path.strip(), cwd)
    elif command:
        record_canary(command)
        for reading in readings:
            if PATCH_PROGRAM_RE.search(reading):  # the patch body is file content the shell checks do not read
                for path in PATCH_PATH_RE.findall(reading):
                    check_write(path.strip(), cwd)
            check_shell(reading, cwd, bash_argv)
    for key in FILE_KEYS:
        path = tool_input.get(key)
        if path is None or path == "":
            continue
        if not isinstance(path, str):
            raise ValueError(f"tool_input.{key} is not text")  # noqa: TRY004 -- invalid hook input
        check_read(path, cwd)
        if tool not in READ_TOOLS:
            check_write(path, cwd)


def main() -> int:
    raw = sys.stdin.read()
    if os.environ.get("AGENTRUN_ROLE") != "delegate":
        return 0  # registered only for delegates; anywhere else it lets everything through
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("the hook input is not a JSON object")  # noqa: TRY004 -- invalid hook input
        decide(payload)
    except Denied as refusal:
        return deny(str(refusal))
    except Exception as error:  # noqa: BLE001 - an internal error denies the call, never lets it through
        return deny(f"agentrun delegate guard failed ({type(error).__name__}: {error}); the call is refused.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
