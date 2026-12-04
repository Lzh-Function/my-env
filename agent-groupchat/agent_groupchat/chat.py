"""A group's folder: its settings, the chat record, the user's lines waiting to be read, and state.

The folder is in agentrun's shared folder (groups/<time>/), which the login node and the compute
nodes see at one path: the input pane on the login node and the moderator on a compute node talk
only through these files. It is outside the overseer's workspace (overseer/, bound into every
overseer session as /workspace): the scripts the login node runs, the user's lines and the steps
`stop` cancels must not be writable from a container. Groups made by v1.0.0 are in
overseer/groups/ (LEGACY); they are read where they are and moved on resume.
Standard library only, Python 3.9+ (the moderator's side also parses on 3.7).
"""

from __future__ import annotations

import json
import os
import secrets
import sys
import time
from datetime import datetime
from pathlib import Path

AGENTS = ("claude", "codex", "antigravity")
NAMES = {"user": "ユーザー", "claude": "claude", "codex": "codex", "antigravity": "antigravity", "moderator": "司会"}
# say / pass / conclusion: a model's reply; note: the moderator's; missing: a turn with no reply (its
# reason in "text"); late: a reply that came after its turn was given up (v1.0.3).
# v1.0.4: proposal: an answer to /propose (its letter in "label"); memo: what a model wrote for the user
# only (not passed to the other models); whisper: the user's line for one model ("to").
KINDS = ("say", "pass", "conclusion", "note", "missing", "late", "proposal", "memo", "whisper")
HEARTBEAT = "moderator.alive"
HEARTBEAT_FRESH = 60  # seconds: a moderator that wrote its heartbeat this recently is running
GROUPS = "groups"  # in the shared folder
LEGACY = ("overseer", "groups")  # where v1.0.0 made groups: inside the overseer's workspace
ROUNDS_MAX = 20


def invisible(ch: str) -> bool:
    """Bidi controls, word joiners, the byte-order mark and tag characters (as agentrun's inbox: a copy,
    since this file is standard library only; tests/test_shared_helpers.py keeps the two the same)."""
    code = ord(ch)
    return (code in (0x200E, 0x200F) or 0x202A <= code <= 0x202E or 0x2060 <= code <= 0x2069
            or code == 0xFEFF or 0xE0000 <= code <= 0xE007F)


def printable(text: str) -> str:
    """What may be shown on a terminal: no control characters (an ESC sequence in a model's reply
    could redraw the screen or forge a line) and no invisible ones; lines and tabs kept."""
    text = str(text).replace("\r\n", "\n").replace("\r", "\n")
    return "".join(ch for ch in text if ch in "\n\t" or (ch >= " " and ch != "\x7f" and not 0x80 <= ord(ch) < 0xA0
                                                         and not invisible(ch)))


def create_new(path: Path, text: str, mode: int) -> None:
    """Write a file that did not exist (whatever was at the name, link or file, is removed first)."""
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(text)


def write_text(path: Path, text: str, mode: int = 0o600) -> None:
    """Write through a new temporary file (never through a link left at its name), then move it over."""
    temporary = path.with_name(f".tmp-{os.getpid()}-{path.name}")
    create_new(temporary, text, mode)
    os.replace(str(temporary), str(path))


def write_json(path: Path, value) -> None:
    write_text(path, json.dumps(value, ensure_ascii=False, indent=1) + "\n")


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except RecursionError:  # nested too deep for the parser: not a file the code wrote
        raise ValueError(f"{path} を読めません（入れ子が深すぎます）") from None


def new_group_folder(parent: Path, name: str) -> Path:
    """A new, empty group folder in PARENT (made if missing): NAME, or NAME-2, NAME-3... when taken;
    with said/, members/ and windows/. Every folder is 0700."""
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder = parent / name
    number = 1
    while folder.exists():
        number += 1
        folder = parent / f"{name}-{number}"
    folder.mkdir(mode=0o700)
    for sub in ("said", "members", "windows"):
        (folder / sub).mkdir(mode=0o700)
    return folder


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
        folder = new_group_folder(parent, datetime.now().strftime("%Y%m%d-%H%M%S"))
        group = cls(folder)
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
        members = value["members"]
        # The names go into the windows' scripts: only the known models, each once.
        if not members or any(m not in AGENTS for m in members) or len(set(members)) != len(members):
            raise ValueError(f"{self.folder / 'group.json'} の参加者が正しくありません: {members!r}")
        return value

    def update_settings(self, **changes) -> None:
        value = self.settings()
        value.update(changes)
        write_json(self.folder / "group.json", value)

    @property
    def members(self) -> list[str]:
        return list(self.settings()["members"])

    def state(self) -> dict:
        try:
            value = read_json(self.folder / "state.json", {})
        except ValueError:
            value = {}  # cut short by a crash: start over from the record
        value = value if isinstance(value, dict) else {}
        members = self.members
        if value.get("lead") not in members:
            value["lead"] = members[0]
        rounds = value.get("rounds")
        if not isinstance(rounds, int) or isinstance(rounds, bool) or not 1 <= rounds <= ROUNDS_MAX:
            value["rounds"] = 5
        seen = value.get("seen")
        value["seen"] = {k: v for k, v in seen.items() if k in members and isinstance(v, int)} \
            if isinstance(seen, dict) else {}
        absent = value.get("absent")
        value["absent"] = [a for a in absent if a in members] if isinstance(absent, list) else []
        value["active"] = value.get("active") is True
        if not isinstance(value.get("answered", 0), int):
            value["answered"] = 0
        # v1.0.3: who speaks only when named, who rests (and why), consecutive failures, a turn given
        # up whose reply may still come, turns allowed per talk and used, Codex's limit in percent.
        muted = value.get("muted")
        value["muted"] = [m for m in members if isinstance(muted, list) and m in muted]
        resting = value.get("resting")
        value["resting"] = {k: v for k, v in resting.items() if k in members and isinstance(v, dict)
                            and isinstance(v.get("reason"), str)} if isinstance(resting, dict) else {}
        for key in ("failures", "spent", "budget"):
            numbers = value.get(key)
            value[key] = {k: v for k, v in numbers.items() if k in members and isinstance(v, int)
                          and not isinstance(v, bool) and v >= 0} if isinstance(numbers, dict) else {}
        pending = value.get("pending")
        value["pending"] = {k: v for k, v in pending.items() if k in members and isinstance(v, dict)
                            and isinstance(v.get("id"), str) and isinstance(v.get("run"), str)} \
            if isinstance(pending, dict) else {}
        value["quota_waived"] = value.get("quota_waived") is True
        direct = value.get("direct")
        value["direct"] = [m for m in direct if m in members] if isinstance(direct, list) else []
        # v1.0.4: a blind first round, how the lead sums up, the devil's advocate, roles, and the
        # proposals waiting for the user's pick.
        value["blind"] = value.get("blind") is True
        if value.get("fuse") not in ("merge", "compare", "checklist"):
            value["fuse"] = "merge"
        if value.get("devil") not in members:
            value["devil"] = None
        roles = value.get("roles")
        value["roles"] = {k: v[:200] for k, v in roles.items() if k in members and isinstance(v, str) and v.strip()} \
            if isinstance(roles, dict) else {}
        proposal = value.get("proposal")
        if isinstance(proposal, dict):
            labels = proposal.get("labels")
            labels = {k: v for k, v in labels.items() if isinstance(k, str) and len(k) == 1 and v in members} \
                if isinstance(labels, dict) else {}
            numbers = proposal.get("entries")
            numbers = [n for n in numbers if isinstance(n, int) and not isinstance(n, bool)] \
                if isinstance(numbers, list) else []
            since = proposal.get("since")
            value["proposal"] = {"labels": labels, "entries": numbers, "open": proposal.get("open") is True,
                                 "since": since if isinstance(since, int) and not isinstance(since, bool) else 10 ** 9,
                                 "collecting": proposal.get("collecting") is True}
        else:
            value["proposal"] = {"labels": {}, "entries": [], "open": False, "since": 10 ** 9, "collecting": False}
        limit = value.get("codex_limit")
        if not (isinstance(limit, int) and not isinstance(limit, bool) and 1 <= limit <= 100):
            value["codex_limit"] = None
        return value

    def save_state(self, value: dict) -> None:
        write_json(self.folder / "state.json", value)

    def previous_file(self, agent: str) -> Path:
        return self.folder / "members" / f"{agent}.previous"

    @staticmethod
    def read_run(path: Path) -> Path | None:
        try:
            text = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None
        return Path(text) if text.startswith("/") and "\n" not in text else None

    def member_run(self, agent: str) -> Path | None:
        """The run the model's current launch reported (none between a resume and its new run)."""
        return self.read_run(self.run_file(agent))

    def resume_run(self, agent: str) -> Path | None:
        """The run to continue the model's conversation from: its last run, even when a resume that
        cleared it never got as far as reporting a new one."""
        return self.member_run(agent) or self.read_run(self.previous_file(agent))

    def retire_runs(self) -> None:
        """Before a resume: keep each model's last run as the one to continue from, and clear the
        current one, so the moderator waits for the new launch instead of reading the ended run."""
        for agent in self.members:
            run = self.member_run(agent)
            if run is not None:
                write_text(self.previous_file(agent), f"{run}\n")
            if self.run_file(agent).exists():
                write_text(self.run_file(agent), "")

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

    def append(self, who: str, kind: str, text: str, **extra) -> dict:
        """Add one entry (only the moderator writes the record); extra fields go after the usual ones."""
        if kind not in KINDS:
            raise ValueError(f"unknown entry kind {kind!r}")
        entries = self.entries()
        entry = {"n": (entries[-1]["n"] + 1) if entries else 1, "at": time.time(), "who": who, "kind": kind,
                 "text": text, **extra}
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


def groups_parent(shared: Path) -> Path:
    return shared / GROUPS


def legacy_parent(shared: Path) -> Path:
    return shared.joinpath(*LEGACY)


def groups_in(*parents: Path) -> list[Group]:
    """The groups in these folders, oldest first (of two with one name, the one in the first folder first)."""
    found = []
    for order, parent in enumerate(parents):
        try:
            paths = list(parent.iterdir())
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as error:  # e.g. overseer/groups/ made unreadable from a session: the other folder still counts
            print(f"グループのフォルダ {parent} を読めなかったので飛ばしました: {error}", file=sys.stderr)
            continue
        for path in paths:
            try:
                if not path.name.startswith(".") and (path / "group.json").is_file():
                    found.append((path.name, order, Group(path)))
            except OSError:
                continue
    return [group for _name, _order, group in sorted(found, key=lambda item: item[:2])]
