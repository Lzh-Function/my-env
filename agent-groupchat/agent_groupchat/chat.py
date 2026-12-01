"""A group's folder: its settings, the chat record, the user's lines waiting to be read, and state.

The folder is in agentrun's shared folder (overseer/groups/<time>/), which the login node and the
compute nodes see at one path: the input pane on the login node and the moderator on a compute
node talk only through these files. Standard library only, Python 3.9+.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from datetime import datetime
from pathlib import Path

AGENTS = ("claude", "codex", "antigravity")
NAMES = {"user": "ユーザー", "claude": "claude", "codex": "codex", "antigravity": "antigravity", "moderator": "司会"}
KINDS = ("say", "pass", "conclusion", "note")
HEARTBEAT = "moderator.alive"
HEARTBEAT_FRESH = 60  # seconds: a moderator that wrote its heartbeat this recently is running


def write_json(path: Path, value) -> None:
    temporary = path.with_name(f".tmp-{os.getpid()}-{path.name}")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


class Group:
    def __init__(self, folder: Path):
        self.folder = Path(folder)

    # Layout ----------------------------------------------------------------------------

    @property
    def name(self) -> str:
        return self.folder.name

    @property
    def record(self) -> Path:
        return self.folder / "chat.jsonl"

    @property
    def said(self) -> Path:
        return self.folder / "said"

    @property
    def windows(self) -> Path:
        return self.folder / "windows"

    def run_file(self, agent: str) -> Path:
        return self.folder / "members" / f"{agent}.run"

    @classmethod
    def create(cls, parent: Path, members: list[str], lead: str, rounds: int) -> "Group":
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        folder = parent / stamp
        number = 1
        while folder.exists():
            number += 1
            folder = parent / f"{stamp}-{number}"
        folder.mkdir(mode=0o700)
        group = cls(folder)
        for sub in ("said", "members", "windows"):
            (folder / sub).mkdir(mode=0o700)
        write_json(folder / "group.json", {"version": 1, "members": members, "created_at": time.time()})
        group.save_state({"lead": lead, "rounds": rounds, "seen": {}, "absent": [], "active": False})
        group.record.touch()
        return group

    def exists(self) -> bool:
        return (self.folder / "group.json").is_file()

    # Settings and state -------------------------------------------------------------------

    def settings(self) -> dict:
        value = read_json(self.folder / "group.json")
        if not isinstance(value, dict) or not isinstance(value.get("members"), list):
            raise ValueError(f"{self.folder} はグループチャットのフォルダではありません（group.json がありません）")
        return value

    def update_settings(self, **changes) -> None:
        value = self.settings()
        value.update(changes)
        write_json(self.folder / "group.json", value)

    @property
    def members(self) -> list[str]:
        return list(self.settings()["members"])

    def state(self) -> dict:
        value = read_json(self.folder / "state.json", {}) or {}
        value.setdefault("seen", {})
        value.setdefault("absent", [])
        value.setdefault("active", False)
        return value

    def save_state(self, value: dict) -> None:
        write_json(self.folder / "state.json", value)

    def member_run(self, agent: str) -> Path | None:
        try:
            text = self.run_file(agent).read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None
        return Path(text) if text else None

    # The chat record ----------------------------------------------------------------------

    def entries(self) -> list[dict]:
        found = []
        try:
            lines = self.record.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # a line cut short by a crash
            if isinstance(entry, dict) and isinstance(entry.get("n"), int):
                found.append(entry)
        return found

    def append(self, who: str, kind: str, text: str) -> dict:
        """Add one entry (only the moderator writes the record)."""
        if kind not in KINDS:
            raise ValueError(f"unknown entry kind {kind!r}")
        entries = self.entries()
        entry = {"n": (entries[-1]["n"] + 1) if entries else 1, "at": time.time(), "who": who, "kind": kind,
                 "text": text}
        with self.record.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    # The user's lines (written by the input pane, taken by the moderator) -------------------

    def say(self, text: str) -> None:
        self.said.mkdir(exist_ok=True, mode=0o700)
        ident = datetime.now().strftime("%Y%m%dT%H%M%S%f") + "-" + secrets.token_hex(3)
        write_json(self.said / f"{ident}.json", {"text": text, "at": time.time()})

    def take_said(self) -> list[str]:
        lines = []
        try:
            paths = sorted(p for p in self.said.iterdir() if p.suffix == ".json" and not p.name.startswith("."))
        except FileNotFoundError:
            return []
        for path in paths:
            value = read_json(path, {})
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            if isinstance(value, dict) and isinstance(value.get("text"), str) and value["text"].strip():
                lines.append(value["text"])
        return lines

    # Is a moderator running? -------------------------------------------------------------

    def beat(self) -> None:
        (self.folder / HEARTBEAT).write_text(str(time.time()))

    def moderated(self) -> bool:
        try:
            return time.time() - float((self.folder / HEARTBEAT).read_text()) < HEARTBEAT_FRESH
        except (OSError, ValueError):
            return False

    def stop_beating(self) -> None:
        try:
            (self.folder / HEARTBEAT).unlink()
        except FileNotFoundError:
            pass


def groups_in(parent: Path) -> list[Group]:
    try:
        return sorted((Group(p) for p in parent.iterdir() if (p / "group.json").is_file()), key=lambda g: g.name)
    except FileNotFoundError:
        return []
