"""The shared folder (`agentrun shared`): the setting, the list of projects and the overseer's workspace.

A folder that parent and the compute nodes see at the same path. agentrun keeps the list of
projects there (projects/*.json, one per .agent-runs folder, added at each launch) and the
overseer's own workspace (overseer/). Nothing else moves: each project's runs and conversation
stores stay in its own .agent-runs folder. Without the setting, launches behave exactly as before.

overseer.py is the command (`python3 overseer.py shared|register|prepare|mark ...`) and
re-exports every name here, so they are still reachable as overseer.X.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from common_util import registered_runs, replace_text
from history_export import history_root

CONFIG_NAME = "shared.json"
PROJECTS = "projects"
WORKSPACE = "overseer"
MARKER = "overseer.json"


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
    print(prepare_folder(shared))
    return 0


def prepare_folder(shared: Path) -> Path:
    """The overseer's workspace in SHARED (an existing folder), made with its notes/ and README if needed."""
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
    return folder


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
