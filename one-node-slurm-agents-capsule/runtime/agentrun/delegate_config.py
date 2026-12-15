"""Per-turn CLI configuration of a delegate (agent_cli.Delegate): the guard hooks, the settings each CLI
reads and links to the shared skills, written into the delegate's own HOME and runtime folder before every
turn, which also removes the user-level instruction files a delegate may have left in its shared HOME.

The guards are wired as each agent's worker configuration wires them (agents/claude/settings.json,
agents/codex/requirements.toml, agents/antigravity/hooks.json), with absolute paths, only the PreToolUse
guards, and delegate_guard.py added. Codex and Antigravity run them through worker_hook.py, Claude Code
directly. Runs inside the container; imported by agent_cli, which the host also imports, so the syntax
stays Python 3.7.
"""

import errno
import hashlib
import json
import os
import shlex
import stat
import tempfile
import threading
from pathlib import Path

HOOKS = Path("/home/sandbox/ai-agent-config/common/hooks")
HOOKS_OVERRIDE = "AGENTRUN_DELEGATE_HOOKS_DIR"  # tests point this at their own hook folder
WORKER_HOOK = "worker_hook.py"
GUARDS = ("block_dangerous_command", "check_login_node", "check_pip_forbidden", "check_sbatch_forbidden",
          "git_branch_guard", "delegate_guard")
# Guards for shell commands, in the order the worker configurations run them.
COMMAND_GUARDS = GUARDS
# delegate_guard also sees file reads (it refuses /proc/<pid>/environ) and writes.
READ_GUARDS = ("block_dangerous_command", "delegate_guard")
WRITE_GUARDS = ("block_dangerous_command", "delegate_guard")
HOOK_TIMEOUT = 30

# The shared skills, linked into each delegate's skill folder before every turn.
SKILLS = Path("/home/sandbox/ai-agent-config/common/skills")
SKILLS_OVERRIDE = "AGENTRUN_DELEGATE_SKILLS_DIR"  # tests point this at their own skill folder
# Skills that belong to the requesting session, not to a delegate: the run's output files, cross-review and
# delegation itself (a delegate may not start either).
SKIPPED_SKILLS = ("agentrun-contract", "cross-review", "delegate", "orchestrate")
# Claude Code runs with --setting-sources "", so it reads no skill folder of its HOME; the skills come as a
# session-only plugin (--plugin-dir) in the runtime folder, which delegate_guard protects.
CLAUDE_PLUGIN = "skills-plugin"
CLAUDE_PLUGIN_NAME = "agentrun-skills"

# Claude Code tool names (agents/claude/settings.json).
CLAUDE_COMMAND, CLAUDE_READ, CLAUDE_WRITE = "Bash", "Read|Grep|Glob", "Edit|Write|NotebookEdit"
# Claude Code tools that start a background process; delegate_guard refuses them.
CLAUDE_BACKGROUND, BACKGROUND_GUARDS = "Monitor", ("delegate_guard",)
# Antigravity tool names (agents/antigravity/hooks.json).
AGY_COMMAND = "run_command"
AGY_READ = "read_file|view_file|view_file_outline|view_code_item|view_content_chunk|list_dir|find_by_name|grep_search"
AGY_WRITE = ("write_file|edit_file|write_to_file|replace_file_content|multi_replace_file_content|sed_file"
             "|notebook_edit")
# Codex tool names (agents/codex/requirements.toml).
CODEX_COMMAND, CODEX_PATCH = "Bash", "apply_patch"

# Files in the delegate's HOME that each CLI reads as the user's global instructions (CODEX_HOME is
# <HOME>/.codex). A delegate may write its HOME, and every delegation of a provider shares it, so these are
# removed before every turn: text one delegation left there must not reach the next.
USER_INSTRUCTIONS = {"claude": (".claude/CLAUDE.md",), "codex": (".codex/AGENTS.md", ".codex/AGENTS.override.md"),
                     "antigravity": (".gemini/GEMINI.md",)}

# File names in the delegate's runtime folder that agent_cli.Delegate passes to the CLI.
CLAUDE_SETTINGS = "claude-settings.json"
EMPTY_MCP = "empty-mcp.json"
ANTIGRAVITY_SETTINGS = "agy-settings.json"

# The instructions and settings in the delegate's HOME that agentrun writes or removes (delegate_guard's
# HOME_OWNED), hashed after write() and at the end of the turn (see fingerprint). .claude.json is left out: the
# Claude Code CLI rewrites it, its own state, on every run.
HOME_CONFIG = (".codex/config.toml", ".codex/AGENTS.md", ".codex/AGENTS.override.md", ".codex/hooks.json",
               ".codex/rules", ".codex/prompts", ".codex/skills", ".gemini/GEMINI.md", ".gemini/config",
               ".claude/settings.json", ".claude/settings.local.json", ".claude/CLAUDE.md", ".claude/skills")
# Integrity hashing (fingerprint, and delegate_tree.integrity for the work folder): a regular file larger than
# INTEGRITY_HASH_LIMIT bytes is compared by its size and mtime instead of its sha256, and at most INTEGRITY_ENTRIES
# entries are recorded per fingerprint (TRUNCATED then marks it).
INTEGRITY_HASH_LIMIT = 16 * 1024 * 1024
INTEGRITY_ENTRIES = 5000
TRUNCATED = "\0truncated"
HASH_CHUNK = 1024 * 1024


def hooks_dir():
    """The folder of the shared hooks; it must hold worker_hook.py and every guard."""
    folder = Path(os.environ.get(HOOKS_OVERRIDE) or HOOKS)
    if not folder.is_absolute():
        raise ValueError("The delegate hook folder must be an absolute path: " + str(folder))
    for name in (WORKER_HOOK,) + tuple(guard + ".py" for guard in GUARDS):
        if not (folder / name).is_file():
            raise ValueError("Delegate guard hook is missing: " + str(folder / name))
    return folder


def skills_dir():
    """The folder of the shared skills; each skill is a subfolder holding SKILL.md."""
    folder = Path(os.environ.get(SKILLS_OVERRIDE) or SKILLS)
    if not folder.is_absolute():
        raise ValueError("The delegate skill folder must be an absolute path: " + str(folder))
    if not folder.is_dir():
        raise ValueError("The delegate skill folder is missing: " + str(folder))
    return folder


def link_skills(folder, skills):
    """Make folder hold one link per shared skill (SKIPPED_SKILLS left out), pointing into skills.

    Links of skills that are gone are removed; other entries (a CLI's own skills) are kept, but a non-link
    entry under a shared skill's name is refused rather than replaced.

    Codex and Antigravity delegations share their HOME, so another turn may link the same folder at once.
    Each link is made under a private name and renamed over the old entry, which is atomic for links and
    fails for a folder; a link another turn removed first is not an error."""
    folder.mkdir(parents=True, exist_ok=True)
    wanted = {entry.name: entry for entry in sorted(skills.iterdir())
              if not entry.name.startswith(".") and entry.name not in SKIPPED_SKILLS
              and (entry / "SKILL.md").is_file()}
    for entry in folder.iterdir():
        # Hidden names are a CLI's own (.system) or another turn's link being made.
        if entry.is_symlink() and entry.name not in wanted and not entry.name.startswith("."):
            unlink_link(entry)
    for name, target in wanted.items():
        path = folder / name
        if links_to(path, target):
            continue
        if os.path.lexists(str(path)) and not path.is_symlink():
            raise ValueError("Refusing to replace a delegate skill that is not a link: " + str(path))
        temporary = folder / f".{name}.{os.getpid()}.{threading.get_ident()}.link"
        unlink_link(temporary)
        os.symlink(str(target), str(temporary))
        try:
            os.replace(str(temporary), str(path))
        except OSError:
            unlink_link(temporary)
            if os.path.isdir(str(path)) and not path.is_symlink():
                raise ValueError("Refusing to replace a delegate skill that is not a link: " + str(path)) from None
            raise


def links_to(path, target):
    """Whether path is now a link to target (False for a missing path or one that is not a link)."""
    try:
        return os.readlink(str(path)) == str(target)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as error:
        if error.errno == errno.EINVAL:  # not a link
            return False
        raise


def unlink_link(path):
    try:
        os.unlink(str(path))
    except FileNotFoundError:
        pass  # another turn sharing this HOME removed it first


def remove_user_instructions(home, names):
    """Remove the files names (relative to home) if present; refuse a folder under such a name, or one
    reached through a link or a non-folder, which cannot be removed without touching what lies elsewhere."""
    for name in names:
        parent = home
        for part in Path(name).parent.parts:
            parent = parent / part
            if parent.is_symlink() or (os.path.lexists(str(parent)) and not parent.is_dir()):
                raise ValueError("Refusing to clear delegate instructions under a link or non-folder: " + str(parent))
        path = home / name
        if path.is_dir() and not path.is_symlink():
            raise ValueError("Refusing to remove a delegate instruction file that is a folder: " + str(path))
        try:
            os.unlink(str(path))  # a link is removed, never what it points at
        except FileNotFoundError:
            pass


def replace_text(path, text):
    """Replace path with text atomically through a private file beside it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + ".")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, str(path))
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise


def replace_json(path, value):
    replace_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def command_line(*parts):
    return " ".join(shlex.quote(str(part)) for part in parts)


def claude_settings(hooks):
    def entry(guard):
        item = {"type": "command", "command": command_line(hooks / (guard + ".py"))}
        if guard == "git_branch_guard":
            item["if"] = "Bash(git *)"
        return item

    return {
        "attribution": {"commit": "", "pr": ""},
        "autoMemoryEnabled": False,
        "hooks": {"PreToolUse": [
            {"matcher": matcher, "hooks": [entry(guard) for guard in guards]}
            for matcher, guards in ((CLAUDE_COMMAND, COMMAND_GUARDS), (CLAUDE_READ, READ_GUARDS),
                                    (CLAUDE_WRITE, WRITE_GUARDS), (CLAUDE_BACKGROUND, BACKGROUND_GUARDS))
        ]},
    }


def codex_sandbox(roots):
    """The Codex settings ("key=TOML value", for -c) of the workspace-write sandbox: writes only to roots (absolute
    paths), /tmp and TMPDIR, with network access (delegates install packages with uv) and no approval prompts."""
    roots = [str(root) for root in roots]
    if not roots or not all(os.path.isabs(root) for root in roots):
        raise ValueError("Sandbox writable roots must be absolute paths: " + ", ".join(roots))
    return ['sandbox_mode="workspace-write"', 'approval_policy="never"',
            "sandbox_workspace_write.writable_roots=" + json.dumps(roots),
            "sandbox_workspace_write.network_access=true",
            "sandbox_workspace_write.exclude_tmpdir_env_var=false",
            "sandbox_workspace_write.exclude_slash_tmp=false"]


def codex_config(hooks, home):
    """config.toml of a Codex delegate: the guard hooks, and no sandbox setting. Every Codex delegation shares the
    file, so it holds nothing of one delegation: its turn's command line gives the sandbox (or none), and a
    delegation's fingerprint of the file never changes because another one wrote it."""
    lines = [
        'approval_policy = "never"',
        "sqlite_home = " + json.dumps(str(home / ".codex/sqlite")),
        "",
        "[features]",
        "hooks = true",
    ]
    for matcher, guards in ((CODEX_COMMAND, COMMAND_GUARDS), (CODEX_PATCH, WRITE_GUARDS)):
        lines += ["", "[[hooks.PreToolUse]]", "matcher = " + json.dumps(matcher)]
        for guard in guards:
            lines += [
                "",
                "[[hooks.PreToolUse.hooks]]",
                'type = "command"',
                "command = " + json.dumps(command_line(hooks / WORKER_HOOK, hooks / (guard + ".py"))),
                "timeout = " + str(HOOK_TIMEOUT),
            ]
    return "\n".join(lines) + "\n"


def antigravity_hooks(hooks):
    def entry(guard):
        return {"type": "command", "timeout": HOOK_TIMEOUT,
                "command": command_line(hooks / WORKER_HOOK, "--antigravity", "PreToolUse",
                                        hooks / (guard + ".py"))}

    return {"agentrun": {"PreToolUse": [
        {"matcher": matcher, "hooks": [entry(guard) for guard in guards]}
        for matcher, guards in ((AGY_COMMAND, COMMAND_GUARDS), (AGY_READ, READ_GUARDS), (AGY_WRITE, WRITE_GUARDS))
    ]}}


def write(provider, home, runtime, directory):
    """Write the configuration the delegate's CLI reads for its next turn in directory. What is written in the
    HOME, which every delegation of the provider shares, is the same for all of them."""
    home, runtime, directory = Path(home), Path(runtime), Path(directory)
    if not directory.is_absolute() or not directory.is_dir():
        raise ValueError("The delegate's working folder must be an existing absolute path: " + str(directory))
    hooks = hooks_dir()
    skills = skills_dir()
    if provider == "claude":
        remove_user_instructions(home, USER_INSTRUCTIONS["claude"])
        replace_json(runtime / CLAUDE_SETTINGS, claude_settings(hooks))
        replace_json(runtime / EMPTY_MCP, {"mcpServers": {}})
        plugin = runtime / CLAUDE_PLUGIN
        replace_json(plugin / ".claude-plugin/plugin.json", {
            "name": CLAUDE_PLUGIN_NAME, "version": "1.0.0",
            "description": "agentrun shared skills for a delegate"})
        link_skills(plugin / "skills", skills)
    elif provider == "codex":
        remove_user_instructions(home, USER_INSTRUCTIONS["codex"])
        replace_text(home / ".codex/config.toml", codex_config(hooks, home))
        link_skills(home / ".codex/skills", skills)
    elif provider == "antigravity":
        remove_user_instructions(home, USER_INSTRUCTIONS["antigravity"])
        replace_json(runtime / ANTIGRAVITY_SETTINGS, {
            "toolPermission": "always-proceed",
            "enableTerminalSandbox": False,
            "trustedWorkspaces": [str(directory.resolve())],
            "allowNonWorkspaceAccess": True,
        })
        replace_json(home / ".gemini/config/hooks.json", antigravity_hooks(hooks))
        link_skills(home / ".gemini/config/skills", skills)
    else:
        raise ValueError("Unknown delegate provider: " + str(provider))


def signature(folder, name):
    """What the entry name of the folder descriptor is, never following a link: "dir", "symlink:<sha256 of its
    target>", "file:<mode>:sha256:<hex>" ("file:<mode>:size:<bytes>:mtime:<ns>" above INTEGRITY_HASH_LIMIT,
    "file:<mode>:unreadable" when it cannot be opened), "special:<type>", or None when it is not there."""
    try:
        info = os.stat(name, dir_fd=folder, follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode):
            return "symlink:" + hashlib.sha256(os.fsencode(os.readlink(name, dir_fd=folder))).hexdigest()
    except FileNotFoundError:
        return None
    if stat.S_ISDIR(info.st_mode):
        return "dir"
    if not stat.S_ISREG(info.st_mode):
        return "special:" + format(stat.S_IFMT(info.st_mode), "o")
    mode = format(stat.S_IMODE(info.st_mode), "o")
    if info.st_size > INTEGRITY_HASH_LIMIT:
        return "file:{}:size:{}:mtime:{}".format(mode, info.st_size, info.st_mtime_ns)
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
    except OSError:  # unreadable, gone, or replaced by a link since the stat
        return "file:" + mode + ":unreadable"
    digest = hashlib.sha256()
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return "file:" + mode + ":unreadable"
        remaining = INTEGRITY_HASH_LIMIT + 1  # a file that grew since the stat is not read on and on
        while remaining > 0:
            chunk = stream.read(min(HASH_CHUNK, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
    return "file:" + mode + ":sha256:" + digest.hexdigest()


def record(entries, key, value):
    """entries[key] = value unless entries is full (INTEGRITY_ENTRIES keys): then TRUNCATED is set and False."""
    if len(entries) >= INTEGRITY_ENTRIES:
        entries[TRUNCATED] = "truncated"
        return False
    entries[key] = value
    return True


def hash_into(entries, root, relative, key, hidden=True):
    """Record the signature of root/relative (a "/"-separated path) in entries under key and, for a folder, of
    everything below it under key + "/" + its path there. No link is followed, also on the way: a step that is a
    link or not a folder (root included) records key as "unreachable"; a missing path records nothing. hidden=False
    leaves out the names starting with "." below the folder. False once entries is full (see record)."""
    parts = relative.split("/")
    folder = None
    try:
        for part in [str(root)] + parts[:-1]:
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=folder)
            except FileNotFoundError:
                return True
            except OSError as error:
                if error.errno in (errno.ELOOP, errno.ENOTDIR):
                    return record(entries, key, "unreachable")
                raise
            if folder is not None:
                os.close(folder)
            folder = child
        value = signature(folder, parts[-1])
        if value is None:
            return True
        if not record(entries, key, value):
            return False
        if value != "dir":
            return True
        # follow_symlinks=False: fwalk descends only into real folders; links among dirs are recorded as links.
        for top, dirs, files, descriptor in os.fwalk(parts[-1], dir_fd=folder, follow_symlinks=False):
            if not hidden:
                dirs[:] = [name for name in dirs if not name.startswith(".")]
                files = [name for name in files if not name.startswith(".")]
            dirs.sort()
            below = os.path.relpath(top, parts[-1])
            for name in sorted(dirs + files):
                value = signature(descriptor, name)
                path = key + "/" + (name if below == "." else below + "/" + name)
                if value is not None and not record(entries, path, value):
                    return False
        return True
    finally:
        if folder is not None:
            os.close(folder)


def fingerprint(provider, home, runtime):
    """Signatures (see signature) of what write() produces for provider in runtime and home, and of the other
    instructions and settings agentrun owns in home (HOME_CONFIG), keyed by absolute path. Taken right after
    write() and again at the end of the turn: a difference (changes) means the delegate changed its own guard
    configuration during the turn. Below the folders of home, names starting with "." are left out: turns that
    share the HOME make their temporary files and links under such names (replace_text, link_skills), and Codex
    keeps its own skills in .codex/skills/.system."""
    names = {"claude": (CLAUDE_SETTINGS, EMPTY_MCP, CLAUDE_PLUGIN), "codex": (EMPTY_MCP,),
             "antigravity": (ANTIGRAVITY_SETTINGS, EMPTY_MCP)}.get(provider)
    if names is None:
        raise ValueError("Unknown delegate provider: " + str(provider))
    home, runtime = Path(home), Path(runtime)
    entries = {}
    for name in names:
        if not hash_into(entries, runtime, name, str(runtime / name)):
            return entries
    for relative in HOME_CONFIG:
        if not hash_into(entries, home, relative, str(home / relative), hidden=False):
            return entries
    return entries


def changes(before, after):
    """[{path, change}] between two fingerprints, by path: added, deleted, type_changed or modified. When either
    is truncated (TRUNCATED), only the paths both hold are compared, since where each one stopped differs."""
    truncated = TRUNCATED in before or TRUNCATED in after
    found = []
    for path in sorted((set(before) | set(after)) - {TRUNCATED}):
        old, new = before.get(path), after.get(path)
        if old == new or (truncated and (old is None or new is None)):
            continue
        if old is None:
            change = "added"
        elif new is None:
            change = "deleted"
        elif old.split(":", 1)[0] != new.split(":", 1)[0]:
            change = "type_changed"
        else:
            change = "modified"
        # A name that is not UTF-8 stays visible (and JSON-safe) instead of failing.
        found.append({"path": os.fsencode(path).decode("utf-8", "backslashreplace"), "change": change})
    return found
