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
  service returns text only, from files that resolve inside the run or its conversation store.
- The data functions both use.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import socketserver
import sqlite3
import sys
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import sessions
from history_export import (antigravity_logs, antigravity_transcript, claude_transcript,
                            codex_transcript, history_root, session_log)
from history_index import GOAL, spoken, subagent_parent
from obsidian_note import zone

CONFIG_NAME = "shared.json"
PROJECTS = "projects"
WORKSPACE = "overseer"
MARKER = "overseer.json"
SOCKET_NAME = "sessions.sock"
INTERACTIVE_PROMPT = "Wait for the user's first instruction."
RUN_TIME = re.compile(r"^(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})")
TURN = re.compile(r"^### (User|Assistant) · ([^\n]*)\n\n(.*?)(?=\n### |\n## |\n<details>|\Z)",
                  re.MULTILINE | re.DOTALL)
TOOL_CALL = re.compile(r"^<details>\n<summary>Tool call: ([^·<]*?) · [^·<]* · ([^<]*)</summary>\n\n(`{3,})json\n(.*?)\n\3\n",
                       re.MULTILINE | re.DOTALL)
REPLY_LIMIT = 400_000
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
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(path)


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
    registry = Path.home() / ".agentrun/active-runs"
    if registry.is_dir():
        for link in registry.iterdir():
            if link.is_symlink():
                found.append(Path(os.path.realpath(link)).parent)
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


def prepare(agent_dir: Path | None = None) -> int:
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
    write_json(run_dir / MARKER, {"version": 1, "shared": str(shared)})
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


def log_time(text: str | None) -> datetime | None:
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=zone()) if text else None
    except ValueError:
        return None


def within_window(moment: datetime | None, since: datetime | None, until: datetime | None) -> bool:
    if moment is None:
        return since is None and until is None
    return (since is None or moment >= since) and (until is None or moment < until)


# ---------------------------------------------------------------------------
# Reading the records of runs
# ---------------------------------------------------------------------------

def safe_file(path: Path, root: Path) -> Path | None:
    """The file when it is a regular file that resolves inside root (an agent may plant symlinks)."""
    try:
        resolved = path.resolve()
        if not resolved.is_relative_to(root.resolve()) or not resolved.is_file():
            return None
    except OSError:
        return None
    return resolved


def read_text(path: Path, root: Path, limit: int = FILE_LIMIT) -> str:
    found = safe_file(path, root)
    if not found:
        return ""
    try:
        with found.open("rb") as stream:
            raw = stream.read(limit + 1)
    except OSError:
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
            try:
                times += [entry.stat().st_mtime for entry in directory.iterdir() if entry.is_file() and not entry.is_symlink()]
            except OSError:
                pass
        return datetime.fromtimestamp(max(times), timezone.utc) if times else self.started()

    def running(self) -> bool:
        return (self.path / "home").is_dir() and not (self.path / "live/session_finished.txt").exists()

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
        if not safe_file(self.path / "live/session_log.md", self.path):
            return []
        return session_log(self.path)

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


def one_line(text: str, width: int) -> str:
    text = " ".join(sessions.safe_text(text).split())
    return text if len(text) <= width else text[:width - 1] + "…"


# ---------------------------------------------------------------------------
# Conversations, converted when asked (cached by file size and time)
# ---------------------------------------------------------------------------

# Bounded: the service shares the session step's memory with the agent.
_CACHE: OrderedDict = OrderedDict()
_CACHE_LOCK = threading.Lock()
CACHE_CHARS = 50_000_000  # converted text kept across requests (about 100-200 MB at most)


def transcript_files(run: Run) -> list[tuple[Path, str]]:
    store = run.store
    if run.agent == "codex":
        files = sorted({*store.glob(".codex/sessions/**/*.jsonl"), *store.glob(".codex/archived_sessions/**/*.jsonl")})
    elif run.agent == "antigravity":
        files = antigravity_logs(store)
    else:
        files = sorted(store.glob(".claude/projects/**/*.jsonl"))
    return [(path, run.agent) for path in files if safe_file(path, store)]


def converted(run: Run, path: Path) -> tuple[dict, str]:
    stat = path.stat()
    key = (str(path), stat.st_size, stat.st_mtime_ns)
    with _CACHE_LOCK:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return _CACHE[key]
    warnings: set = set()
    if run.agent == "codex":
        metadata, body = codex_transcript(path, warnings)
    elif run.agent == "antigravity":
        metadata, body = antigravity_transcript(path, warnings)
    else:
        metadata, body = claude_transcript(path, run.path, run.store, warnings)
    metadata["file"] = str(path.relative_to(run.store))
    with _CACHE_LOCK:
        for old in [k for k in _CACHE if k[0] == key[0]]:
            del _CACHE[old]
        _CACHE[key] = (metadata, body)
        total = sum(len(text) for _, text in _CACHE.values())
        while len(_CACHE) > 1 and total > CACHE_CHARS:
            _, (_, text) = _CACHE.popitem(last=False)
            total -= len(text)
    return metadata, body


def turns(run: Run, tools: bool) -> list[tuple[datetime | None, str, str]]:
    """(time, role, text) of the conversation the person had with this run's agent, oldest first.

    Subagents are left out. Turns that agentrun or a hook sent (the start prompt, tags) are
    left out of the user side. With tools, each tool call becomes a short "tool" entry.
    """
    found = []
    for path, provider in transcript_files(run):
        try:
            metadata, body = converted(run, path)
        except (OSError, ValueError) as error:
            found.append((None, "note", f"could not read {path.name}: {error}"))
            continue
        if subagent_parent(provider, metadata) is not None:
            continue
        events = [(m.start(), "turn", m) for m in TURN.finditer(body)]
        if tools:
            events += [(m.start(), "tool", m) for m in TOOL_CALL.finditer(body)]
        for _, kind, match in sorted(events, key=lambda item: item[0]):
            if kind == "tool":
                found.append((stamp_time(match.group(2)), "tool", f"{match.group(1).strip()} {one_line(match.group(4), 300)}"))
                continue
            role, text = match.group(1), match.group(3).strip()
            if role == "User" and not spoken(text):
                continue
            found.append((stamp_time(match.group(2)), role, text))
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
    if (run.path / "artifacts/report.md").is_file():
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


REQUESTS = {"list": request_list, "log": request_log, "read": request_read, "report": request_report}


def answer(shared: Path, skip: Path | None, request: dict) -> dict:
    handler = REQUESTS.get(request.get("command"))
    if handler is None:
        return {"error": "unknown command"}
    args = request.get("args") if isinstance(request.get("args"), dict) else {}
    try:
        text = handler(all_runs(shared, skip), args)
    except ValueError as error:
        return {"error": str(error)}
    if len(text) > REPLY_LIMIT:
        text = text[:REPLY_LIMIT] + "\n…(reply truncated; narrow it with --since/--until/--last or a project)\n"
    return {"text": text}


# ---------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------

def serve(socket_path: Path, shared: Path, skip: Path | None) -> int:
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            line = self.rfile.readline(1024 * 1024)
            try:
                request = json.loads(line)
                reply = answer(shared, skip, request) if isinstance(request, dict) else {"error": "bad request"}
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
        return serve(options.socket, options.shared, options.skip)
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
