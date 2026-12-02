#!/usr/bin/env python3
"""Conversations started with the CLIs directly on this machine, continued through agentrun and kept in step.

A conversation someone had with claude, codex or agy outside agentrun lives in the host's own
home (~/.claude, ~/.codex, ~/.gemini). agentrun never mounts those folders into a container:
they sit next to the CLIs' credentials. Instead:

- import: the conversation's files are copied into a run's session store (.agent-runs/.sessions/
  KEY/), the same place agentrun keeps its own conversations, with the working directory recorded
  in them changed from the repository's host path to /workspace (where the container has it).
  The run is an ordinary resumable run, made for this (RUN_ID contains "import-").
- before each launch (sync-in): if the host copy moved on and the agentrun copy did not, the host
  copy is taken again, so the session continues from the latest state.
- after each session (sync-out): if the agentrun copy moved on and the host copy did not, it is
  written back, with /workspace changed back to the host path: `claude --resume` (or codex resume,
  agy --conversation) on the host continues where the session ended.
- if both moved on, nothing is overwritten: the agentrun copy goes on as a branch of its own and
  the person is told (host-link.json records it).

The link lives in the session store's host-link.json: the agent, the conversation ID, the files
and a digest of each side at the last sync. Standard library only, Python 3.9+.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

import safe_files
import sessions

LINK = "host-link.json"
WORKSPACE = "/workspace"
AGENTS = ("claude", "codex", "antigravity")
AGY = ".gemini/antigravity-cli"


def home() -> Path:
    return Path.home()


def claude_folder(repo: Path) -> str:
    """How Claude Code names a project's folder under ~/.claude/projects."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(repo))


def collect(source: Path, is_dir: bool, root: Path | None) -> dict | None:
    """{relative name: (bytes, mtime)} of a part (a file is under ""), or None when it is missing.

    root is the session store when source lies in it: the store's folders are the CLIs' homes in
    the container, so nothing there is read through a link (a link fails the sync), and links
    inside a folder part are left out on both sides."""
    if root is not None and not safe_files.no_links(source.parent, root):
        raise safe_files.UnsafePath(f"{source} の途中にシンボリックリンクがあるので、同期しません")
    if source.is_symlink():
        if root is not None:
            raise safe_files.UnsafePath(f"{source} がシンボリックリンクなので、同期しません")
        source = source.resolve()
    if not source.exists():
        return None
    def one(path: Path) -> tuple:
        data = safe_files.read(path, root) if root is not None else path.read_bytes()
        return data, path.lstat().st_mtime
    if not is_dir:
        return {"": one(source)}
    files = {}
    for folder, folders, names in os.walk(source, followlinks=False):
        folders[:] = sorted(name for name in folders if not os.path.islink(os.path.join(folder, name)))
        for name in sorted(names):
            path = Path(folder) / name
            if path.is_symlink() or not path.is_file():
                continue
            files[str(path.relative_to(source))] = one(path)
    return files


def digest(paths: list, root: Path | None = None) -> str:
    """One digest over the parts (names and contents); missing parts count too."""
    total = hashlib.sha256()
    for path in sorted(paths, key=str):
        path = Path(path)
        try:
            files = collect(path, path.is_dir() and not path.is_symlink(), root)
        except (OSError, ValueError):
            files = {"<unreadable>": (b"", 0)}
        total.update(path.name.encode() + b"\0")
        for name, (data, _) in sorted((files or {"<missing>": (b"", 0)}).items()):
            total.update(name.encode("utf-8", "surrogateescape") + b"\0" + hashlib.sha256(data).digest())
    return total.hexdigest()


# ---------------------------------------------------------------------------
# What a conversation consists of, on the host and in the store
# ---------------------------------------------------------------------------

def claude_parts(repo: Path, ident: str, base: Path) -> list:
    """(relative path in a home, is it a folder) for one Claude Code conversation under base."""
    folder = claude_folder(repo) if base == home() else "-workspace"
    # The transcript, its subagents' transcripts and the file history, whether there yet or not.
    return [(f".claude/projects/{folder}/{ident}.jsonl", False), (f".claude/projects/{folder}/{ident}", True),
            (f".claude/file-history/{ident}", True)]


def codex_threads(repo: Path) -> list:
    """Codex's own index of conversations (~/.codex/state_*.sqlite): those started in repo."""
    found = []
    for database in sorted((home() / ".codex").glob("state_*.sqlite")) + sorted((home() / ".codex/sqlite").glob("state_*.sqlite")):
        try:
            connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=5)
            rows = connection.execute("select id, rollout_path, cwd, updated_at, title from threads where archived = 0").fetchall()
            connection.close()
        except sqlite3.Error:
            continue
        for ident, rollout, cwd, updated, title in rows:
            if cwd == str(repo) or cwd.startswith(str(repo) + "/"):
                found.append({"id": ident, "path": Path(rollout), "updated": updated or 0, "title": title or ""})
    return found


def codex_rollout(repo: Path, ident: str) -> Path | None:
    for thread in codex_threads(repo):
        if thread["id"] == ident and thread["path"].is_file():
            return thread["path"]
    matches = sorted((home() / ".codex/sessions").glob(f"**/rollout-*{ident}.jsonl"))
    return matches[-1] if matches else None


def agy_parts(ident: str, base: Path) -> list:
    # The steps database (with its write-ahead log while agy holds it), the transcript and artifacts.
    return [(f"{AGY}/conversations/{ident}.db", False), (f"{AGY}/conversations/{ident}.db-wal", False),
            (f"{AGY}/conversations/{ident}.db-shm", False), (f"{AGY}/brain/{ident}", True),
            (f"{AGY}/annotations/{ident}.pbtxt", False), (f"{AGY}/implicit/{ident}", True)]


# ---------------------------------------------------------------------------
# Listing the host's conversations in a repository
# ---------------------------------------------------------------------------

def first_words(text: str) -> str:
    return " ".join(str(text).split())[:70]


def claude_conversations(repo: Path) -> list:
    found = []
    for path in sorted((home() / ".claude/projects" / claude_folder(repo)).glob("*.jsonl")):
        ident = path.stem
        if not sessions.NATIVE_ID.fullmatch(ident):
            continue
        said = [m for m in sessions.messages(path, "claude") if m["role"] == "user"]
        if not said:
            continue  # nothing anyone asked (a session opened and left)
        found.append({"agent": "claude", "id": ident, "updated": path.stat().st_mtime, "title": first_words(said[0]["text"])})
    return found


def codex_conversations(repo: Path) -> list:
    found = []
    for thread in codex_threads(repo):
        if not thread["path"].is_file() or not sessions.NATIVE_ID.fullmatch(thread["id"]):
            continue
        said = [m for m in sessions.messages(thread["path"], "codex") if m["role"] == "user"]
        title = thread["title"] or (said[0]["text"] if said else "")
        found.append({"agent": "codex", "id": thread["id"], "updated": thread["path"].stat().st_mtime,
                      "title": first_words(title)})
    return found


def workspace_uris(text: str) -> list:
    """agy's workspace_uris: a JSON list of file:// URIs (percent-encoded)."""
    from urllib.parse import unquote

    try:
        values = json.loads(text or "[]")
    except ValueError:
        values = re.findall(r"file://[^\s\",\]]+", text or "")
    return [unquote(value) for value in values if isinstance(value, str) and value.startswith("file://")]


def agy_conversations(repo: Path) -> list:
    database = home() / AGY / "conversation_summaries.db"
    found = []
    if not database.is_file():
        return found
    try:
        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=5)
        rows = connection.execute("select conversation_id, title, preview, workspace_uris, nesting_depth "
                                  "from conversation_summaries").fetchall()
        connection.close()
    except sqlite3.Error:
        return found
    wanted = ("file://" + str(repo)).rstrip("/")
    for ident, title, preview, workspaces, depth in rows:
        if depth or not ident or not sessions.NATIVE_ID.fullmatch(ident):
            continue
        uris = [uri.rstrip("/") for uri in workspace_uris(workspaces)]
        if not any(uri == wanted or uri.startswith(wanted + "/") for uri in uris):
            continue
        conversation = home() / AGY / "conversations" / f"{ident}.db"
        if not conversation.is_file():
            continue
        found.append({"agent": "antigravity", "id": ident, "updated": conversation.stat().st_mtime,
                      "title": first_words(title or preview or "")})
    return found


def conversations(repo: Path, agents=AGENTS) -> list:
    repo = Path(repo).resolve()
    found = []
    for agent, lister in (("claude", claude_conversations), ("codex", codex_conversations),
                          ("antigravity", agy_conversations)):
        if agent in agents:
            found.extend(lister(repo))
    return sorted(found, key=lambda item: item["updated"], reverse=True)


# ---------------------------------------------------------------------------
# Copying between the host and a store
# ---------------------------------------------------------------------------

def rewrite_cwd(data: bytes, old: str, new: str) -> bytes:
    """A JSON Lines file's recorded working directory (cwd fields) changed from old to new."""
    pattern = re.compile(rb'("cwd"\s*:\s*)' + re.escape(json.dumps(old).encode()))
    return pattern.sub(lambda match: match.group(1) + json.dumps(new).encode(), data)


def remove(target: Path, root: Path | None) -> None:
    if root is not None and not safe_files.no_links(target.parent, root):
        raise safe_files.UnsafePath(f"{target} の途中にシンボリックリンクがあるので、同期しません")
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.is_dir():
        shutil.rmtree(target)


def write_file(path: Path, data: bytes, mtime: float, root: Path | None) -> None:
    if root is not None:
        safe_files.write(path, data, root)
    else:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        temporary.write_bytes(data)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    os.utime(path, (mtime, mtime), follow_symlinks=False)


def copy_part(source: Path, target: Path, is_dir: bool, old: str, new: str, store: Path, to_store: bool) -> None:
    """Make target a copy of source (with the working directory changed); a missing source removes target.
    The side in the store is read and written without following links."""
    files = collect(source, is_dir, None if to_store else store)
    root = store if to_store else None
    remove(target, root)
    for name, (data, mtime) in (files or {}).items():
        path = target / name if name else target
        if path.suffix == ".jsonl":
            data = rewrite_cwd(data, old, new)
        write_file(path, data, mtime, root)


def mapping(link: dict, store: Path) -> list:
    """(host path, store path, is folder) for each part of the linked conversation."""
    return [(Path(item["host"]), store / item["store"], item["dir"]) for item in link["parts"]]


def host_paths(link: dict) -> list:
    return [Path(item["host"]) for item in link["parts"]]


def store_paths(link: dict, store: Path) -> list:
    return [store / item["store"] for item in link["parts"]]


def parts_for(agent: str, repo: Path, ident: str) -> list:
    """[{host, store, dir}] for a conversation as it is on the host now."""
    if agent == "claude":
        if not (home() / ".claude/projects" / claude_folder(repo) / f"{ident}.jsonl").is_file():
            raise ValueError(f"claude の会話 {ident} が見つかりません")
        host = claude_parts(repo, ident, home())
        return [{"host": str(home() / rel), "store": rel.replace(f"/{claude_folder(repo)}/", "/-workspace/", 1),
                 "dir": is_dir} for rel, is_dir in host]
    if agent == "codex":
        rollout = codex_rollout(repo, ident)
        if rollout is None:
            raise ValueError(f"codex の会話 {ident} が見つかりません")
        relative = rollout.relative_to(home() / ".codex/sessions")
        return [{"host": str(rollout), "store": f".codex/sessions/{relative}", "dir": False}]
    if agent == "antigravity":
        if not (home() / AGY / "conversations" / f"{ident}.db").is_file():
            raise ValueError(f"agy の会話 {ident} が見つかりません")
        return [{"host": str(home() / rel), "store": rel, "dir": is_dir} for rel, is_dir in agy_parts(ident, home())]
    raise ValueError(f"知らないエージェントです: {agent}")


HOST_FOLDERS = (".claude/projects", ".claude/file-history", ".codex/sessions", AGY)


def valid_link(value) -> bool:
    """The parts stay where a conversation of that agent lives: in the host's CLI folders and,
    in the store, under the same names (never .., never an absolute path)."""
    if not isinstance(value, dict) or value.get("agent") not in AGENTS or not isinstance(value.get("parts"), list):
        return False
    if not isinstance(value.get("id"), str) or not sessions.NATIVE_ID.fullmatch(value["id"]):
        return False
    for item in value["parts"]:
        if not isinstance(item, dict) or not isinstance(item.get("host"), str) or not isinstance(item.get("store"), str):
            return False
        host, rel = Path(item["host"]), Path(item["store"])
        if rel.is_absolute() or ".." in rel.parts or not rel.parts or ".." in host.parts:
            return False
        if not any(host.is_relative_to(home() / folder) for folder in HOST_FOLDERS):
            return False
        if not any(rel.is_relative_to(folder) for folder in HOST_FOLDERS):
            return False
    return True


def read_link(store: Path) -> dict | None:
    try:
        value = json.loads(safe_files.read_text(store / LINK, store, limit=1 << 20))
    except (OSError, ValueError):
        return None
    return value if valid_link(value) else None


def write_link(store: Path, link: dict) -> None:
    safe_files.write(store / LINK, json.dumps(link, ensure_ascii=False, indent=1) + "\n", store)


def take_from_host(link: dict, store: Path) -> None:
    for host, target, is_dir in mapping(link, store):
        copy_part(host, target, is_dir, link["repo"], WORKSPACE, store, to_store=True)


def give_to_host(link: dict, store: Path) -> None:
    for host, source, is_dir in mapping(link, store):
        copy_part(source, host, is_dir, WORKSPACE, link["repo"], store, to_store=False)


def mark(link: dict, store: Path) -> None:
    link.update(host_digest=digest(host_paths(link)), store_digest=digest(store_paths(link, store), store),
                synced_at=time.time())


# ---------------------------------------------------------------------------
# The three steps
# ---------------------------------------------------------------------------

def linked_runs(runs_dir: Path, agent: str, ident: str) -> list:
    """Runs whose session store is linked to this host conversation, newest first."""
    found = []
    for run in sessions.runs(runs_dir):
        try:
            data = sessions.manifest(run)
        except (OSError, ValueError):
            continue
        link = read_link(sessions.state_dir(run, data))
        if link and link["agent"] == agent and link["id"] == ident:
            found.append((data.get("created_at", 0), run))
    return [run for _, run in sorted(found, reverse=True)]


def import_conversation(repo: Path, runs_dir: Path, agent: str, ident: str) -> Path:
    """The run to resume for this host conversation: the latest linked one, or a new imported one."""
    repo = Path(repo).resolve()
    if agent not in AGENTS or not sessions.NATIVE_ID.fullmatch(ident):
        raise ValueError("エージェントか会話 ID が不正です")
    # Runs of one conversation share one store, so the newest linked run speaks for all of them.
    # A copy that went its own way (both sides moved on) stays as it is, and the host's
    # conversation is taken again as a new run that is in step with the host.
    existing = linked_runs(runs_dir, agent, ident)
    if existing:
        outcome = sync_in(existing[0])
        if outcome not in ("conflict", "branched"):
            report(existing[0], outcome)
            return existing[0]
        print(f"agentrun 側の写し（{existing[0].name}）はホストと別に進んだので、そのまま残し、"
              "ホストの会話を新しく取り込みます。", file=sys.stderr)
    parts = parts_for(agent, repo, ident)
    runs_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    run = runs_dir / f"{stamp}_import-assist_{agent}"
    number = 1
    while run.exists():
        number += 1
        run = runs_dir / f"{stamp}_import-assist_{agent}_{number}"
    run.mkdir()
    for sub in ("live", "artifacts"):
        (run / sub).mkdir()
    sessions.init(run, agent, str(repo), "assist")
    data = sessions.manifest(run)
    data.update(native_id=ident, native_cli=agent, imported_from="host")
    sessions.save(run, data)
    shutil.rmtree(run / "home", ignore_errors=True)  # never launched: not a running session
    store = sessions.state_dir(run, data)
    link = {"version": 1, "agent": agent, "id": ident, "repo": str(repo), "parts": parts,
            "imported_at": time.time(), "branched": False}
    take_from_host(link, store)
    mark(link, store)
    write_link(store, link)
    write_launch_settings(run, repo)
    (run / "live/status.json").write_text(json.dumps({"status": "success", "imported": True}) + "\n")
    (run / "artifacts/run_title.txt").write_text("imported host conversation\n")
    (run / "capsule.yaml").write_text(f"run_id: {run.name}\nmode: assist\nagent: {agent}\nrepo: {repo}\n"
                                      "imported_from: host\n")
    return run


def write_launch_settings(run: Path, repo: Path) -> None:
    """launch.json as a fresh launch from this checkout would have it: the repository, the default
    secrets file and the GitHub broker when they are set up, everything else at its default."""
    checkout = Path(__file__).resolve().parents[2]
    secrets_file = checkout / "secrets/.env"
    gh_env = checkout / "secrets/gh.env"
    try:
        has_token = any(line.split("=", 1)[0].strip() == "GH_TOKEN" and line.split("=", 1)[1].strip()
                        for line in gh_env.read_text().splitlines() if "=" in line)
    except OSError:
        has_token = False
    data = {"version": 1,
            "options": {"repo": str(repo), "mem": "", "cpus": "", "time": "", "partition": "", "gpus": "0", "goal": ""},
            "binds": [], "allow_fuse": False,
            "secrets_file": str(secrets_file.resolve()) if secrets_file.is_file() else "",
            "gh_env_file": str(gh_env.resolve()) if has_token else "", "review_env": {}}
    temporary = run / ".launch.json.tmp"
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    os.chmod(temporary, 0o600)
    os.replace(temporary, run / "launch.json")


def store_of(run: Path) -> Path:
    data = sessions.manifest(run)
    return sessions.state_dir(run, data)


def sync_in(run: Path) -> str:
    """Before a launch: take the host's newer copy when only the host moved on. Returns what happened."""
    store = store_of(run)
    link = read_link(store)
    if not link:
        return "unlinked"
    if link.get("branched"):
        return "branched"
    host_now, store_now = digest(host_paths(link)), digest(store_paths(link, store), store)
    host_moved, store_moved = host_now != link["host_digest"], store_now != link["store_digest"]
    if host_moved and store_moved:
        link["branched"] = True
        write_link(store, link)
        return "conflict"
    if host_moved:
        take_from_host(link, store)
        mark(link, store)
        write_link(store, link)
        return "updated"
    return "current"


def sync_out(run: Path) -> str:
    """After a session: write the agentrun copy back when only it moved on. Returns what happened."""
    store = store_of(run)
    link = read_link(store)
    if not link:
        return "unlinked"
    if link.get("branched"):
        return "branched"
    host_now, store_now = digest(host_paths(link)), digest(store_paths(link, store), store)
    if store_now == link["store_digest"]:
        return "unchanged"
    if host_now != link["host_digest"]:
        link["branched"] = True
        write_link(store, link)
        return "conflict"
    give_to_host(link, store)
    mark(link, store)
    write_link(store, link)
    return "written"


MESSAGES = {
    "updated": "ホストで進んだ会話を取り込みました（ホストの {agent} で続けた分）。",
    "conflict": "ホストと agentrun の両方でこの会話が進んでいたので、上書きはしません。agentrun ではここから別の続きとして進み、"
                "ホストには書き戻しません（ホストの会話はそのまま残っています）。",
    "branched": "この会話は、以前ホストと分かれたので、ホストとは同期しません。",
    "written": "会話をホストに書き戻しました。ホストの {agent} でも続きから再開できます（会話 ID: {id}）。",
}


def report(run: Path, outcome: str) -> None:
    text = MESSAGES.get(outcome)
    if text:
        link = read_link(store_of(run)) or {}
        print(text.format(agent=link.get("agent", ""), id=link.get("id", "")), file=sys.stderr)


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)
    p = sub.add_parser("list")
    p.add_argument("repo", type=Path)
    p.add_argument("--agent", choices=AGENTS)
    p = sub.add_parser("import")
    p.add_argument("repo", type=Path)
    p.add_argument("runs_dir", type=Path)
    p.add_argument("id")
    p.add_argument("--agent", choices=AGENTS)
    for name in ("sync-in", "sync-out", "linked"):
        sub.add_parser(name).add_argument("run", type=Path)
    options = parser.parse_args(argv)
    if options.action == "list":
        found = conversations(options.repo, [options.agent] if options.agent else AGENTS)
        for item in found:
            when = datetime.fromtimestamp(item["updated"]).strftime("%Y-%m-%d %H:%M")
            print(f"{item['id']}\t{item['agent']}\t{when}\t{item['title']}")
        return 0
    if options.action == "import":
        found = [item for item in conversations(options.repo, [options.agent] if options.agent else AGENTS)
                 if item["id"] == options.id or item["id"].startswith(options.id)]
        if not found:
            raise ValueError(f"このリポジトリでホストの CLI が使った会話に {options.id} はありません（agentrun resume --host で一覧）")
        if len({item["id"] for item in found}) > 1:
            raise ValueError(f"{options.id} に当てはまる会話が複数あります。もっと長く指定してください")
        print(import_conversation(options.repo, options.runs_dir, found[0]["agent"], found[0]["id"]))
        return 0
    run = options.run.resolve()
    if options.action == "linked":
        return 0 if read_link(store_of(run)) else 1
    outcome = sync_in(run) if options.action == "sync-in" else sync_out(run)
    report(run, outcome)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, ValueError, KeyError) as error:
        print(f"host: {error}", file=sys.stderr)
        sys.exit(2)
