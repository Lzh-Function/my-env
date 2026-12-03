#!/usr/bin/env python3
"""The overseer session: one agent session that reads what every project's sessions did.

Three parts live here.

- The shared folder (`agentrun shared`): a folder that parent and the compute nodes see at the
  same path. agentrun keeps the list of projects there (projects/*.json, one per .agent-runs
  folder, added at each launch) and the overseer's own workspace (overseer/). Nothing else
  moves: each project's runs and conversation stores stay in its own .agent-runs folder, which
  the compute nodes already see. Without the setting, launches behave exactly as before.
- The reader service (`serve`): started next to the overseer session on the compute node,
  outside its container. It answers the in-container `agentrun-sessions` command over a Unix
  socket and reads, when asked, the original records: each run's session log, its batch report
  and the CLI's own conversation files. Nothing is copied ahead of time and no hook does any
  work per turn. The overseer never sees run folders (they hold credential copies); the
  service returns text only, from files inside the run or its conversation store, read without
  following symbolic links (the agents can write both).
- The data functions both use.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import signal
import socketserver
import sqlite3
import sys
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import inbox
import safe_files
import sessions
from common_util import live, registered_runs, replace_text
from history_export import (antigravity_transcript, claude_transcript, codex_transcript, history_root,
                            native_paths, open_transcript, session_log)
from history_index import GOAL, INTERACTIVE_PROMPT, RUN_TIME, log_time, one_line, spoken, subagent_parent
from obsidian_note import zone

CONFIG_NAME = "shared.json"
PROJECTS = "projects"
WORKSPACE = "overseer"
MARKER = "overseer.json"
SOCKET_NAME = "sessions.sock"
REPLY_LIMIT = 400_000
QUOTE_MIN = 8  # characters of the user's words a send must quote
SENT_LOG = "sent_messages.jsonl"  # in the overseer run's live/: what it sent
SENT_LOG_LIMIT = 4 * 1024 * 1024  # bytes read from its end (the overseer's agent can write live/)
MESSAGE_ID = re.compile(r"[0-9A-Za-z][0-9A-Za-z_-]{0,127}")  # inbox.put's IDs: a time and a random part
REPLY_CHARS = 1500
WAIT_LIMIT = 600
TURN_LIMIT = 6_000
FILE_LIMIT = 200_000


# ---------------------------------------------------------------------------
# The shared folder setting
# ---------------------------------------------------------------------------

def config_file() -> Path:
    configured = os.environ.get("AGENTRUN_SHARED_FILE")
    return Path(configured).expanduser() if configured else Path.home() / ".agentrun" / CONFIG_NAME


def shared_dir() -> Path | None:
    """The shared folder: AGENTRUN_SHARED_DIR, else the saved setting, else None (not set up)."""
    configured = os.environ.get("AGENTRUN_SHARED_DIR")
    if configured is None:
        try:
            value = json.loads(config_file().read_text(encoding="utf-8"))
            configured = value.get("dir") if isinstance(value, dict) else None
        except (OSError, ValueError, UnicodeError):
            configured = None
    if not configured or not isinstance(configured, str):
        return None
    return Path(configured).expanduser()


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    replace_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                 path.with_name(f".{path.name}.{os.getpid()}.tmp"), 0o600)


def project_file(shared: Path, runs_dir: Path) -> Path:
    key = hashlib.sha256(str(runs_dir).encode("utf-8")).hexdigest()[:16]
    return shared / PROJECTS / f"{key}.json"


def workspace(shared: Path) -> Path:
    return shared / WORKSPACE


def add_project(shared: Path, runs_dir: Path) -> bool:
    """Record a .agent-runs folder in the shared list; False when it is already there or is the overseer's."""
    runs_dir = runs_dir.resolve()
    if runs_dir == (workspace(shared) / ".agent-runs").resolve():
        return False
    path = project_file(shared, runs_dir)
    if path.is_file():
        return False
    write_json(path, {"runs": str(runs_dir), "added": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    return True


def known_runs_dirs() -> list[Path]:
    """.agent-runs folders this machine already knows: archived conversations and running sessions."""
    found = []
    database = history_root() / "index.sqlite3"
    if database.is_file():
        try:
            db = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=30)
            try:
                found += [Path(row[0]) for row in db.execute("SELECT DISTINCT run_parent FROM conversations")]
            finally:
                db.close()
        except sqlite3.Error:
            pass
    found += [run.parent for run in registered_runs()]
    unique = {}
    for path in found:
        if path.is_dir():
            unique.setdefault(path.resolve(), None)
    return list(unique)


def seed(shared: Path) -> int:
    return sum(add_project(shared, path) for path in known_runs_dirs())


def shared_command(words: list[str]) -> int:
    action = words[0] if words else "show"
    if action == "show" and len(words) <= 1:
        shared = shared_dir()
        if shared is None:
            print("共有フォルダは設定されていません（agentrun shared set DIR で設定します）。")
            return 0
        source = "環境変数 AGENTRUN_SHARED_DIR" if os.environ.get("AGENTRUN_SHARED_DIR") is not None else str(config_file())
        print(f"共有フォルダ: {shared}（{source}）")
        print(f"  プロジェクトの一覧: {len(list((shared / PROJECTS).glob('*.json')))} 件（{shared / PROJECTS}）")
        print(f"  監督セッションの作業フォルダ: {workspace(shared)}")
        if not shared.is_dir():
            print("  注意: このフォルダはまだありません。")
        return 0
    if action == "get" and len(words) == 1:
        shared = shared_dir()
        if shared is not None:
            print(shared)
        return 0
    if action == "set" and len(words) == 2:
        target = Path(words[1]).expanduser()
        if not target.is_absolute():
            target = Path.cwd() / target
        target = Path(os.path.abspath(target))
        if target.exists() and not target.is_dir():
            print(f"フォルダではありません: {target}", file=sys.stderr)
            return 2
        target.mkdir(parents=True, exist_ok=True, mode=0o700)
        (target / PROJECTS).mkdir(exist_ok=True, mode=0o700)
        write_json(config_file(), {"dir": str(target)})
        print(f"共有フォルダを設定しました: {target}")
        print("  parent と計算ノードの両方から、同じパスで見える場所にしてください。")
        added = seed(target)
        print(f"  この parent で使ったプロジェクトを {added} 件、一覧に入れました。これからの起動は自動で入ります。")
        if os.environ.get("AGENTRUN_SHARED_DIR") is not None:
            print("  注意: 環境変数 AGENTRUN_SHARED_DIR が設定されているので、そちらが優先されます。")
        return 0
    if action == "unset" and len(words) == 1:
        config_file().unlink(missing_ok=True)
        print("共有フォルダの設定を外しました（フォルダの中身はそのままです）。")
        return 0
    if action == "scan" and len(words) == 1:
        shared = shared_dir()
        if shared is None:
            print("共有フォルダが設定されていません（agentrun shared set DIR）。", file=sys.stderr)
            return 2
        print(f"{seed(shared)} 件のプロジェクトを一覧に足しました。")
        return 0
    if action == "add" and len(words) == 2:
        shared = shared_dir()
        if shared is None:
            print("共有フォルダが設定されていません（agentrun shared set DIR）。", file=sys.stderr)
            return 2
        folder = Path(words[1]).expanduser().resolve()
        runs_dir = folder if folder.name == ".agent-runs" else folder / ".agent-runs"
        if not runs_dir.is_dir():
            print(f".agent-runs がありません: {runs_dir}", file=sys.stderr)
            return 2
        print("一覧に入れました。" if add_project(shared, runs_dir) else "既に一覧にあります。")
        return 0
    print("使い方: agentrun shared [show|get|set DIR|unset|scan|add DIR]", file=sys.stderr)
    return 2


def register(run_dir: Path) -> int:
    """At each launch: add the run's .agent-runs folder to the shared list. Quiet when not set up."""
    shared = shared_dir()
    if shared is None:
        return 0
    try:
        if not shared.is_dir():
            print(f"警告: 共有フォルダ {shared} が見つからないので、このプロジェクトを監督セッションの一覧に入れられません。",
                  file=sys.stderr)
            return 0
        add_project(shared, run_dir.resolve().parent)
    except OSError as error:
        print(f"警告: 共有フォルダ {shared} に書き込めないので、このプロジェクトを監督セッションの一覧に入れられません"
              f"（{error.strerror or error}）。", file=sys.stderr)
    return 0


def prepare() -> int:
    """Create the overseer's workspace and print its path; fails when the shared folder is not set."""
    shared = shared_dir()
    if shared is None:
        print("監督セッションには共有フォルダが必要です。agentrun shared set DIR で設定してください"
              "（parent と計算ノードから同じパスで見えるフォルダ）。", file=sys.stderr)
        return 2
    if not shared.is_dir():
        print(f"共有フォルダがありません: {shared}", file=sys.stderr)
        return 2
    folder = workspace(shared)
    folder.mkdir(exist_ok=True, mode=0o700)
    notes = folder / "notes"
    notes.mkdir(exist_ok=True, mode=0o700)
    readme = folder / "README.md"
    if not readme.exists():
        readme.write_text("# 監督セッションの作業フォルダ\n\n"
                          "agentrun overseer で起動する監督セッションの作業場所です。"
                          "notes/ には監督セッションが自分用のメモ（週ごとのまとめなど）を書きます。\n",
                          encoding="utf-8")
    print(folder)
    return 0


def write_marker(run_dir: Path) -> int:
    shared = shared_dir()
    if shared is None:
        print("共有フォルダが設定されていません。", file=sys.stderr)
        return 2
    value = {"version": 1, "shared": str(shared)}
    group = os.environ.get("AGENTRUN_GROUP")
    if group:
        value["group"] = group  # a member of a group chat (agent-groupchat): it may not send messages
    write_json(run_dir / MARKER, value)
    return 0


def marker(run_dir: Path) -> dict | None:
    try:
        value = json.loads((run_dir / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    return value if isinstance(value, dict) and isinstance(value.get("shared"), str) else None


# ---------------------------------------------------------------------------
# Times
# ---------------------------------------------------------------------------

def now() -> datetime:
    return datetime.now(zone())


def parse_when(text: str | None, end: bool = False) -> datetime | None:
    """today, yesterday, week, 7d, 12h, 2026-11-23 or 2026-11-23 14:00, in AGENTRUN_TIMEZONE.

    A bare date as an end means the end of that day.
    """
    if not text:
        return None
    text = text.strip().lower()
    current = now()
    midnight = current.replace(hour=0, minute=0, second=0, microsecond=0)
    if text == "now":
        return current
    if text == "today":
        return midnight + timedelta(days=1) if end else midnight
    if text == "yesterday":
        return midnight if end else midnight - timedelta(days=1)
    if text in ("week", "this-week"):
        return midnight - timedelta(days=midnight.weekday())
    if text == "last-week":
        return midnight - timedelta(days=midnight.weekday() + (0 if end else 7))
    relative = re.fullmatch(r"(\d+)\s*([dhm])", text)
    if relative:
        amount, unit = int(relative.group(1)), relative.group(2)
        return current - {"d": timedelta(days=amount), "h": timedelta(hours=amount), "m": timedelta(minutes=amount)}[unit]
    for pattern, whole_day in (("%Y-%m-%d", True), ("%Y-%m-%d %H:%M", False), ("%Y-%m-%dT%H:%M", False)):
        try:
            value = datetime.strptime(text, pattern).replace(tzinfo=zone())
        except ValueError:
            continue
        return value + timedelta(days=1) if (whole_day and end) else value
    raise ValueError(f"unknown time: {text!r} (use today, yesterday, week, last-week, 7d, 12h, "
                     "2026-11-23 or '2026-11-23 14:00')")


def local(moment: datetime | None) -> str:
    return moment.astimezone(zone()).strftime("%Y-%m-%d %H:%M") if moment else "?"


def stamp_time(stamp: str) -> datetime | None:
    try:
        value = datetime.fromisoformat(stamp.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def within_window(moment: datetime | None, since: datetime | None, until: datetime | None) -> bool:
    if moment is None:
        return since is None and until is None
    return (since is None or moment >= since) and (until is None or moment < until)


# ---------------------------------------------------------------------------
# Reading the records of runs
# ---------------------------------------------------------------------------

def safe_file(path: Path, root: Path) -> Path | None:
    """The file when it is a regular file under root with no symbolic link on the way below root
    (the file itself included): agents can plant links in their run folders and session stores."""
    try:
        if not safe_files.no_links(path, root) or not path.is_file():
            return None
    except OSError:
        return None
    return path


def read_text(path: Path, root: Path, limit: int = FILE_LIMIT) -> str:
    """The text of a file under root, read without following links ("" when it cannot be)."""
    try:
        raw = safe_files.read(path, root, limit)
    except (OSError, ValueError):
        return ""
    text = raw[:limit].decode("utf-8", errors="replace")
    return text + ("\n…(truncated)\n" if len(raw) > limit else "")


def once(method):
    """Remember a Run method's result: a Run lives for one request, and its files are read once."""
    name = "_" + method.__name__

    def cached(self):
        if name not in self.__dict__:
            self.__dict__[name] = method(self)
        return self.__dict__[name]
    cached.__name__, cached.__doc__ = method.__name__, method.__doc__
    return cached


class Run:
    def __init__(self, path: Path, data: dict):
        self.path, self.data = path, data
        self.name = path.name
        self.agent, self.repo, self.mode = data["agent"], data["repo"], data["mode"]
        self.project = Path(self.repo).name or self.repo

    @property
    def store(self) -> Path:
        return sessions.state_dir(self.path, self.data)

    def store_is_safe(self) -> bool:
        """The conversation store is .sessions/KEY next to the run, and neither step is a symbolic link
        (the folder of runs itself may be one the person made)."""
        sessions_dir = self.path.parent / ".sessions"
        return not sessions_dir.is_symlink() and not self.store.is_symlink() and self.store.is_dir()

    @once
    def started(self) -> datetime | None:
        created = self.data.get("created_at")
        if isinstance(created, (int, float)):
            return datetime.fromtimestamp(created, timezone.utc)
        match = RUN_TIME.match(self.name)
        if match:
            return datetime(*map(int, match.groups()), tzinfo=zone())
        return None

    @once
    def updated(self) -> datetime | None:
        times = []
        for folder in ("live", "artifacts"):
            directory = self.path / folder
            if not safe_files.no_links(directory, self.path):
                continue
            try:
                times += [entry.stat().st_mtime for entry in directory.iterdir() if entry.is_file() and not entry.is_symlink()]
            except OSError:
                pass
        return datetime.fromtimestamp(max(times), timezone.utc) if times else self.started()

    def running(self) -> bool:
        return live(self.path)

    @once
    def interactive(self) -> bool:
        return "_resume-" in self.name or INTERACTIVE_PROMPT in read_text(self.path / "prompt.txt", self.path)

    @once
    def title(self) -> str:
        lines = read_text(self.path / "artifacts/run_title.txt", self.path, 2000).strip().splitlines()
        return lines[0].strip() if lines else ""

    @once
    def goal(self) -> str:
        if self.interactive():
            return ""
        found = GOAL.search(read_text(self.path / "prompt.txt", self.path))
        return " ".join(found.group(1).split()) if found else ""

    @once
    def log(self) -> list[dict]:
        return session_log(self.path)  # read without following links

    def report(self) -> str:
        return read_text(self.path / "artifacts/report.md", self.path)


def all_runs(shared: Path, skip: Path | None = None) -> list[Run]:
    found = []
    for entry in sorted((shared / PROJECTS).glob("*.json")):
        try:
            runs_dir = Path(json.loads(entry.read_text(encoding="utf-8"))["runs"])
        except (OSError, ValueError, KeyError, TypeError, UnicodeError):
            continue
        if skip is not None and runs_dir.resolve() == skip.resolve():
            continue
        try:
            paths = sessions.runs(runs_dir)
        except OSError:
            continue  # a project folder that cannot be read now (permissions, a stale NFS handle)
        for path in paths:
            try:
                found.append(Run(path, sessions.manifest(path)))
            except (ValueError, OSError):
                continue  # not a run (or one from before session.json)
    return found


def find(runs: list[Run], name: str) -> Run:
    project, _, run = name.rpartition("/")
    matches = [r for r in runs if r.name == run and (not project or r.project == project)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ValueError(f"no run named {name!r}; see `agentrun-sessions list`")
    raise ValueError(f"{name!r} is in several projects; write PROJECT/RUN: "
                     + ", ".join(f"{r.project}/{r.name}" for r in matches))


# ---------------------------------------------------------------------------
# Conversations, converted when asked (cached by file size and time)
# ---------------------------------------------------------------------------

# Bounded: the service shares the session step's memory with the agent.
_CACHE: OrderedDict = OrderedDict()
_CACHE_LOCK = threading.Lock()
CACHE_CHARS = 50_000_000  # converted text kept across requests (about 100-200 MB at most)


def transcript_files(run: Run) -> list[tuple[Path, str]]:
    store = run.store
    if not run.store_is_safe():
        return []
    return [(path, run.agent) for path in native_paths(store, run.agent) if safe_file(path, store)]


def entries_size(entries: list) -> int:
    return sum(len(entry[3]) for entry in entries)


def converted(run: Run, path: Path) -> tuple[dict, list]:
    """(metadata, entries) of one transcript: its messages and tool calls as history_export reads
    them, ("turn", role, time, text) and ("tool", name, time, arguments), oldest first.

    Taken straight from the records, never parsed back from the archive's Markdown: a message
    may hold any heading or tag, and a tool output may look like a message."""
    stat = path.lstat()
    key = (str(path), stat.st_size, stat.st_mtime_ns)
    with _CACHE_LOCK:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return _CACHE[key]
    warnings: set = set()
    entries: list = []
    if run.agent == "codex":
        metadata, _ = codex_transcript(path, warnings, entries, root=run.store)
    elif run.agent == "antigravity":
        metadata, _ = antigravity_transcript(path, warnings, entries, root=run.store)
    else:
        metadata, _ = claude_transcript(path, run.path, run.store, warnings, entries)
    metadata["file"] = str(path.relative_to(run.store))
    with _CACHE_LOCK:
        for old in [k for k in _CACHE if k[0] == key[0]]:
            del _CACHE[old]
        _CACHE[key] = (metadata, entries)
        total = sum(entries_size(value) for _, value in _CACHE.values())
        while len(_CACHE) > 1 and total > CACHE_CHARS:
            _, (_, value) = _CACHE.popitem(last=False)
            total -= entries_size(value)
    return metadata, entries


def turns(run: Run, tools: bool) -> list[tuple[datetime | None, str, str]]:
    """(time, role, text) of the conversation the person had with this run's agent, oldest first.

    Subagents are left out. Turns that agentrun or a hook sent (the start prompt, tags) are
    left out of the user side. With tools, each tool call becomes a short "tool" entry.
    """
    found = []
    for path, provider in transcript_files(run):
        try:
            metadata, entries = converted(run, path)
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            found.append((None, "note", f"could not read {path.name}: {error}"))
            continue
        if subagent_parent(provider, metadata) is not None:
            continue
        for kind, role, stamp, text in entries:
            if kind == "tool":
                if tools:
                    found.append((stamp_time(stamp), "tool", f"{role.strip()} {one_line(text, 300)}"))
                continue
            if not text:
                continue
            if role == "User" and text.startswith(inbox.PREFIXES):
                role = "Message"  # typed in by the terminal relay: an inbox message, not the person
            elif role == "User" and not spoken(text):
                continue
            found.append((stamp_time(stamp), role, text))
    never = datetime.max.replace(tzinfo=timezone.utc)
    return sorted(found, key=lambda item: item[0] or never)


# ---------------------------------------------------------------------------
# The requests the in-container command makes
# ---------------------------------------------------------------------------

def describe_run(run: Run) -> str:
    log = run.log()
    head = (f"{run.project}/{run.name}  {'running' if run.running() else 'ended'}  "
            f"{'interactive' if run.interactive() else 'batch'} {run.agent} {run.mode}  "
            f"started {local(run.started())}  last activity {local(run.updated())}")
    lines = [head, f"    repo: {run.repo}"]
    if run.title():
        lines.append(f"    title: {one_line(run.title(), 120)}")
    if run.goal():
        lines.append(f"    goal: {one_line(run.goal(), 200)}")
    if log:
        lines.append(f"    session log: {len(log)} lines; last: {log[-1]['time'] or '?'} {one_line(log[-1]['text'], 160)}")
    if safe_file(run.path / "artifacts/report.md", run.path):
        lines.append("    report: yes (agentrun-sessions report)")
    if run.data.get("parent_run_id"):
        lines.append(f"    resumed from: {run.data['parent_run_id']}")
    return "\n".join(lines)


def active_in(run: Run, since: datetime | None, until: datetime | None) -> bool:
    if since is None and until is None:
        return True
    start, end = run.started(), run.updated()
    if start and until and start >= until:
        return False
    if end and since and end < since:
        return any(within_window(log_time(line["time"]), since, until) for line in run.log())
    return True


def filtered(runs: list[Run], project: str | None) -> list[Run]:
    if not project:
        return runs
    needle = project.lower()
    return [run for run in runs if needle in run.project.lower() or needle in run.repo.lower()]


def request_list(runs: list[Run], args: dict) -> str:
    since = None if args.get("all") else parse_when(args.get("since") or "7d")
    until = parse_when(args.get("until"), end=True)
    chosen = [run for run in filtered(runs, args.get("project")) if active_in(run, since, until)]
    chosen.sort(key=lambda run: (run.project, run.started() or datetime.min.replace(tzinfo=timezone.utc)))
    window = "all time" if since is None and until is None else f"{local(since) if since else '…'} – {local(until) if until else 'now'}"
    if not chosen:
        return f"No sessions with activity in {window}."
    projects = sorted({run.project for run in chosen})
    header = f"{len(chosen)} sessions in {len(projects)} projects with activity in {window} (times {zone()}):"
    return header + "\n\n" + "\n\n".join(describe_run(run) for run in chosen)


def request_log(runs: list[Run], args: dict) -> str:
    since = parse_when(args.get("since") or "7d")
    until = parse_when(args.get("until"), end=True)
    names = args.get("runs") or []
    chosen = [find(runs, name) for name in names] if names else filtered(runs, args.get("project"))
    blocks = []
    for run in sorted(chosen, key=lambda r: (r.project, r.started() or datetime.min.replace(tzinfo=timezone.utc))):
        lines = [line for line in run.log() if within_window(log_time(line["time"]), since, until)]
        if not lines:
            continue
        kind = "interactive" if run.interactive() else "batch"
        title = f" — {one_line(run.title(), 80)}" if run.title() else ""
        blocks.append(f"## {run.project}/{run.name} ({kind} {run.agent}){title}\n"
                      + "\n".join(f"- {line['time'] or '?'} {sessions.safe_text(line['text'])}" for line in lines))
    window = f"{local(since) if since else '…'} – {local(until) if until else 'now'}"
    if not blocks:
        return f"No session log lines in {window}."
    return f"Session log lines in {window} (times {zone()}):\n\n" + "\n\n".join(blocks)


def request_read(runs: list[Run], args: dict) -> str:
    run = find(runs, str(args.get("run", "")))
    since, until = parse_when(args.get("since")), parse_when(args.get("until"), end=True)
    last = int(args.get("last") or 30)
    every = [t for t in turns(run, bool(args.get("tools"))) if within_window(t[0], since, until) or t[1] == "note"]
    shown = every[-last:] if last > 0 else every
    head = (f"# {run.project}/{run.name} ({run.agent}, {'interactive' if run.interactive() else 'batch'}, "
            f"{'running' if run.running() else 'ended'})\n"
            f"Showing {len(shown)} of {len(every)} entries"
            + (f" in {local(since) if since else '…'} – {local(until) if until else 'now'}" if since or until else "")
            + f" (times {zone()}). Use --last N, --since or --until for other parts.\n")
    if run.data.get("session_key") != run.name:
        head += "This run resumed an earlier conversation; the entries include the earlier runs' turns.\n"
    body = []
    for moment, role, text in shown:
        if len(text) > TURN_LIMIT:
            text = text[:TURN_LIMIT] + f"\n…({len(text) - TURN_LIMIT} more characters)"
        body.append(f"[{local(moment)}] {role}:\n{sessions.safe_text(text)}" if role != "tool"
                    else f"[{local(moment)}] tool: {text}")
    return head + "\n" + "\n\n".join(body)


def request_report(runs: list[Run], args: dict) -> str:
    run = find(runs, str(args.get("run", "")))
    report = run.report()
    if not report.strip():
        return f"{run.project}/{run.name} has no report (artifacts/report.md). Interactive sessions write one only when asked."
    title = f"Title: {run.title()}\n" if run.title() else ""
    return f"# Report of {run.project}/{run.name}\n{title}\n{report}"


def squeeze(text: str) -> str:
    return " ".join(text.split())


def last_request(own: Path | None) -> str:
    """What the person last typed in the overseer session itself (its own conversation record)."""
    if own is None:
        raise ValueError("this service does not know its own session; ask the user to send with `agentrun send`")
    try:
        run = Run(own, sessions.manifest(own))
    except (OSError, ValueError) as error:
        raise ValueError(f"cannot read this session's record ({error}); ask the user to send with `agentrun send`")
    said = [text for _, role, text in turns(run, False) if role == "User"]
    if not said:
        raise ValueError("this session's record has no request from the user yet; "
                         "ask the user to send with `agentrun send`")
    return said[-1]


def check_quote(quote: str, request: str) -> None:
    # Compared without any whitespace: Japanese has none between words, and line breaks differ.
    quote, request = "".join(quote.split()), "".join(request.split())
    if len(quote) < min(QUOTE_MIN, len(request)):
        raise ValueError(f"--quote must copy at least {QUOTE_MIN} characters of the user's last message "
                         "(all of it when it is shorter)")
    if quote not in request:
        raise ValueError("--quote is not in the user's last message. Send messages only when the user asked "
                         "for it, and copy their words exactly into --quote.")


def sent_log(own: Path | None) -> Path | None:
    return own / "live" / SENT_LOG if own is not None else None


def in_group(own: Path | None, group: str | None = None) -> bool:
    """Whether this overseer is a member of a group chat. The service reads that once, when it starts
    (before the session's container, so the agent cannot have changed overseer.json yet), and
    passes it as `group`; None reads the run's mark now (the one-off `ask`)."""
    if group is not None:
        return bool(group)
    return own is not None and bool((marker(own) or {}).get("group"))


def request_send(runs: list[Run], args: dict, own: Path | None, group: str | None = None) -> str:
    if in_group(own, group):
        raise ValueError("this session is a member of a group chat, which does not send messages; "
                         "tell the user to send it with `agentrun send` or from a plain overseer session")
    text = str(args.get("text") or "")
    check_quote(str(args.get("quote") or ""), last_request(own))
    if args.get("all") or args.get("project"):
        chosen = [run for run in filtered(runs, args.get("project")) if run.running()]
        if not chosen:
            raise ValueError("no running session" + (f" in project {args['project']!r}" if args.get("project") else ""))
    else:
        names = args.get("runs") or []
        if not names:
            raise ValueError("name the sessions (RUN or PROJECT/RUN), or use --all or --project")
        chosen = []
        for name in names:
            run = find(runs, str(name))
            if not run.running():
                raise ValueError(f"{run.project}/{run.name} has ended; messages reach running sessions only")
            chosen.append(run)
    lines = []
    for run in chosen:
        label = f"{run.project}/{run.name}"
        try:
            message = inbox.put(run.path / "live", "overseer", text, request=squeeze(str(args["quote"])),
                                **{"from": own.name if own else "overseer"})
        except (inbox.InboxError, OSError) as error:
            lines.append(f"not sent: {label}: {error}")
            continue
        record = {"id": message["id"], "run": str(run.path), "label": label, "text": message["text"],
                  "sent_at": message["created_at"]}
        log = sent_log(own)
        if log is not None:
            try:  # live/ is the overseer agent's to write: never through a link it left there
                safe_files.append(log, json.dumps(record, ensure_ascii=False) + "\n", own)
            except (OSError, ValueError) as error:
                lines.append(f"sent: {label} ({message['id']}), but it could not be recorded for "
                             f"`agentrun-sessions sent`: {error}")
                continue
        lines.append(f"sent: {label} ({message['id']}, {'interactive' if run.interactive() else 'batch'})")
    lines.append("It reaches a working agent at its next tool call or stop, and an idle interactive session once "
                 "its user has not typed for a minute. Check with `agentrun-sessions sent` (--wait to collect replies).")
    return "\n".join(lines)


def reply_after(run: Run, since: float, limit: int | None = REPLY_CHARS) -> str:
    """What the agent said after a message reached it: its texts since then (the log line's "." left out)."""
    after = datetime.fromtimestamp(since - 2, timezone.utc)
    texts = [text for moment, role, text in turns(run, False)
             if role == "Assistant" and moment is not None and moment >= after and text.strip() != "."]
    text = "\n\n".join(texts)
    return text if limit is None or len(text) <= limit else "…" + text[-limit:]


REPLY_GRACE = 15.0  # a CLI may write its last words to its record a little after the Stop hook ran


class TurnFailed(Exception):
    """The agent's turn ended on an error (Claude's StopFailure hook): no reply is coming."""

    def __init__(self, error: str):
        super().__init__(error)
        self.error = error


def wait_reply(run_path: Path, ident: str, timeout: float, limit: int | None = None, poll: float = 2.0,
               on_wait=None) -> str:
    """Wait until the message `ident` reached the run's agent and the agent ended a turn after it;
    return what it said since (all of it unless `limit`). TimeoutError when `timeout` seconds pass
    first; ValueError when the message is gone or the session ended before replying; TurnFailed
    when the turn ended on an error. `on_wait` is called between checks (whatever it raises ends
    the wait)."""
    run_path = Path(run_path)
    folder = run_path / "live"
    deadline = time.monotonic() + timeout
    replied_at = None
    while True:
        message = inbox.state(folder, ident)
        if message is None:
            raise ValueError(f"message {ident} is not in {run_path.name}'s inbox")
        delivered = message.get("delivered_at")
        if isinstance(delivered, (int, float)):
            failed, error, stopped_before = inbox.failed_mark(folder)
            # A failure after the turn had already stopped once (Claude's Stop hook asks for one more
            # step, the session log line, and that request may hit the limit) leaves the reply in
            # place: it is read below. Only a turn that failed before any stop has no reply.
            if failed > delivered and not stopped_before > delivered:
                raise TurnFailed(error)
        if isinstance(delivered, (int, float)) and inbox.stopped_at(folder) > delivered:
            replied_at = replied_at or time.monotonic()
            text = reply_after(Run(run_path, sessions.manifest(run_path)), delivered, limit)
            if text or time.monotonic() - replied_at >= REPLY_GRACE:
                return text
        elif not live(run_path):
            raise ValueError(f"{run_path.name} ended before it replied")
        if time.monotonic() >= deadline:
            raise TimeoutError(ident)
        if on_wait is not None:
            on_wait()
        time.sleep(max(0.05, min(poll, deadline - time.monotonic())))


def activity(run_path: Path) -> float:
    """When the run's agent last wrote to its conversation record (0.0 when none is found): a CLI
    at work writes its messages and tool calls there as it goes."""
    run_path = Path(run_path)
    try:
        run = Run(run_path, sessions.manifest(run_path))
        paths = transcript_files(run)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return 0.0
    latest = 0.0
    for path, _provider in paths:
        try:
            latest = max(latest, path.stat().st_mtime)
        except OSError:
            continue
    return latest


RATE_TAIL = 512 * 1024  # bytes read from the end of a Codex record when looking for its rate limits


def rate_limits(run_path: Path) -> dict | None:
    """Codex's last reported use of its plan's limits, from its own record (the token_count events
    carry them): {"primary": {"used_percent", "window_minutes", "resets_at"}, "secondary": ...,
    "at": when it was reported}. None when the run is not Codex's or no record has them (the format
    is Codex's own and may change: a reader that finds none says so and goes on)."""
    run_path = Path(run_path)
    try:
        run = Run(run_path, sessions.manifest(run_path))
        if run.agent != "codex":
            return None
        paths = [path for path, _provider in transcript_files(run)]
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    paths.sort(key=lambda path: path.stat().st_mtime if path.exists() else 0.0, reverse=True)
    for path in paths:
        try:
            with open_transcript(path, run.store) as stream:
                binary = stream.buffer
                size = binary.seek(0, os.SEEK_END)
                binary.seek(max(0, size - RATE_TAIL))
                lines = binary.read(RATE_TAIL).decode("utf-8", errors="replace").splitlines()
        except (OSError, ValueError):
            continue
        for line in reversed(lines):
            if '"rate_limits"' not in line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            found = limits_of(record)
            if found is not None:
                return found
    return None


def finite(value, low: float, high: float) -> float | None:
    """A JSON number from a record the agent can write, when it is finite and within [low, high]."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except (OverflowError, ValueError):
        return None
    return value if math.isfinite(value) and low <= value <= high else None


def limits_of(record) -> dict | None:
    payload = record.get("payload") if isinstance(record, dict) else None
    limits = payload.get("rate_limits") if isinstance(payload, dict) else None
    if not isinstance(limits, dict):
        return None
    try:
        at = datetime.fromisoformat(str(record.get("timestamp", ""))[:40].replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        at = None
    at = finite(at, 1, 1e10) if at is not None else None
    found = {"at": at}
    for window in ("primary", "secondary"):
        value = limits.get(window)
        used = finite(value.get("used_percent"), 0, 1000) if isinstance(value, dict) else None
        if used is None:
            continue
        resets = finite(value.get("resets_at"), 1, 1e10)
        if resets is None and at is not None:
            seconds = finite(value.get("resets_in_seconds"), 0, 1e8)
            resets = at + seconds if seconds is not None else None
        minutes = value.get("window_minutes")
        found[window] = {"used_percent": used,
                         "window_minutes": minutes if isinstance(minutes, int) and not isinstance(minutes, bool)
                         and 0 < minutes < 10 ** 7 else None,
                         "resets_at": resets}
    return found if ("primary" in found or "secondary" in found) else None


def sent_records(own: Path | None) -> list[dict]:
    """The lines of the sent log that have the shape request_send writes; others are skipped."""
    log = sent_log(own)
    if log is None:
        return []
    try:
        with open_transcript(log, own) as stream:  # a regular file, no link on the way
            binary = stream.buffer
            size = binary.seek(0, os.SEEK_END)
            binary.seek(max(0, size - SENT_LOG_LIMIT))
            raw = binary.read(SENT_LOG_LIMIT)
    except (OSError, ValueError):
        return []
    lines = raw.decode("utf-8", errors="replace").splitlines()
    if size > SENT_LOG_LIMIT:
        lines = lines[1:]  # the newest records; the first line may be cut
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if (isinstance(record, dict) and isinstance(record.get("id"), str) and MESSAGE_ID.fullmatch(record["id"])
                and isinstance(record.get("run"), str) and isinstance(record.get("label"), str)
                and isinstance(record.get("text"), str) and isinstance(record.get("sent_at"), (int, float))
                and not isinstance(record.get("sent_at"), bool)):
            records.append(record)
    return records


def sent_run(runs: list[Run], recorded: str) -> Run | None:
    """The listed run a sent record names: the run at that path, or the same run renamed when it
    ended (the clean-up moves RUN to RUN_<title> in the same folder; its session.json keeps
    run_id RUN). None when no listed run, or more than one, matches."""
    for run in runs:
        if str(run.path) == recorded:
            return run
    path = Path(recorded)
    renamed = [run for run in runs if run.path.parent == path.parent and run.data.get("run_id") == path.name
               and run.name.startswith(path.name + "_")]
    return renamed[0] if len(renamed) == 1 else None


def sent_states(own: Path | None, last: int, runs: list[Run] | None = None) -> list[dict]:
    """The state of the last messages this overseer sent.

    The log is in the overseer's own live/, which its agent can write, so a record counts only
    when it names one of the runs the service lists (`runs`, from the projects in the shared
    folder; sent_run also finds a run renamed when it ended): a record cannot make the service
    read a folder of the agent's choosing. A record that names no listed run is still shown,
    marked unlisted, from its own fields."""
    listed = runs if runs is not None else []
    states = []
    for record in sent_records(own)[-last:]:
        run = sent_run(listed, record["run"])
        if run is None:
            # Shown from the record alone: nothing is read from the path it names.
            states.append(dict(record, unlisted=True))
            continue
        run_path = run.path
        message = inbox.state(run_path / "live", record["id"]) or {}
        state = dict(record)
        if isinstance(message.get("delivered_at"), (int, float)):
            state["delivered_at"], state["via"] = message["delivered_at"], message.get("via")
            if inbox.stopped_at(run_path / "live") > message["delivered_at"]:
                try:
                    state["reply"] = reply_after(run, message["delivered_at"])
                except (OSError, ValueError) as error:
                    state["reply"] = f"(could not read the conversation: {error})"
        elif not message:
            state["missing"] = True
        elif not live(run_path):
            state["ended"] = True
        states.append(state)
    return states


def request_sent(runs: list[Run], args: dict, own: Path | None) -> str:
    last = max(1, min(int(args.get("last") or 10), 100))
    wait = max(0.0, min(float(args.get("wait") or 0), WAIT_LIMIT))
    deadline = time.monotonic() + wait
    while True:
        states = sent_states(own, last, runs)
        open_ = [s for s in states if "reply" not in s and not s.get("ended") and not s.get("missing")
                 and not s.get("unlisted")]
        if not open_ or time.monotonic() >= deadline:
            break
        time.sleep(min(5.0, max(0.1, deadline - time.monotonic())))
    if not states:
        return "No messages sent from this session yet."
    blocks = []
    for state in states:
        head = f"{state['label']}  {state['id']}  sent {local(datetime.fromtimestamp(state['sent_at'], timezone.utc))}"
        if "delivered_at" in state:
            where = {"terminal": "typed into the idle session", "hook-stop": "at the end of a reply",
                     "hook-midturn": "during work"}.get(state.get("via"), state.get("via"))
            status = f"delivered {local(datetime.fromtimestamp(state['delivered_at'], timezone.utc))} ({where})"
            status += "; replied" if "reply" in state else "; the agent has not finished its reply yet"
        elif state.get("unlisted"):
            status = "the session is no longer in the shared list (it was removed, or its project is not shared now)"
        elif state.get("missing"):
            status = "not found in the session's inbox"
        elif state.get("ended"):
            status = "not delivered: the session ended"
        else:
            status = "waiting (the agent is busy in a long step, or the user is typing / was active in the last minute)"
        block = f"{head}\n    {status}\n    message: {one_line(state['text'], 200)}"
        if state.get("reply"):
            block += "\n    reply:\n" + "\n".join("      " + line for line in sessions.safe_text(state["reply"]).splitlines())
        blocks.append(block)
    return "\n\n".join(blocks)


REQUESTS = {"list": request_list, "log": request_log, "read": request_read, "report": request_report}
OWN_REQUESTS = {"send": request_send, "sent": request_sent}


def answer(shared: Path, skip: Path | None, request: dict, own: Path | None = None,
           group: str | None = None) -> dict:
    """One request of the in-container command. `group`: whether this overseer is in a group chat,
    as the service read it when it started ("" for no; None reads the run's mark now)."""
    command = request.get("command")
    handler = REQUESTS.get(command) or OWN_REQUESTS.get(command)
    if handler is None:
        return {"error": "unknown command"}
    args = request.get("args") if isinstance(request.get("args"), dict) else {}
    try:
        runs = all_runs(shared, skip)
        if command == "send":
            text = request_send(runs, args, own, group)
        elif command in OWN_REQUESTS:
            text = handler(runs, args, own)
        else:
            text = handler(runs, args)
    except ValueError as error:
        return {"error": str(error)}
    if len(text) > REPLY_LIMIT:
        text = text[:REPLY_LIMIT] + "\n…(reply truncated; narrow it with --since/--until/--last or a project)\n"
    return {"text": text}


# ---------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------

SOCKET_FOLDER = "agentrun-overseer."
STALE_AFTER = 600  # seconds: a folder that never got its socket by then belonged to a service that died


def sweep_stale(own_folder: Path) -> list[Path]:
    """Remove this user's reader-service folders in the same parent whose service is gone.

    A session step killed outright (a time limit, `scancel` of the step) gives its launch script no
    chance to remove the folder. A folder is stale when its socket refuses connections, or when it
    has had no socket for STALE_AFTER seconds (a service still starting has a young folder).
    """
    import socket

    removed = []
    try:
        candidates = [p for p in own_folder.parent.iterdir() if p.name.startswith(SOCKET_FOLDER) and p != own_folder]
    except OSError:
        return removed
    for folder in candidates:
        try:
            info = folder.lstat()
            if folder.is_symlink() or not folder.is_dir() or info.st_uid != os.getuid():
                continue
            sock = folder / SOCKET_NAME
            if sock.exists():
                probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    probe.settimeout(2)
                    probe.connect(str(sock))
                    continue  # a live service
                except (ConnectionRefusedError, FileNotFoundError):
                    pass
                except OSError:
                    continue  # cannot tell: leave it
                finally:
                    probe.close()
            elif time.time() - info.st_mtime < STALE_AFTER:
                continue
            shutil.rmtree(folder, ignore_errors=True)
            removed.append(folder)
        except OSError:
            continue
    return removed


def serve(socket_path: Path, shared: Path, skip: Path | None, own: Path | None = None,
          group: str | None = None) -> int:
    # Read now, before the session's container starts (the launch script waits for the socket):
    # a group chat member does not send, whatever its agent later does to overseer.json.
    if group is None:
        group = ((marker(own) or {}).get("group") or "") if own is not None else ""
    if socket_path.parent.name.startswith(SOCKET_FOLDER):
        for folder in sweep_stale(socket_path.parent):
            print(f"overseer reader: removed the folder of a service that is gone: {folder}", file=sys.stderr, flush=True)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            line = self.rfile.readline(1024 * 1024)
            try:
                request = json.loads(line)
                reply = answer(shared, skip, request, own, group) if isinstance(request, dict) else {"error": "bad request"}
            except ValueError:
                reply = {"error": "bad request"}
            except Exception as error:  # noqa: BLE001 - one bad request must not stop the service
                print(f"overseer reader: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
                reply = {"error": f"internal error: {type(error).__name__}"}
            self.wfile.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

    socket_path.unlink(missing_ok=True)
    server = Server(str(socket_path), Handler)
    os.chmod(socket_path, 0o600)
    parent = os.getppid()

    def watch():
        # The session's launch script started this service; when it ends, so does the service.
        while os.getppid() == parent:
            time.sleep(2)
        server.shutdown()

    threading.Thread(target=watch, daemon=True).start()

    def stop(number, _frame):
        raise SystemExit(128 + number)  # through the finally below, which removes the socket folder

    for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(number, stop)
    print(f"overseer reader: serving {shared} on {socket_path}", file=sys.stderr, flush=True)
    try:
        server.serve_forever(poll_interval=1)
    finally:
        server.server_close()
        if socket_path.parent.name.startswith("agentrun-overseer."):
            shutil.rmtree(socket_path.parent, ignore_errors=True)  # the folder the launch script made for it
        else:
            socket_path.unlink(missing_ok=True)
    return 0


def main(argv: list[str]) -> int:
    if argv and argv[0] == "shared":
        return shared_command(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("register").add_argument("run_dir", type=Path)
    sub.add_parser("prepare")
    sub.add_parser("mark").add_argument("run_dir", type=Path)
    is_overseer = sub.add_parser("is-overseer")
    is_overseer.add_argument("run_dir", type=Path)
    shared_of = sub.add_parser("shared-of")
    shared_of.add_argument("run_dir", type=Path)
    run_serve = sub.add_parser("serve")
    run_serve.add_argument("socket", type=Path)
    run_serve.add_argument("--shared", type=Path, required=True)
    run_serve.add_argument("--skip", type=Path)
    run_serve.add_argument("--self", dest="own", type=Path, help="the overseer's own run (for send)")
    run_serve.add_argument("--group", default=None,
                           help="the group chat this overseer is a member of (default: from its run's overseer.json, read at start)")
    ask = sub.add_parser("ask", help="answer one request without the service (for tests and checks)")
    ask.add_argument("command", choices=sorted(REQUESTS))
    ask.add_argument("--shared", type=Path)
    ask.add_argument("--args", default="{}")
    options = parser.parse_args(argv)
    if options.action == "register":
        return register(options.run_dir)
    if options.action == "prepare":
        return prepare()
    if options.action == "mark":
        return write_marker(options.run_dir)
    if options.action == "is-overseer":
        return 0 if marker(options.run_dir) else 1
    if options.action == "shared-of":
        value = marker(options.run_dir)
        if not value:
            return 1
        print(value["shared"])
        return 0
    if options.action == "serve":
        return serve(options.socket, options.shared, options.skip, options.own, options.group)
    shared = options.shared or shared_dir()
    if shared is None:
        print("共有フォルダが設定されていません。", file=sys.stderr)
        return 2
    reply = answer(shared, workspace(shared) / ".agent-runs", {"command": options.command, "args": json.loads(options.args)})
    if "error" in reply:
        print(reply["error"], file=sys.stderr)
        return 1
    print(reply["text"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
