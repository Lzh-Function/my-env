#!/usr/bin/env python3
"""Persist launch options and CLI config files; omit authentication files."""

import argparse
import json
import os
import re
import secrets
import shlex
import stat
import sys
from pathlib import Path

REVIEW_ENV = (
    "AGENT_REVIEW_CODEX_MODEL",
    "AGENT_REVIEW_CODEX_EFFORT",
    "AGENT_REVIEW_CLAUDE_MODEL",
    "AGENT_REVIEW_CLAUDE_EFFORT",
    "AGENT_REVIEW_ANTIGRAVITY_MODEL",
    "AGENT_REVIEW_ANTIGRAVITY_EFFORT",
    "AGENT_REVIEW_ACTIVE_TIMEOUT",
)
REMOVED_REVIEW_ENV = (
    "AGENT_REVIEW_MAX_EXCHANGES",
    "AGENT_REVIEW_REPLY_TIMEOUT",
    "AGENT_REVIEW_THREAD_TIMEOUT",
)
CONFIG = {"claude": ".claude/settings.json", "codex": ".codex/config.toml",
          "antigravity": ".gemini/antigravity-cli/settings.json"}
ROOT = Path(__file__).resolve().parents[2]
# A resume carries a JSON settings file the CLI rewrote in the session (/model, /effort,
# /permissions, /config, statusLine) over as it was, except for its guards: those come from this
# agentrun's current definitions, since the saved file was writable from the container (a hook
# removed or a deny rule dropped there must not last) and an update may have changed them.
# GUARDS: keys taken whole from the current definition (removed when it has none);
# DENY: lists that keep every current entry (the person's own additions stay).
# Codex keeps its guards outside config.toml (/etc/codex/requirements.toml, read-only), so its
# file is carried over whole.
GUARDS = {
    "claude": ("hooks", "disableAllHooks", "allowManagedHooksOnly", "isolatePeerMachines"),
    "antigravity": ("enableTerminalSandbox", "disableAllHooks"),
}
# The MCP server for delegating work (agent-delegate), registered beside cross-review in every session
# but an overseer's (overseers and group chat models do not delegate; the service refuses them too).
DELEGATE_SERVER = {"command": "/opt/agentrun/agent-delegate", "args": ["mcp"]}
DELEGATE_TOML = ('\n[mcp_servers.delegate]\ncommand = "/opt/agentrun/agent-delegate"\nargs = ["mcp"]\n'
                 'startup_timeout_sec = 120\ntool_timeout_sec = 900\n')
# A Codex config.toml that already names the delegate server, without a TOML parser (Python < 3.11 on
# the host): a [mcp_servers.delegate...] table header or a dotted mcp_servers.delegate... key.
DELEGATE_TOML_NAMED = re.compile(
    r"(?m)^[ \t]*\[?[ \t]*mcp_servers[ \t]*\.[ \t]*(?:delegate|\"delegate\"|'delegate')[ \t]*[\].=]")
# Deny rules earlier versions had and this one dropped on purpose: not carried over from a saved file.
RETIRED_DENY = {"claude": ("Bash(git push *)",)}
DENY = {"claude": ("permissions", "deny"), "antigravity": ("permissions", "deny")}
VALUE_OPTIONS = (
    "repo",
    "mem",
    "cpus",
    "time",
    "partition",
    "gpus",
    "goal",
)
# A run that joined a running job (--overlap, a hold job) took these from that job (the whole
# allocation, often a node), not from the person: a resume that replays them would ask for a
# dedicated job of that size. They are left to the profile and the resume's own options.
SHARED_JOB_OPTIONS = ("cpus", "gpus", "partition")
JOB = re.compile(r"[0-9]+")
# Old launch.json files may also hold reviewers / target-diff / target-report / agents
# from the removed review modes; args() replays only the options listed above.
MAX_SIZE = 2 * 1024 * 1024


def directory(root, parts, create=False):
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts:
            if part in (".", ".."):
                raise ValueError("設定の保存先が不正です")
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=descriptor)
                except FileExistsError:
                    pass
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
            )
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def read(path, root=None):
    parent = directory(root, path.relative_to(root).parts[:-1]) if root else None
    try:
        descriptor = os.open(
            path.name if root else path,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=parent,
        )
    finally:
        if parent is not None:
            os.close(parent)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"通常の設定ファイルではありません: {path}")
        data = stream.read(MAX_SIZE + 1)
    if len(data) > MAX_SIZE:
        raise ValueError(f"設定ファイルが大きすぎます: {path}")
    return data


def atomic(path, data, root):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    parent = directory(root, path.relative_to(root).parts[:-1], create=True)
    temporary = ".settings-" + secrets.token_hex(12)
    try:
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent
        )
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
        os.replace(temporary, path.name, src_dir_fd=parent, dst_dir_fd=parent)
    finally:
        try:
            os.unlink(temporary, dir_fd=parent)
        except FileNotFoundError:
            pass
        os.close(parent)


def manifest(run):
    data = json.loads(read(run / "session.json"))
    if not isinstance(data, dict) or data.get("agent") not in CONFIG:
        raise ValueError("セッション情報が不正です")
    return data


def absolute(path, cwd):
    value = Path(path).expanduser()
    return str((value if value.is_absolute() else cwd / value).resolve())


def bind(spec, cwd):
    parts = spec.split(":")
    if not parts[0] or len(parts) > 3:
        raise ValueError(f"bind の形式が不正です: {spec}")
    given = Path(parts[0]).expanduser()
    parts[0] = absolute(parts[0], cwd)
    if len(parts) == 1:
        # Apptainer mounts `--bind SRC` at SRC as written: keep that path (links in it unresolved)
        # as the destination, or a resume would mount it somewhere else (/data -> /gpfs/data).
        parts.append(os.path.abspath(str(given if given.is_absolute() else cwd / given)))
    if not parts[1].startswith("/") or (
        len(parts) == 3 and parts[2] not in ("ro", "rw")
    ):
        raise ValueError(f"bind の形式が不正です: {spec}")
    return ":".join(parts)


def legacy(run):
    """Read old generated shell scripts as data; never execute or source them."""
    data = manifest(run)
    cwd = Path(data.get("launcher_cwd") or run.parent.parent)
    options = {"repo": data["repo"], "gpus": "0", "partition": ""}
    result = {
        "version": 1,
        "legacy": True,
        "options": options,
        "binds": [],
        "allow_fuse": False,
        "secrets_file": "",
        "gh_env_file": "",
        "review_env": {},
    }
    script = run / "submit.sbatch"
    if script.is_file():
        names = {
            "mem": "mem",
            "cpus-per-task": "cpus",
            "time": "time",
            "partition": "partition",
        }
        for line in read(script).decode().splitlines():
            if not line.startswith("#SBATCH "):
                continue
            for word in shlex.split(line[len("#SBATCH ") :]):
                key, _, value = (word[2:] if word.startswith("--") else word).partition("=")  # 3.7: no removeprefix
                if key in names:
                    options[names[key]] = value
                elif key == "gres" and re.fullmatch(r"gpu:\d+", value):
                    options["gpus"] = value.split(":")[-1]
    script = run / "apptainer_exec.sh"
    if not script.is_file():
        return result
    lines = read(script).decode().splitlines()
    command = next(
        (line for line in reversed(lines) if line.startswith("apptainer exec")), ""
    )
    words = shlex.split(command)
    session_destinations = tuple(
        "/home/sandbox/" + relative for paths in session_mounts().values() for relative in paths
    ) + ("/reviewer-sessions",)
    # Extra mounts occur after the last persistent-session mount in generated commands.
    last_session = -1
    for index, word in enumerate(words[:-1]):
        if word == "--bind" and words[index + 1].split(":")[1:2] in [
            [p] for p in session_destinations
        ]:
            last_session = index
    for index, word in enumerate(words[:-1]):
        value = words[index + 1]
        if word == "--bind" and index > last_session >= 0:
            if value.split(":")[0] == "/dev/fuse":
                result["allow_fuse"] = True
            else:
                result["binds"].append(bind(value, cwd))
        elif word == "--env-file":
            # Apptainer's env-file option is CSV-encoded as well as shell-quoted.
            import csv

            result["secrets_file"] = absolute(next(csv.reader([value]))[0], cwd)
        elif word == "--env" and "=" in value:
            key, content = value.split("=", 1)
            if key in REVIEW_ENV:
                result["review_env"][key] = content
    for line in lines:
        if line.startswith("apptainer exec") and "gh_broker.py" in line:
            import csv

            broker = shlex.split(line)
            if "--env-file" in broker:
                result["gh_env_file"] = absolute(
                    next(csv.reader([broker[broker.index("--env-file") + 1]]))[0], cwd
                )
    prompt = run / "prompt.txt"
    if prompt.is_file():
        text = read(prompt).decode()
        if "Goal file: /runs/goal.yaml" in text and (run / "goal.yaml").is_file():
            options["goal"] = str(run / "goal.yaml")
    return result


def load(run):
    file = run / "launch.json"
    data = json.loads(read(file)) if file.is_file() else legacy(run)
    if (
        not isinstance(data, dict)
        or data.get("version") != 1
        or not isinstance(data.get("options"), dict)
        or not isinstance(data.get("binds"), list)
        or not all(isinstance(v, str) for v in data["options"].values())
        or not all(isinstance(v, str) for v in data["binds"])
        or not isinstance(data.get("secrets_file"), str)
        or not isinstance(data.get("gh_env_file"), str)
        or not isinstance(data.get("allow_fuse"), bool)
        or not isinstance(data.get("review_env"), dict)
        or any(
            k not in REVIEW_ENV + REMOVED_REVIEW_ENV or not isinstance(v, str)
            for k, v in data["review_env"].items()
        )
    ):
        raise ValueError("保存された起動設定が不正です")
    # Read legacy runs without restoring the removed review limits.
    data["review_env"] = {
        key: value for key, value in data["review_env"].items() if key in REVIEW_ENV
    }
    strings = [
        *data["options"].values(),
        *data["binds"],
        data["secrets_file"],
        data["gh_env_file"],
        *data["review_env"].values(),
    ]
    if any("\0" in value for value in strings):
        raise ValueError("設定に NUL 文字は使えません")
    if not data.get("legacy"):
        same_repo(run, data)
    return data


def same_repo(run, data):
    """launch.json and session.json name the same repository (the launcher writes both, resolved).
    What the resume confirmation shows (the wizard shows session.json) is then what is mounted;
    a run folder where they differ was edited and is not resumed from."""
    saved = data["options"].get("repo", "")
    try:
        recorded = manifest(run).get("repo", "")
    except (OSError, ValueError):
        return
    if saved and isinstance(recorded, str) and recorded and saved != recorded:
        raise ValueError(
            f"保存された起動設定（launch.json）の作業リポジトリ {saved} が、"
            f"セッション情報（session.json）の {recorded} と一致しません。run フォルダが書き換えられた"
            "可能性があるので、この設定では再開しません"
        )


def shared_job(run, data):
    """The job a run joined (overlap_job / hold_job in launch.json, else in capsule.yaml), or ""."""
    for key in ("overlap_job", "hold_job"):
        value = data.get(key)
        if isinstance(value, str) and JOB.fullmatch(value):
            return value
    try:
        text = read(run / "capsule.yaml", run).decode("utf-8", "replace")
    except (OSError, ValueError):
        return ""
    for line in text.splitlines():
        key, _, value = line.partition(":")
        if key in ("overlap_job", "hold_job") and JOB.fullmatch(value.strip()):
            return value.strip()
    return ""


def replayed_bind(spec, repo=""):
    """A saved `SRC:DEST` whose DEST is the written path of SRC through a link (`--bind /data/proj`
    with /data -> /gpfs/data) is replayed as `--bind DEST` while DEST still leads to SRC: the same
    mount, and an override `--bind /data/proj` on resume is then seen as the same destination by
    parse_run_args. A path in the repository (/workspace, the agent's to change) keeps its
    resolved source."""
    parts = spec.split(":")
    if len(parts) != 2 or parts[0] == parts[1]:
        return spec
    try:
        if not (parts[0].startswith("/") and parts[1].startswith("/")) or (repo and any(
                os.path.commonpath([path, repo]) == repo for path in (parts[0], os.path.normpath(parts[1])))):
            return spec
        if os.path.realpath(parts[1]) == parts[0] and os.path.realpath(parts[0]) == parts[0]:
            return parts[1]
    except (OSError, ValueError):
        pass
    return spec


def args(run):
    data = load(run)
    result = []
    if data.get("role") == "orchestrator":
        result.extend(["--role", "orchestrator"])
    shared = shared_job(run, data)
    for key in VALUE_OPTIONS:
        if shared and key in SHARED_JOB_OPTIONS:
            continue
        if key in data["options"]:
            value = data["options"][key]
            if key == "goal" and value and (run / "goal.yaml").is_file():
                value = str(run / "goal.yaml")
            result.extend(["--" + key, value])
    for spec in data["binds"]:
        result.extend(["--bind", replayed_bind(spec, data["options"].get("repo", ""))])
    result.append("--allow-fuse" if data["allow_fuse"] else "--no-allow-fuse")
    result.extend(
        ["--secrets-file", data["secrets_file"]]
        if data["secrets_file"]
        else ["--no-secrets"]
    )
    result.append("--gh-broker" if data["gh_env_file"] else "--no-gh-broker")
    return result


def session_mounts():
    """Every agent's persisted session directories (sessions.MOUNTS), wherever this file is loaded from."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    from sessions import MOUNTS

    return MOUNTS


def config_source(run):
    agent = manifest(run)["agent"]
    for path in (
        run / "home" / CONFIG[agent],
        run / "saved_settings" / Path(CONFIG[agent]).name,
        run / "container_config" / Path(CONFIG[agent]).name,
    ):
        if path.is_file() and not path.is_symlink():
            return path
    return None


def config_values(path, data):
    text = data.decode()
    if not text.strip():
        raise ValueError("設定ファイルが空です")
    if path.suffix == ".json":
        values = json.loads(text)
        if not isinstance(values, dict):
            raise ValueError("設定ファイルが JSON オブジェクトではありません")
        return values
    try:
        import tomllib
    except ImportError:
        # Keep the host's Python requirement unchanged; Codex validates TOML itself.
        return {}
    return tomllib.loads(text)


def capture(run):
    if not (run / "session.json").is_file():
        return
    agent = manifest(run)["agent"]
    path = run / "home" / CONFIG[agent]
    if path.is_file() and not path.is_symlink():
        data = read(path, run)
        # Old file-bind setups can leave an empty mount target in the host HOME.
        # Never replace a valid saved configuration with that placeholder.
        config_values(path, data)
        atomic(run / "saved_settings" / path.name, data, run)


def current_config(destination, agent):
    """The settings this agentrun generates for the new run (container_config, written by
    write_plan before restore), else the repository's agents/<agent>/settings.json."""
    path = destination / "container_config" / Path(CONFIG[agent]).name
    try:
        values = json.loads(read(path, destination))
    except FileNotFoundError:
        values = json.loads(read(ROOT / "agents" / agent / Path(CONFIG[agent]).name))
    if not isinstance(values, dict):
        raise ValueError(f"生成したエージェント設定が JSON オブジェクトではありません: {path}")
    return values


def with_guards(saved, current, agent):
    """The saved settings, with the guards of the current definition put back."""
    merged = dict(saved)
    for key in GUARDS[agent]:
        if key in current:
            merged[key] = current[key]
        else:
            merged.pop(key, None)
    section, name = DENY[agent]
    required = (current.get(section) or {}).get(name) or []
    own = merged.get(section)
    own = dict(own) if isinstance(own, dict) else {}
    kept = own.get(name) if isinstance(own.get(name), list) else []
    retired = RETIRED_DENY.get(agent, ())
    if required or any(item in retired for item in kept):
        own[name] = list(required) + [item for item in kept if item not in required and item not in retired]
        merged[section] = own
    return merged


def names_delegate_server(text):
    """Whether a Codex config.toml registers the delegate MCP server."""
    try:
        import tomllib
    except ImportError:
        return bool(DELEGATE_TOML_NAMED.search(text))
    servers = tomllib.loads(text).get("mcp_servers")
    return isinstance(servers, dict) and "delegate" in servers


def with_delegate_server(data, destination):
    """A saved Codex config.toml (carried over whole), with the delegate MCP server added when the new
    run's generated config has it and the saved one, from an older run, does not."""
    try:
        generated = read(destination / "container_config" / "config.toml", destination).decode()
    except FileNotFoundError:
        return data
    text = data.decode()
    if not names_delegate_server(generated) or names_delegate_server(text):
        return data
    return (text.rstrip("\n") + "\n" + DELEGATE_TOML).encode()


def restore(source, destination):
    path = config_source(source)
    if path is None:
        return
    data = read(path, source)
    try:
        values = config_values(path, data)
    except (ValueError, UnicodeError) as error:
        raise ValueError(
            "保存されたエージェント設定を読めません。--fresh-config で初期設定から再開できます"
        ) from error
    agent = manifest(source)["agent"]
    if agent in GUARDS:
        data = (json.dumps(with_guards(values, current_config(destination, agent), agent),
                           ensure_ascii=False, indent=2) + "\n").encode()
    elif agent == "codex":
        data = with_delegate_server(data, destination)
    atomic(destination / "home" / CONFIG[agent], data, destination)
    atomic(destination / "container_config" / path.name, data, destination)


def container_config(directory, agent, overseer):
    """The rest of a new run's container_config (generate_container_config): an overseer's guards,
    and the cross-review MCP server and (but for an overseer) the delegate MCP server for each agent's CLI."""
    directory = Path(directory)
    if agent == "claude" and overseer:
        # An overseer (a group chat's models are overseers) reads every project's records: it may not
        # reach other sessions through Claude's own cross-session messaging. Sending and listing are
        # denied (a resume keeps current deny rules), and a message beyond this machine asks first.
        settings = json.loads((directory / "settings.json").read_text())
        permissions = settings.setdefault("permissions", {})
        deny = permissions.setdefault("deny", [])
        deny += [name for name in ("SendMessage", "ListAgents") if name not in deny]
        settings["isolatePeerMachines"] = True
        (directory / "settings.json").write_text(json.dumps(settings, ensure_ascii=False, indent=2) + "\n")
    servers = {"cross-review": {"command": "/opt/agentrun/agent-review", "args": ["mcp"]}}
    if not overseer:
        servers["delegate"] = dict(DELEGATE_SERVER)
    (directory / "review-mcp.json").write_text(json.dumps({"mcpServers": servers}) + "\n")
    if agent == "antigravity":
        # agy reads MCP servers only from ~/.gemini/config/mcp_config.json.
        (directory / "mcp_config.json").write_text(json.dumps({"mcpServers": servers}, indent=2) + "\n")
    if agent == "codex":
        with (directory / "config.toml").open("a") as stream:
            stream.write('\n[mcp_servers.cross-review]\ncommand = "/opt/agentrun/agent-review"\nargs = ["mcp"]\nstartup_timeout_sec = 120\ntool_timeout_sec = 900\n')
            if not overseer:
                stream.write(DELEGATE_TOML)


def nul(values):
    for value in values:
        if "\0" in value:
            raise ValueError("設定に NUL 文字は使えません")
        sys.stdout.buffer.write(value.encode() + b"\0")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=("save", "args", "env", "broker", "resume", "describe", "capture", "restore"),
    )
    parser.add_argument("run", type=Path)
    parser.add_argument("destination", nargs="?", type=Path)
    for key in VALUE_OPTIONS:
        parser.add_argument("--" + key, default="")
    parser.add_argument("--bind", action="append", default=[])
    parser.add_argument("--allow-fuse", action="store_true")
    parser.add_argument("--secrets-file", default="")
    parser.add_argument("--gh-env-file", default="")
    parser.add_argument("--overlap-job", default="")
    parser.add_argument("--role", choices=("worker", "orchestrator"), default="worker")
    parser.add_argument("--hold-job", default="")
    options = parser.parse_args()
    run = options.run.resolve()
    if options.action == "save":
        cwd = Path.cwd()
        values = {key: getattr(options, key.replace("-", "_")) for key in VALUE_OPTIONS}
        for key in ("repo", "goal"):
            if values[key]:
                values[key] = absolute(values[key], cwd)
        data = {
            "version": 1,
            "options": values,
            "binds": [bind(value, cwd) for value in options.bind],
            "allow_fuse": options.allow_fuse,
            "secrets_file": options.secrets_file,
            "gh_env_file": options.gh_env_file,
            "review_env": {
                key: os.environ[key] for key in REVIEW_ENV if key in os.environ
            },
        }
        if options.role == "orchestrator":
            data["role"] = options.role
        for key in ("overlap_job", "hold_job"):
            if getattr(options, key):
                # Never replayed (the shared allocation is gone by the time a run is resumed);
                # args() then also leaves out the cpus/gpus/partition taken from that job.
                data[key] = getattr(options, key)
        atomic(
            run / "launch.json",
            (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode(),
            run,
        )
        capture(run)
    elif options.action == "args":
        nul(args(run))
    elif options.action == "env":
        nul([part for pair in load(run)["review_env"].items() for part in pair])
    elif options.action == "resume":
        # broker, args and env in one call, NUL-separated: the broker path, the number of
        # arguments, the arguments, then the saved environment as key/value pairs.
        saved, replay = load(run), args(run)
        env = [part for pair in saved["review_env"].items() for part in pair]
        nul([saved["gh_env_file"], str(len(replay))] + replay + env)
    elif options.action == "broker":
        print(load(run)["gh_env_file"])
    elif options.action == "describe":
        if load(run).get("legacy"):
            print(
                "旧形式の実行: 保存済みスクリプトから起動設定を復元（未記録の項目は既定値）"
            )
        path = config_source(run)
        print("エージェント設定: " + (str(path) if path else "現在のリポジトリの設定"))
        if path:
            try:
                values = config_values(path, read(path, run))
                for key in (
                    "model",
                    "effortLevel",
                    "model_reasoning_effort",
                    "agentMode",
                    "theme",
                    "approval_policy",
                    "sandbox_mode",
                ):
                    if key in values:
                        print(
                            "  "
                            + key
                            + ": "
                            + json.dumps(values[key], ensure_ascii=True)
                        )
            except (ValueError, UnicodeError):
                print(
                    "  設定ファイルを解析できません（--fresh-config で初期化できます）"
                )
    elif options.action == "capture":
        capture(run)
    elif options.action == "restore":
        if options.destination is None:
            parser.error("restore requires a destination")
        restore(run, options.destination.resolve())


if __name__ == "__main__":
    if sys.argv[1:2] == ["container-config"]:
        # container-config DIR AGENT OVERSEER(1/0), from generate_container_config. Outside the
        # handler below: a failure ends with Python's own message and exit status 1, as always.
        container_config(sys.argv[2], sys.argv[3], sys.argv[4] == "1")
        raise SystemExit(0)
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError) as error:
        print("run settings: " + str(error), file=sys.stderr)
        raise SystemExit(2)
