#!/usr/bin/env python3
"""Extensions: tools kept outside agentrun that sessions can use, added and removed by the user.

An extension is a folder with an `agentrun-extension.json` that says what a session needs:

  {
    "name": "agent-procwatch",
    "description": "...",                          shown by `agentrun extension list`
    "path": ["bin"],                               folders put on the agent's PATH
    "env": {"KEY": "value"},                       for every session
    "env_batch": {...}, "env_interactive": {...},  only for batch runs / interactive sessions
    "hooks": [{"event": "Stop", "command": "bin/tool hook stop", "matcher": "..."}],
    "rules": "RULES.md",                           appended to the agent's global rules file
    "commands": [{"name": "group", "run": "bin/tool", "description": "..."}],
                                                   `agentrun group ...` runs bin/tool on the login node
    "lifecycle": "bin/tool lifecycle"              what agentrun stop-all / resume-all ask (see below)
  }

agentrun mounts the folder read-only at /opt/agentrun-extensions/NAME; relative paths in the
manifest (the first word of a hook command too) are inside it. Hooks are added to the run's own
hook settings of each agent CLI, next to agentrun's: Claude Code ~/.claude/settings.json,
Codex ~/.codex/hooks.json, Antigravity a per-run copy of ~/.gemini/config/hooks.json. Extension
hooks get each CLI's own payload and answer in its own format. Rules go into a per-run copy of the
agent's rules file (agents/claude/CLAUDE.md, agents/codex/AGENTS.md, agents/antigravity/GEMINI.md)
that is mounted in its place, so they stay in force after /clear and compaction. Cross-review reviewers use other
homes and a filtered environment, so extensions never reach them.

Commands run outside any session, on the machine where agentrun is called, with AGENTRUN_ROOT
(this checkout) and AGENTRUN_LAUNCHER (the agentrun script) set; the wizard lists them too. A
command may not take the name of one of agentrun's own commands.

`lifecycle` is a command line (its first word inside the folder, executable) that agentrun
stop-all and resume-all run on the login node, with the same environment as a command and one
action appended; it never prompts or attaches:
  running                   prints {"items": [{"id", "title", "job", "partition", "runs": [...]}]}:
                            what the extension runs now (runs: the run folders it owns)
  stranded                  the same, for items an unplanned end cut off and nothing resumed since
  stop ID...                stops those items (exit 0 all stopped, 1 some not, 2 error)
  resume --overlap JOB ID...  resumes them inside hold job JOB (exit 0 / 1 / 2 likewise)

The list lives in ~/.agentrun/extensions.json (AGENTRUN_EXTENSIONS_FILE). Each run keeps what it
used in RUN/extensions.json, so the launch script and a later resume see the same set.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import threading
from pathlib import Path

from common_util import replace_text

MANIFEST = "agentrun-extension.json"
MOUNT = "/opt/agentrun-extensions"
SNAPSHOT = "extensions.json"
NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
EVENTS = {"PreToolUse", "PostToolUse", "Stop"}
TOOL_EVENTS = {"PreToolUse", "PostToolUse"}
RESERVED_ENV = {"PATH", "HOME", "AGENTRUN_DIR", "AGENTRUN_ROLE", "AGENTRUN_AGENT"}
COMMAND_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
# agentrun's own commands (main() in the agentrun script; a test keeps the two in step).
BUILTIN_COMMANDS = {
    "agents", "sync-claude", "sync-codex", "sync-antigravity", "validate", "doctor", "dry-run", "assist",
    "experiment", "campaign", "resume", "hold", "history", "extension", "shared", "overseer", "ps", "send",
    "reviews", "wizard", "template", "templates", "skill-install", "smoke-test", "init-goal", "status", "logs",
    "tail", "list-runs", "open-run", "verify-run", "auth", "help", "attach", "tmux", "stop-all", "resume-all",
    "quick-start", "delegations", "routing", "claude-trust",
}
# Seconds a lifecycle action may take: the listings answer at once, stop and resume wait for sessions.
LIFECYCLE_TIMEOUT = {"running": 60, "stranded": 60, "stop": 1800, "resume": 1800}


def registry_path() -> Path:
    configured = os.environ.get("AGENTRUN_EXTENSIONS_FILE")
    return Path(configured).expanduser() if configured else Path.home() / ".agentrun/extensions.json"


def inside(root: Path, relative, what: str) -> str:
    if not isinstance(relative, str) or not relative or relative.startswith("/") or ".." in Path(relative).parts:
        raise ValueError(f"{what} は拡張のフォルダの中の相対パスにしてください: {relative!r}")
    if not (root / relative).exists():
        raise ValueError(f"{what} が見つかりません: {root / relative}")
    return relative


def strings(value, what: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(isinstance(k, str) and KEY.fullmatch(k) and isinstance(v, str)
                                              for k, v in value.items()):
        raise ValueError(f"{what} は {{\"名前\": \"値\"}} の形にしてください")
    # Apptainer splits --env at commas; a newline would break the generated launch script.
    unsafe = sorted(k for k, v in value.items() if "," in v or "\n" in v)
    if unsafe:
        raise ValueError(f"{what} の値にはカンマと改行を使えません: {', '.join(unsafe)}")
    reserved = RESERVED_ENV & set(value)
    if reserved:
        raise ValueError(f"{what} では次の変数は変えられません: {', '.join(sorted(reserved))}")
    return dict(value)


def load_manifest(folder) -> dict:
    """The checked manifest of an extension folder, with its absolute path added."""
    root = Path(folder).expanduser().resolve()
    if any(c in str(root) for c in ",:\n"):
        # The folder is bound into the container with --bind SRC:DST:ro, which splits at commas and colons.
        raise ValueError(f"拡張のフォルダのパスには、カンマ・コロン・改行を使えません: {root}")
    file = root / MANIFEST
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"{root} に {MANIFEST} がありません（拡張のフォルダを指定してください）") from None
    except ValueError as error:
        raise ValueError(f"{file} を JSON として読めません: {error}") from None
    if not isinstance(data, dict):
        raise ValueError(f"{file} は JSON オブジェクトにしてください")
    name = data.get("name")
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError(f"{file} の name は英小文字・数字・. _ - の 64 文字までにしてください: {name!r}")
    hooks = data.get("hooks") or []
    if not isinstance(hooks, list):
        raise ValueError(f"{file} の hooks は配列にしてください")
    checked_hooks = []
    for hook in hooks:
        if not isinstance(hook, dict) or hook.get("event") not in EVENTS or not isinstance(hook.get("command"), str):
            raise ValueError(f"{file} の hooks の各項目には event（{', '.join(sorted(EVENTS))}）と command が必要です")
        words = shlex.split(hook["command"])
        if not words:
            raise ValueError(f"{file} の hook の command が空です")
        inside(root, words[0], "hook のコマンド")
        matcher = hook.get("matcher")
        if matcher is not None and (not isinstance(matcher, str) or hook["event"] not in TOOL_EVENTS):
            raise ValueError(f"{file} の matcher は PreToolUse / PostToolUse の文字列だけに使えます")
        checked_hooks.append({"event": hook["event"], "command": hook["command"], **({"matcher": matcher} if matcher else {})})
    paths = data.get("path") or []
    if not isinstance(paths, list):
        raise ValueError(f"{file} の path は配列にしてください")
    if "prompt" in data:
        raise ValueError(f"{file} の prompt は rules に変わりました（共通ルールに足す文のファイル）")
    rules = data.get("rules")
    commands = data.get("commands") or []
    if not isinstance(commands, list):
        raise ValueError(f"{file} の commands は配列にしてください")
    checked_commands = []
    for command in commands:
        if not isinstance(command, dict) or not isinstance(command.get("name"), str) \
                or not isinstance(command.get("run"), str):
            raise ValueError(f"{file} の commands の各項目には name と run が必要です")
        if not COMMAND_NAME.fullmatch(command["name"]):
            raise ValueError(f"{file} のコマンド名は英小文字で始まる英小文字・数字・- の 32 文字までにしてください: "
                             f"{command['name']!r}")
        if command["name"] in BUILTIN_COMMANDS:
            raise ValueError(f"{file} のコマンド名 {command['name']} は agentrun のコマンドと同じです")
        if command["name"] in (c["name"] for c in checked_commands):
            raise ValueError(f"{file} にコマンド {command['name']} が 2 つあります")
        checked_commands.append({"name": command["name"], "run": inside(root, command["run"], "command の run"),
                                 "description": str(command.get("description") or "")})
    lifecycle = data.get("lifecycle")
    words = []
    if lifecycle is not None:
        if not isinstance(lifecycle, str):
            raise ValueError(f"{file} の lifecycle はコマンドの文字列にしてください")
        try:
            words = shlex.split(lifecycle)
        except ValueError as error:
            raise ValueError(f"{file} の lifecycle を読めません: {error}") from None
        if not words:
            raise ValueError(f"{file} の lifecycle が空です")
        inside(root, words[0], "lifecycle のコマンド")
        program = root / words[0]
        if not program.is_file() or not os.access(program, os.X_OK):
            raise ValueError(f"{file} の lifecycle のコマンドを実行できません（実行権限がありません）: {program}")
    return {
        "name": name,
        "description": str(data.get("description") or ""),
        "source": str(root),
        "path": [inside(root, p, "path") for p in paths],
        "env": strings(data.get("env"), "env"),
        "env_batch": strings(data.get("env_batch"), "env_batch"),
        "env_interactive": strings(data.get("env_interactive"), "env_interactive"),
        "hooks": checked_hooks,
        "rules": inside(root, rules, "rules") if rules is not None else None,
        "commands": checked_commands,
        "lifecycle": words,
    }


def read_registry() -> list[str]:
    try:
        data = json.loads(registry_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except ValueError as error:
        raise ValueError(f"{registry_path()} を読めません: {error}") from None
    folders = data.get("extensions") if isinstance(data, dict) else None
    if not isinstance(folders, list) or not all(isinstance(f, str) for f in folders):
        raise ValueError(f"{registry_path()} の形が正しくありません（{{\"extensions\": [フォルダ, ...]}}）")
    return folders


def write_registry(folders: list[str]) -> None:
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    replace_text(path, json.dumps({"extensions": folders}, ensure_ascii=False, indent=1) + "\n",
                 path.with_name("." + path.name + ".tmp"))


def registered(warn=True) -> list[dict]:
    """Every registered extension that can be used now; the others are named on stderr."""
    found = []
    for folder in read_registry():
        try:
            found.append(load_manifest(folder))
        except ValueError as error:
            if warn:
                print(f"拡張を使えないので、今回は外して起動します: {error}", file=sys.stderr)
    return found


def snapshot(run_dir) -> list[dict]:
    try:
        data = json.loads((Path(run_dir) / SNAPSHOT).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    return data.get("extensions", []) if isinstance(data, dict) else []


def mount(extension: dict) -> str:
    return f"{MOUNT}/{extension['name']}"


def container_command(extension: dict, command: str) -> str:
    words = shlex.split(command)
    words[0] = f"{mount(extension)}/{words[0]}"
    return shlex.join(words)


def ours(command) -> bool:
    return isinstance(command, str) and command.startswith(MOUNT + "/")


# ---------------------------------------------------------------------------
# per-run hook settings
# ---------------------------------------------------------------------------

def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{path} が JSON オブジェクトではありません")
    return value


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def grouped_hooks(settings: dict, extensions: list[dict], timeout: int | None) -> dict:
    """Claude Code / Codex "hooks" with earlier extension entries replaced by the current ones."""
    hooks = settings.get("hooks") if isinstance(settings.get("hooks"), dict) else {}
    cleaned = {}
    for event, groups in hooks.items():
        kept = []
        for group in groups if isinstance(groups, list) else []:
            if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                handlers = [h for h in group["hooks"] if not (isinstance(h, dict) and ours(h.get("command")))]
                if handlers:
                    kept.append(dict(group, hooks=handlers))
            else:
                kept.append(group)
        if kept:
            cleaned[event] = kept
    for extension in extensions:
        for hook in extension["hooks"]:
            handler = {"type": "command", "command": container_command(extension, hook["command"])}
            if timeout:
                handler["timeout"] = timeout
            group = {"hooks": [handler]}
            if hook.get("matcher"):
                group["matcher"] = hook["matcher"]
            cleaned.setdefault(hook["event"], []).append(group)
    return cleaned


OVERSEER_MARKER = "overseer.json"
OVERSEER_GUIDE = "runtime/agentrun/overseer_guide.md"
RULES_COPY = "container_config/rules.md"
RULES = {"claude": "agents/claude/CLAUDE.md", "codex": "agents/codex/AGENTS.md",
         "antigravity": "agents/antigravity/GEMINI.md"}


def write_rules(run_dir: Path, agent: str, extensions: list[dict], root_dir: Path) -> None:
    """The run's copy of the agent's rules file with the extensions' rules, or none when they add nothing."""
    path = run_dir / RULES_COPY
    parts = []
    for extension in extensions:
        if extension.get("rules"):
            text = (Path(extension["source"]) / extension["rules"]).read_text(encoding="utf-8").strip()
            if text:
                parts.append(text)
    # An overseer session (agentrun overseer) gets its role and its reading command here too.
    overseer = (run_dir / OVERSEER_MARKER).is_file()
    if not parts and not overseer:
        path.unlink(missing_ok=True)
        return
    text = (root_dir / RULES[agent]).read_text(encoding="utf-8").rstrip()
    if overseer:
        text += "\n\n# OVERSEER\n\n" + (root_dir / OVERSEER_GUIDE).read_text(encoding="utf-8").strip()
    if parts:
        text += "\n\n# EXTENSIONS\n\n" + "\n\n".join(parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + "\n", encoding="utf-8")


def apply(run_dir: Path, agent: str, root_dir: Path) -> None:
    """Record this run's extensions and put their hooks and rules into its agent's settings."""
    extensions = registered()
    write_json(run_dir / SNAPSHOT, {"extensions": extensions})
    if agent in RULES:
        write_rules(run_dir, agent, extensions, root_dir)
    home = run_dir / "home"
    if agent == "claude":
        path = home / ".claude/settings.json"
        settings = read_json(path)
        settings["hooks"] = grouped_hooks(settings, extensions, None)
        write_json(path, settings)
    elif agent == "codex":
        # Codex runs ~/.codex/hooks.json next to the managed hooks of /etc/codex/requirements.toml.
        path = home / ".codex/hooks.json"
        settings = grouped_hooks(read_json(path), extensions, 30)
        if settings:
            write_json(path, {"hooks": settings})
        else:
            path.unlink(missing_ok=True)
    elif agent == "antigravity":
        # agy's hooks.json is mounted read-only from agents/antigravity; a run with extensions
        # mounts this copy instead, with one named hook per extension next to agentrun's own.
        path = run_dir / "container_config/antigravity-hooks.json"
        if not any(e["hooks"] for e in extensions):
            path.unlink(missing_ok=True)
            return
        document = read_json(root_dir / "agents/antigravity/hooks.json")
        for extension in extensions:
            events = {}
            for hook in extension["hooks"]:
                handler = {"type": "command", "command": container_command(extension, hook["command"]), "timeout": 30}
                if hook["event"] in TOOL_EVENTS:
                    events.setdefault(hook["event"], []).append({"matcher": hook.get("matcher", ""), "hooks": [handler]})
                else:
                    events.setdefault(hook["event"], []).append(handler)
            document[f"agentrun-extension-{extension['name']}"] = events
        write_json(path, document)


# ---------------------------------------------------------------------------
# what the launch script and the start prompt need
# ---------------------------------------------------------------------------

def binds(extensions) -> list[str]:
    return [f"{e['source']}:{mount(e)}:ro" for e in extensions]


def environment(extensions, launch: str) -> list[str]:
    values = {}
    for extension in extensions:
        values.update(extension["env"])
        values.update(extension["env_interactive"] if launch == "interactive" else extension["env_batch"])
    return [f"{k}={v}" for k, v in values.items()]


def path(extensions) -> str:
    return ":".join(f"{mount(e)}/{p}" for e in extensions for p in e["path"])


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------

def show() -> int:
    folders = read_registry()
    if not folders:
        print("登録された拡張はありません。agentrun extension add FOLDER で登録します。")
        return 0
    for folder in folders:
        try:
            extension = load_manifest(folder)
        except ValueError as error:
            print(f"[使えません] {folder}\n    {error}")
            continue
        print(f"{extension['name']}: {extension['description']}\n    {extension['source']}")
        for command in extension["commands"]:
            print(f"    コマンド agentrun {command['name']}: {command['description']}")
    print("\n登録した拡張は、次に起動するセッションから使われます（実行中のセッションは変わりません）。")
    return 0


def add(folder: str) -> int:
    extension = load_manifest(folder)
    folders = []
    replaced = False
    mine = {command["name"] for command in extension["commands"]}
    for existing in read_registry():
        try:
            other = load_manifest(existing)
            same = other["name"] == extension["name"]
        except ValueError:
            other = None
            same = Path(existing).expanduser().resolve() == Path(extension["source"])
        if same:
            replaced = True
            continue
        clash = mine & {command["name"] for command in other["commands"]} if other else set()
        if clash:
            raise ValueError(f"コマンド {', '.join(sorted(clash))} は、登録済みの拡張 {other['name']} にもあります")
        folders.append(existing)
    folders.append(extension["source"])
    write_registry(folders)
    print(f"拡張 {extension['name']} を{'登録し直しました' if replaced else '登録しました'}: {extension['source']}")
    print("次に起動するセッションから使われます。外すときは: agentrun extension remove " + extension["name"])
    return 0


def remove(name: str) -> int:
    kept, removed = [], None
    for folder in read_registry():
        try:
            current = load_manifest(folder)["name"]
        except ValueError:
            current = None
        if name in (current, folder) or (current is None and Path(folder).name == name):
            removed = folder
            continue
        kept.append(folder)
    if removed is None:
        raise ValueError(f"{name} という拡張は登録されていません（agentrun extension list で確認できます）")
    write_registry(kept)
    print(f"拡張 {name} を外しました。次に起動するセッションから使われません。")
    return 0


def find_command(name: str) -> tuple[dict, dict] | None:
    for extension in registered(warn=False):
        for command in extension["commands"]:
            if command["name"] == name:
                return extension, command
    return None


def run_command(name: str, args: list[str], root_dir: Path, launcher: Path) -> int:
    """Run an extension's command in place of this process (`agentrun NAME ARGS`)."""
    found = find_command(name)
    if found is None:
        raise ValueError(f"知らないコマンドです: {name}")
    extension, command = found
    program = Path(extension["source"]) / command["run"]
    if not os.access(program, os.X_OK):
        raise ValueError(f"拡張 {extension['name']} のコマンドを実行できません（実行権限がありません）: {program}")
    os.environ["AGENTRUN_ROOT"] = str(root_dir)
    os.environ["AGENTRUN_LAUNCHER"] = str(launcher)
    os.execv(str(program), [str(program), *args])
    return 1  # not reached


def with_lifecycle() -> tuple[list[dict], list[str]]:
    """The registered extensions that have a lifecycle command, and a message for each registered
    one that cannot be used now (agentrun stop-all and resume-all say so)."""
    found, errors = [], []
    for folder in read_registry():
        try:
            extension = load_manifest(folder)
        except ValueError as error:
            errors.append(str(error))
            continue
        if extension.get("lifecycle"):
            found.append(extension)
    return found, errors


def run_lifecycle(extension: dict, action: str, args, root_dir, launcher, echo=None, timeout=None):
    """Run the extension's lifecycle command with ACTION and ARGS on this machine, as a child
    (agentrun goes on afterwards), with AGENTRUN_ROOT and AGENTRUN_LAUNCHER set as for a command
    and no input. Returns (exit code, what it printed on stdout). echo: called with each line of
    its output as it comes (stop and resume tell the person what they do); its stderr goes to
    ours. subprocess.TimeoutExpired when it takes longer than LIFECYCLE_TIMEOUT[ACTION]."""
    words = list(extension.get("lifecycle") or [])
    if not words:
        raise ValueError(f"拡張 {extension.get('name')} には lifecycle がありません")
    argv = [str(Path(extension["source"]) / words[0]), *words[1:], action, *map(str, args)]
    env = dict(os.environ, AGENTRUN_ROOT=str(root_dir), AGENTRUN_LAUNCHER=str(launcher))
    limit = timeout if timeout is not None else LIFECYCLE_TIMEOUT.get(action, 60)
    process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, env=env,
                               cwd=str(extension["source"]), universal_newlines=True, encoding="utf-8",
                               errors="replace")
    expired = threading.Event()

    def kill():
        expired.set()
        try:
            process.kill()
        except OSError:
            pass

    timer = threading.Timer(limit, kill)
    timer.daemon = True
    timer.start()
    lines = []
    try:
        for line in process.stdout:
            lines.append(line)
            if echo is not None:
                echo(line.rstrip("\n"))
        process.wait()
    finally:
        timer.cancel()
        process.stdout.close()
        if process.poll() is None:
            process.kill()
            process.wait()
    if expired.is_set():
        raise subprocess.TimeoutExpired(argv, limit, output="".join(lines))
    return process.returncode, "".join(lines)


def main(argv) -> int:
    if not argv:
        raise ValueError("使い方: agentrun extension list | add FOLDER | remove NAME")
    action, rest = argv[0], argv[1:]
    if action == "list" and not rest:
        return show()
    if action == "add" and len(rest) == 1:
        return add(rest[0])
    if action == "remove" and len(rest) == 1:
        return remove(rest[0])
    if action == "names" and not rest:  # for the wizard
        for extension in registered(warn=False):
            print(extension["name"])
        return 0
    if action == "commands" and not rest:  # for the wizard and the launcher: NAME<TAB>DESCRIPTION
        for extension in registered(warn=False):
            for command in extension["commands"]:
                print(f"{command['name']}\t{command['description'] or extension['description']}")
        return 0
    if action == "has-command" and len(rest) == 1:
        return 0 if find_command(rest[0]) else 1
    if action == "run" and len(rest) >= 3:  # ROOT_DIR LAUNCHER NAME ARGS...
        return run_command(rest[2], rest[3:], Path(rest[0]), Path(rest[1]))
    # Internal: the launcher's view of one run (RUN/extensions.json), or of the registry (dry-run).
    if action == "apply" and len(rest) == 3:
        apply(Path(rest[0]), rest[1], Path(rest[2]))
        return 0
    if action == "launch" and len(rest) == 2:  # path, binds and env of one run in one call
        extensions = snapshot(rest[0])
        print("path\t" + path(extensions))
        for line in binds(extensions):
            print("bind\t" + line)
        for line in environment(extensions, rest[1]):
            print("env\t" + line)
        return 0
    if action in ("binds", "env", "path") and rest:
        extensions = snapshot(rest[0]) if rest[0] != "-" else registered(warn=False)
        if action == "binds":
            print("\n".join(binds(extensions)))
        elif action == "env":
            print("\n".join(environment(extensions, rest[1] if len(rest) > 1 else "batch")))
        else:
            print(path(extensions))
        return 0
    raise ValueError("使い方: agentrun extension list | add FOLDER | remove NAME")


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, ValueError) as error:
        print(f"extension: {error}", file=sys.stderr)
        sys.exit(2)
