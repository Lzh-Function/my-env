#!/usr/bin/env python3
"""List, search, rename and export archived conversations from the shared history database.

The database is opened read-only. export-md only writes into the directory it is given, and
rename only writes the separate titles file next to the database; archives stay as they are.
The one exception is export-md --live, which first saves running sessions as `agentrun history
RUN` would (the end-of-session save later replaces that snapshot with the full conversation).
"""

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import history_context
import history_delivery
import history_orchestration
import history_reports
from common_util import short_path
from history_context import subagent_parent
from history_export import SECTION_HEAD, TURN_STAMP as TURN_TIME, archive_key, chronological, history_root, run_file
from obsidian_note import zone
from sessions import safe_text

RUN_TIME = re.compile(r"(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})")
USER_TURN = re.compile(r"^### User · [^\n]*\n\n(.*?)(?=\n### |\n## |\n<details>|\Z)", re.MULTILINE | re.DOTALL)
WORKER_SESSION = re.compile(r"^## Session: .* \((worker|reviewer), (?:codex|claude|antigravity)\)$", re.MULTILINE)
# The prompt agentrun itself sends to start an interactive assist session; batch prompts carry a goal.
CAPSULE_PROMPT = "You are running inside an agent capsule on an on-premises cluster."
# Archived conversations can still contain the earlier start prompt.
CAPSULE_PROMPTS = (CAPSULE_PROMPT, "You are running inside an HPC agent capsule.")
INTERACTIVE_PROMPT = "Wait for the user's first instruction."
ANY_TAG = re.compile(r"\s*(?:<[a-z][a-z_-]*>|# AGENTS\.md instructions|\[Request interrupted by user)")
COMMAND = re.compile(r"<command-name>/?([^<\s]+)</command-name>")
COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)
# Built-in CLI commands that do not ask the agent for anything.
HOUSEKEEPING = {"exit", "quit", "clear", "model", "effort", "config", "status", "cost", "usage", "help",
                "login", "logout", "resume", "theme", "permissions", "statusline", "context", "mcp",
                "memory", "doctor", "vim", "terminal-setup", "privacy-settings", "release-notes"}
TITLES = "titles.json"


def spoken(text):
    """Whether a worker "user" turn is something the person actually asked."""
    text = text.strip()
    if not text or (text.startswith(CAPSULE_PROMPTS) and INTERACTIVE_PROMPT in text):
        return False
    if history_delivery.relay_kind(text) or history_delivery.native_wake(text):
        return False  # a message the terminal relay typed in (inbox.py), not typed by the person
    command = COMMAND.search(text) if text.startswith("<") else None
    if command:
        arguments = COMMAND_ARGS.search(text)
        return bool(arguments and arguments.group(1).strip()) or command.group(1) not in HOUSEKEEPING
    return not ANY_TAG.match(text)


def worker_turns(markdown):
    for match in WORKER_SESSION.finditer(markdown):
        if match.group(1) != "worker":
            continue
        end = SECTION_HEAD.search(markdown, match.end())
        section = markdown[match.end():end.start() if end else len(markdown)]
        yield from (turn.group(1) for turn in USER_TURN.finditer(section))


def history_json(name):
    """A JSON object kept in the history folder; {} when it is missing, unreadable or not an object."""
    try:
        value = json.loads((history_root() / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def load_titles():
    return history_json(TITLES)


def connect():
    database = history_root() / "index.sqlite3"
    if not database.is_file():
        return None
    return sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=30)


def started(run_id):
    match = RUN_TIME.match(run_id)
    return "{}-{}-{} {}:{}".format(*match.groups()[:5]) if match else run_id


def title(run_parent, run_id, metadata):
    """The ~5-word run title the agent wrote, from the archive or the run directory."""
    if metadata.get("title"):
        return metadata["title"]
    for run in sorted(Path(run_parent).glob(glob_escape(run_id) + "*")):
        # artifacts/ is the agent's to write: never through a symbolic link (and, as before, a
        # title that is not UTF-8 or is empty is skipped).
        lines = (run_file(run, "artifacts/run_title.txt", 64 * 1024, errors="strict") or "").strip().splitlines()
        if lines:
            return lines[0]
    return ""


def glob_escape(text):
    return re.sub(r"([*?\[])", r"[\1]", text)


GOAL = re.compile(r"\nUser goal:\n(.*?)(?:\n\nRequired outputs|\Z)", re.DOTALL)


def first_request(markdown):
    """What the person first asked: their first own message, or the goal of a batch prompt."""
    for text in worker_turns(markdown):
        if not spoken(text):
            continue
        text = text.strip()
        if (text[len("/goal "):] if text.startswith("/goal ") else text).startswith(CAPSULE_PROMPTS):  # 3.7: no removeprefix
            goal = GOAL.search(text)
            if goal and goal.group(1).strip():
                return goal.group(1).strip()
            continue
        return text
    return ""


def one_line(text, width):
    text = " ".join(safe_text(text).split())
    return text if len(text) <= width else text[:width - 1] + "…"


def snippets(markdown, words, limit=2, width=48):
    """Text around the first matches of the search words, in file order."""
    found = []
    lower = markdown.lower()
    for word in words:
        start = 0
        while len(found) < limit:
            index = lower.find(word.lower(), start)
            if index < 0:
                break
            begin, end = max(0, index - width), min(len(markdown), index + len(word) + width)
            found.append(("…" if begin else "") + " ".join(markdown[begin:end].split()) + ("…" if end < len(markdown) else ""))
            start = index + len(word)
    return found[:limit]


SESSION_LINE = re.compile(r"## Session: (.*) \((worker|reviewer), (codex|claude|antigravity)\)\n")
FIRST_FENCE = re.compile(r"\n(`{3,})json\n(.*?)\n\1\n", re.DOTALL)


def moment(stamp):
    try:
        value = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo is not None else None


def log_time(text):
    """A session log time ("2026-11-20 16:40", AGENTRUN_TIMEZONE) as an aware datetime, or None."""
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=zone()) if text else None
    except ValueError:
        return None


def first_time(text):
    times = [m for m in map(moment, TURN_TIME.findall(text)) if m]
    return min(times) if times else None


def last_time(text):
    times = [m for m in map(moment, TURN_TIME.findall(text)) if m]
    return max(times) if times else None


def log_lines(entries):
    """Session log entries ((time or None, text)) as Markdown list lines."""
    return [f"- {when} {text}" if when else f"- {text}" for when, text in entries]


def section_metadata(text):
    found = FIRST_FENCE.search(text)
    try:
        value = json.loads(found.group(2)) if found else {}
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


CLEARED = re.compile(r"<command-name>/(?:clear|new)</command-name>")


def sections_of(markdown):
    heads = [m.start() for m in SECTION_HEAD.finditer(markdown)]
    if not heads:
        return markdown, []
    return markdown[:heads[0]], [markdown[start:(heads[i + 1] if i + 1 < len(heads) else len(markdown))]
                                 for i, start in enumerate(heads)]


def main_sessions(markdown):
    """[(start time, conversation ID, provider, began with /clear)] of the sessions the person talked in."""
    found = []
    for text in sections_of(markdown)[1]:
        line = SESSION_LINE.match(text)
        if not line or line.group(2) != "worker":
            continue
        metadata = section_metadata(text)
        if subagent_parent(line.group(3), metadata) is not None:
            continue
        ident = str(metadata.get("sessionId") or metadata.get("id") or metadata.get("conversation_id") or line.group(1))
        turns = [turn.group(1) for turn in USER_TURN.finditer(text)][:3]
        found.append((first_time(text), ident, line.group(3), any(CLEARED.search(turn) for turn in turns)))
    never = datetime.max.replace(tzinfo=timezone.utc)
    return sorted(found, key=lambda item: item[0] or never)


def conversation_groups(markdown):
    """The sessions of a run (and its resumes) grouped into conversations, oldest first.

    /clear starts a new native session. Claude Code marks it: the new session begins with the
    /clear command; older Claude Code also wrote a new session file on resume or compaction,
    which continues the same conversation. Codex and Antigravity keep one session across resume
    and compaction, so each new one of theirs (not a subagent) is a new conversation.
    """
    groups = []
    for _, ident, provider, cleared in main_sessions(markdown):
        if groups and provider == "claude" and not cleared:
            groups[-1].append(ident)
        else:
            groups.append([ident])
    return groups


def split_conversations(markdown, groups):
    """{conversation ID: its part of this archive} for the conversations of `groups` it holds.

    Subagents go with the conversation that started them; reviewer sessions, reviews and
    delegations with the conversation going on at the time (the one whose session started last
    before them; for a delegation, before it was created).
    """
    header, sections = sections_of(markdown)
    owner_of = {ident: group[0] for group in groups for ident in group}
    starts, owners, reviewer_times = [], [None] * len(sections), {}
    for index, text in enumerate(sections):
        line = SESSION_LINE.match(text)
        if not line:
            continue
        metadata = section_metadata(text)
        if line.group(2) == "reviewer":
            for key in ("sessionId", "id", "session_id", "conversation_id"):
                if metadata.get(key):
                    reviewer_times[str(metadata[key])] = first_time(text)
            continue
        parent = subagent_parent(line.group(3), metadata)
        ident = str(metadata.get("sessionId") or metadata.get("id") or metadata.get("conversation_id") or line.group(1))
        if parent is None and ident in owner_of:
            owners[index] = owner_of[ident]
            starts.append((first_time(text), owner_of[ident]))
        elif parent and parent in owner_of:
            owners[index] = owner_of[parent]
    present = list(dict.fromkeys(owner for _, owner in starts))
    if len(present) < 2:
        return {present[0]: markdown} if present else {}
    never = datetime.max.replace(tzinfo=timezone.utc)
    starts.sort(key=lambda item: item[0] or never)

    def active_at(when):
        current = starts[0][1]
        if when is None:
            return starts[-1][1]
        for start, owner in starts:
            if start is not None and start <= when:
                current = owner
        return current

    parts = {owner: [] for owner in present}
    for index, text in enumerate(sections):
        owner = owners[index]
        if owner is None:
            if text.startswith("## Archive notes"):
                for part in parts.values():
                    part.append(text)
                continue
            when = first_time(text)
            if text.startswith("## Review: "):
                when = reviewer_times.get(str(section_metadata(text).get("session_id")))
            elif text.startswith(("## Delegation: ", "## Orchestration: ", "## Orchestration ")):
                # Its own messages are not in the archive: it goes with the conversation that started it.
                created = section_metadata(text).get("created_at")
                when = moment(created) if isinstance(created, str) else None
            owner = active_at(when)
        parts[owner].append(text)
    return {owner: header + "".join(texts) for owner, texts in parts.items()}


def orchestration_sections(markdown):
    """A heading pasted in an older transcript cannot stand in for a collected record."""
    sections = {}
    for section in sections_of(markdown)[1]:
        if section.startswith("## Orchestration"):
            sections.setdefault(section.partition("\n")[0], []).append(section_metadata(section))
    return sections


class Conversation:
    """All archived runs of one conversation: the original run and every resume of it.

    Resumed runs share the original run's session store, so the newest run's archive holds
    the whole conversation; the older archives are earlier, shorter copies of it.
    """

    def __init__(self, runs, part=None):
        self.runs = sorted(runs, key=lambda row: row["run_id"])
        self.first, self.latest = self.runs[0], self.runs[-1]
        self.metadata = json.loads(self.latest["metadata_json"])
        # Set on the conversations split from one run by /clear: (number, conversation ID, count).
        self.part = part
        self.tasks = self.metadata.get("orchestration", [])
        self.report_hits = []
        # A resumed launch may no longer have the previous run's local
        # journals. Preserve the copies already captured in the host index.
        merged = {k: {} for k in history_context.KINDS}
        for row in self.runs:
            meta = self.metadata if row is self.latest else json.loads(row["metadata_json"])
            if part:
                sections = orchestration_sections(row["markdown"])
                if row is self.latest:
                    self.tasks = [t for t in self.tasks if t in sections.get("## Orchestration: " + t["task_id"], ())]
            for kind, collected in merged.items():
                for record in meta.get("orchestration_" + kind, []):
                    if part and record not in sections.get(history_context.heading(kind, record), ()):
                        continue
                    if kind == "plans":
                        key = record["plan_id"], record["revision"]
                    elif kind == "notifications":
                        key = record["run_id"], record["id"]
                    else:
                        key = record["run_id"], record["kind"], record.get("revision"), record["created_at"]
                    collected[key] = record
        self.records = {k: sorted(rows.values(), key=lambda r: r["created_at"]) for k, rows in merged.items()}
        self.orchestrator = bool(self.tasks or self.records["plans"] or self.records["parent"]
                                 or self.metadata.get("role") == "orchestrator")
        # The time span of a conversation split by /clear, for its session log lines: (from, until).
        self.window = (None, None)

    @property
    def key(self):
        # Equals the original run's archive ID, so notes exported before grouping keep their entry.
        # The first conversation of a run keeps it; later ones (after /clear) add their own ID.
        key = archive_key(Path(self.latest["run_parent"]), self.latest["session_key"])
        return key if not self.part or self.part[0] == 1 else f"{key}~{self.part[1]}"

    @property
    def ident(self):
        """What `history list` shows as the ID: the first run ID, plus ~N for the Nth conversation after /clear."""
        return self.first["run_id"] if not self.part or self.part[0] == 1 else f"{self.first['run_id']}~{self.part[0]}"

    @property
    def begin(self):
        """When a conversation started after /clear began (None: it starts with its first run)."""
        if not self.part or self.part[0] == 1:
            return None
        when = first_time(self.first["markdown"])
        return when.astimezone(zone()) if when else None

    def split(self):
        """One Conversation per conversation the person had: /clear starts a new one."""
        groups = conversation_groups(self.latest["markdown"])
        if len(groups) < 2:
            return [self]
        found, parts = [], [split_conversations(row["markdown"], groups) for row in self.runs]
        for number, group in enumerate(groups, 1):
            rows, previous = [], None
            for row, part in zip(self.runs, parts):
                text = part.get(group[0])
                # A run belongs to this conversation when it added to it (resume, or the run of /clear).
                if text is not None and text != previous:
                    rows.append({**row, "markdown": text})
                    previous = text
            if rows:
                found.append(Conversation(rows, (number, group[0], len(groups))))
        # Session log lines go by their time: from a conversation's start (to the minute, as the
        # lines are written) until the next one starts.
        starts = [None if c.begin is None else c.begin.replace(second=0, microsecond=0) for c in found]
        for index, conversation in enumerate(found):
            conversation.window = (starts[index], starts[index + 1] if index + 1 < len(found) else None)
        return found

    @property
    def session_log(self):
        """The agent's one-line summaries of its turns, oldest first: [(time or None, text)]."""
        if not hasattr(self, "_session_log"):
            lines, seen = [], set()
            for row in self.runs:
                for line in json.loads(row["metadata_json"]).get("session_log") or []:
                    item = (line.get("time"), str(line.get("text") or "").strip())
                    if item[1] and item not in seen:
                        seen.add(item)
                        lines.append(item)
            start, end = self.window
            kept = []
            for when, text in lines:
                when_ = log_time(when)
                if when_ and ((start and when_ < start) or (end and when_ >= end)):
                    continue
                kept.append((when, text))
            # Resumed runs each keep their own log: put the lines in time order. A line without a time
            # cannot be placed, so then the runs' order (oldest run first) is kept as it is.
            if all(when for when, _ in kept):
                kept.sort(key=lambda item: item[0])
            self._session_log = kept
        return self._session_log

    @property
    def session_log_text(self):
        return "\n".join(log_lines(self.session_log))

    @property
    def resumes(self):
        return len(self.runs) - 1

    @property
    def last_active(self):
        """Most recent message or orchestration activity, falling back to launch time."""
        if not hasattr(self, "_last_active"):
            newest = last_time(self.latest["markdown"])
            for rows in (self.tasks, *self.records.values()):
                for item in rows:
                    when = moment(item.get("updated_at") or item["created_at"])
                    if when and (newest is None or when > newest):
                        newest = when
            if newest is None:
                stamp = RUN_TIME.match(self.latest["run_id"])
                # Run IDs are the launch host's clock; show them as they are, like the start time.
                newest = datetime(*map(int, stamp.groups()), tzinfo=zone()) if stamp else None
            self._last_active = newest.astimezone(zone()) if newest else None
        return self._last_active

    @property
    def noise(self):
        """No one ever asked anything: only agentrun's own interactive start prompt (or nothing)."""
        if self.tasks or any(self.records.values()):
            return False  # Preserve real work even when the native transcript is missing.
        return not any(spoken(text) for row in self.runs for text in worker_turns(row["markdown"]))

    def label(self, titles=None):
        """The name given with `history rename`, else the newest title any of its runs wrote."""
        renamed = (titles if titles is not None else load_titles()).get(self.key, {})
        if renamed.get("title"):
            return renamed["title"]
        if self.part and self.part[0] != self.part[2]:
            return ""  # a run's title describes where it ended: the last conversation of the run
        for row in reversed(self.runs):
            text = title(row["run_parent"], row["run_id"], json.loads(row["metadata_json"]))
            if text:
                return text
        return ""

    def contains(self, words):
        self.report_hits = []
        if not words:
            return True
        texts = [self.session_log_text.lower()] + [row["markdown"].lower() for row in self.runs]
        missing = {word for word in words if not any(word.lower() in text for text in texts)}
        if missing and self.tasks and self.metadata.get("orchestration_format"):
            try:
                target = self.target
            except (OSError, ValueError):
                return False
            for task_id, number, matches in history_reports.hits(self.tasks, target, missing):
                if matches & missing:
                    self.report_hits.append((task_id, number))
                    missing -= matches
                    if not missing:
                        break
        return not missing

    @property
    def target(self):
        return history_reports.storage(history_root(), self.latest["archive_id"], self.latest["session_key"])


def conversations(db, words, agent, repo, noise=False):
    """Matching conversations, most recently used first; noise=True returns only the hidden ones."""
    return both_kinds(db, words, agent, repo)[1 if noise else 0]


def both_kinds(db, words, agent, repo, archive_id=None):
    """(shown, hidden): the matching conversations, split by noise, each most recently used first."""
    query = ("SELECT archive_id, run_id, run_parent, agent, repo, session_key, markdown_path, metadata_json, "
             "markdown, updated_at FROM conversations WHERE 1=1")
    params = []
    if archive_id:
        query += " AND archive_id = ?"
        params.append(archive_id)
    if agent:
        query += " AND agent = ?"
        params.append(agent)
    if repo:
        query += " AND instr(repo, ?) > 0"
        params.append(repo)
    db.row_factory = sqlite3.Row
    groups = {}
    for row in db.execute(query, params):
        # Archives saved before sessions were put in time order are reordered as they are read.
        row = {**dict(row), "markdown": chronological(row["markdown"])}
        groups.setdefault((row["run_parent"], row["session_key"]), []).append(row)
    found = [conversation for group in groups.values() for conversation in Conversation(group).split()
             if conversation.contains(words)]
    # Most recently active first; run IDs (launch times) break ties and cover missing times.
    found.sort(key=lambda c: (c.last_active.timestamp() if c.last_active else 0,
                              c.latest["run_id"], c.latest["archive_id"]), reverse=True)
    shown, hidden = [], []
    for conversation in found:
        (hidden if conversation.noise else shown).append(conversation)
    return shown, hidden


def batch_matches(conversation, words):
    """Find the actual reviewer attempts matching an attachment, including shared CSVs."""
    terms = [word.lower() for word in words]
    if not terms:
        return
    for task in reversed(conversation.tasks):
        for number in range(len(task["attempts"]), 0, -1):
            attempt = task["attempts"][number - 1]
            batch = attempt.get("review_batch")
            if not batch or (task["task_id"], number) in conversation.report_hits:
                continue
            if not any(term in path.lower() for path in batch["paths"] for term in terms):
                continue
            label = f"追加資料 {batch['index']}/{batch['total']} 組目"
            if "summary" not in attempt or attempt.get("report_unavailable"):
                yield f"{label}　{task['task_id']} 試行 {number}（報告なし）"
            else:
                yield f"{label}　agentrun history report {conversation.latest['archive_id']} {task['task_id']} {number}"


def show(found, words, limit):
    from history_schedule import failure_notice
    notice = failure_notice()
    if notice:
        print(notice + "\n")
    if not found:
        print("該当する会話はありません。" if words else "保存された会話はまだありません。")
        return
    titles = load_titles()
    for conversation in found[:limit]:
        latest = conversation.latest
        heading = "  ".join(part for part in (
            f"{conversation.begin:%Y-%m-%d %H:%M}" if conversation.begin else started(conversation.first["run_id"]),
            latest["agent"], conversation.metadata.get("mode", ""),
            "[orchestrator]" if conversation.orchestrator else "",
            Path(latest["repo"]).name or latest["repo"], one_line(conversation.label(titles), 50)) if part)
        print(safe_text(heading))
        when = conversation.last_active.strftime("%Y-%m-%d %H:%M") if conversation.last_active else "不明"
        resumed = f"（resume {conversation.resumes} 回）" if conversation.resumes else ""
        print(f"    最終更新: {when}{resumed}")
        if conversation.orchestrator:
            print("    " + history_orchestration.counts(conversation.tasks))
        summary = history_orchestration.context_counts(conversation.records)
        if summary:
            print("    " + summary)
        if conversation.records["plans"]:
            selected = history_context.selected_plan(conversation.records["plans"])
            plan = selected or conversation.records["plans"][-1]
            label = "選択中の計画" if selected else "直近の計画"
            print(f"    {label}: " + one_line(f"{plan['plan_id']} ({plan['status']}) " + plan.get("goal", ""), 80))
        for task_id, number in conversation.report_hits:
            print(f"    報告全文に一致: agentrun history report {latest['archive_id']} {task_id} {number}")
        matches = list(batch_matches(conversation, words))
        for match in matches[:3]:
            print("    " + match)
        if len(matches) > 3:
            print(f"    ほか {len(matches) - 3} 件の試行で追加資料に一致")
        request = first_request(latest["markdown"])
        if request:
            print("    最初の依頼: " + one_line(request, 70))
        if conversation.session_log:
            when, text = conversation.session_log[-1]
            print("    最後の作業: " + one_line(f"{when} {text}" if when else text, 70))
        # Matching session log lines first (they say what was done), then the conversation around the words.
        logged = [line for line in conversation.session_log_text.splitlines()
                  if words and any(word.lower() in line.lower() for word in words)][:2]
        for text in logged + snippets(latest["markdown"], words)[:2 - len(logged)]:
            print("    一致: " + one_line(text, 110))
        cleared = f"（/clear 後の {conversation.part[0]} つ目の会話）" if conversation.part and conversation.part[0] > 1 else ""
        print("    ID: " + conversation.ident + "    " + safe_text(short_path(latest["markdown_path"])) + cleared)
    if len(found) > limit:
        print(f"（ほかに {len(found) - limit} 件。--limit で増やせます）")


# The Obsidian note export lives in history_notes.py, which imports this module; its names are still
# reachable as history_index.X (loaded on first use, so neither module needs the other to load first).
NOTE_NAMES = {"UNSAFE_NAME", "EXPORT_STATE", "ARCHIVE_HEADER", "note_name", "iso_time", "CONFIG", "PLAIN_TAG",
              "load_config", "saved_host", "host_command", "frontmatter", "write_private", "FRONTMATTER_FIELD",
              "note_identity", "find_notes", "ours", "export_markdown", "with_session_log"}


def __getattr__(name):
    if name in NOTE_NAMES:
        import history_notes
        return getattr(history_notes, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def find_conversation(found, ident):
    """The conversation one of whose runs has this run ID (or the only one starting with it)."""
    exact = [c for c in found if c.ident == ident]
    # A plain run ID names the first conversation of the run, not the ones after /clear.
    first = [c for c in found if not (c.part and c.part[0] > 1)]
    exact = exact or [c for c in first if any(row["run_id"] == ident for row in c.runs)]
    matches = exact or [c for c in found if c.ident.startswith(ident)] \
        or [c for c in first if any(row["run_id"].startswith(ident) for row in c.runs)]
    if not matches:
        raise ValueError(f"{ident} に当たる会話がありません。ID は history list の「ID:」で確かめられます")
    if len(matches) > 1:
        raise ValueError(f"{ident} に当たる会話が {len(matches)} 件あります。もっと長く指定してください: "
                         + ", ".join(c.ident for c in matches[:5]))
    return matches[0]


def report(found, ident, task_id, number):
    """Return only the selected public report, with an integrity check for sidecars."""
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,144}(?:~[1-9][0-9]*)?", ident)
            or not history_orchestration.TASK_ID.fullmatch(task_id) or not re.fullmatch(r"[1-9][0-9]{0,5}", number)):
        raise ValueError("history report RUN_ID TASK_ID ATTEMPT（試行番号は 1 から）")
    # The command in a note includes the project-specific archive ID. The
    # task ID disambiguates the /clear parts of that same archive.
    exact = [c for c in found if c.latest["archive_id"] == ident]
    candidates = exact or [find_conversation(found, ident)]
    matches = [(c, t) for c in candidates for t in c.tasks if t["task_id"] == task_id]
    if len(matches) != 1 or int(number) > len(matches[0][1]["attempts"]):
        raise ValueError("指定した会話に該当するタスクまたは試行がありません")
    conversation, task = matches[0]
    if not conversation.metadata.get("orchestration_format"):
        raise ValueError("旧形式の報告は抜粋の可能性があります。元の run を agentrun history RUN_ID で再収集してください")
    item = task["attempts"][int(number) - 1]
    if "report_ref" in item:
        ref = item["report_ref"]
        if (not isinstance(ref, dict) or type(ref.get("report_attempt")) is not int
                or ref["report_attempt"] != int(number)):
            raise ValueError("報告と試行番号が一致しません")
        return history_reports.read(conversation.target, ref)
    if item.get("truncated") or item.get("report_unavailable") or "summary" not in item:
        raise ValueError("この試行の報告全文は保存されていません。元の run が残っていれば再収集してください")
    return {k: item[k] for k in ("status", "summary", "verdict", *history_reports.LISTS) if k in item}


def rename(found, ident, name, clear):
    conversation = find_conversation(found, ident)
    name = " ".join(safe_text(name).split())
    if not clear and not name:
        raise ValueError("新しい名前を指定してください（元に戻すときは --clear）")
    if len(name) > 200:
        raise ValueError("名前は 200 文字までにしてください")
    from history_notes import write_private
    root = history_root()
    titles = load_titles()
    before = conversation.label(titles)
    if clear:
        titles.pop(conversation.key, None)
    else:
        titles[conversation.key] = {"title": name, "run_id": conversation.ident, "renamed_at": time.time()}
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_private(root / TITLES, json.dumps(titles, ensure_ascii=False, indent=1, sort_keys=True) + "\n")
    after = conversation.label(titles)
    print(f"名前を変えました: {before or '（名前なし）'} → {after or '（名前なし）'}")
    print("書き出したノートの名前は、次に export-md を実行したときに変わります。")


def choices(found, limit):
    """Tab-separated run ID and label lines for the wizard's picker."""
    titles = load_titles()
    for conversation in found[:limit]:
        current = one_line(conversation.label(titles), 200)
        label = current or one_line(first_request(conversation.latest["markdown"]), 40) or "（名前なし）"
        resumed = f"（resume {conversation.resumes} 回）" if conversation.resumes else ""
        when = f"  最終更新 {conversation.last_active:%m-%d %H:%M}" if conversation.last_active else ""
        when_started = f"{conversation.begin:%Y-%m-%d %H:%M}" if conversation.begin else started(conversation.first["run_id"])
        mode = "[orchestrator]  " if conversation.orchestrator else ""
        print(f"{conversation.ident}\t{when_started}  {mode}"
              f"{Path(conversation.latest['repo']).name}  {one_line(label, 50)}{resumed}{when}\t{current}")


def report_choices(found, limit):
    """Only IDs and single-line labels go to the wizard. Fetch one report on selection."""
    for conversation in found:
        repo = Path(conversation.latest["repo"]).name
        if not conversation.metadata.get("orchestration_format"):
            continue
        for task in reversed(conversation.tasks):
            for number, item in reversed(list(enumerate(task["attempts"], 1))):
                if "summary" not in item or item.get("report_unavailable"):
                    continue
                decision = item.get("review_issue") or item.get("error_kind") or item.get("outcome") or item["status"]
                batch = item.get("review_batch")
                group = f"追加資料 {batch['index']}/{batch['total']} 組目  " if batch else ""
                research = history_orchestration.research_details(item)
                if research:
                    group += "・".join(research) + "  "
                label = (f"{one_line(repo, 32)}  {one_line(task['plan_id'], 32)}  {task['task_id']}  #{number}  "
                         f"{group}{item['agent']} {item['phase']} {decision}  {one_line(item['summary'], 36)}")
                print(f"{conversation.latest['archive_id']}\t{task['task_id']}\t{number}\t{one_line(label, 240)}")
                limit -= 1
                if not limit:
                    return


def running_runs(parent):
    """Runs whose session is still open: this directory's runs and those the launch registry knows."""
    from common_util import live
    from run_menu import all_runs, first_line, running_jobs
    jobs = running_jobs()
    if jobs is None:
        print("[注意] Slurm に問い合わせできないため、終了の記録がない run をすべて実行中とみなします。", file=sys.stderr)
    found = []
    for run in all_runs(parent):
        job = first_line(run / "live/slurm_job_id.txt")  # none yet: only prepared, never started
        if job and live(run) and (jobs is None or job in jobs):
            found.append(run)
    return found


def save_running(parent):
    """Save the running sessions now so export-md includes what has been said so far."""
    import history
    runs = running_runs(parent)
    if not runs:
        print("実行中のセッションはありません。保存済みの会話だけを書き出します。")
    for run in runs:
        print(f"実行中のセッションを今の内容で保存しています: {safe_text(run.name)} … ", end="", flush=True)
        try:
            history.archive(run)
        except Exception as error:  # noqa: BLE001 - one broken run must not stop the export
            print("失敗（" + safe_text(str(error)) + "）")
        else:
            print("完了")


def main():
    from history_notes import export_markdown, host_command
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("list", "search", "report", "export-md", "rename",
                                             "choices", "report-choices", "host"))
    parser.add_argument("words", nargs="*",
                        help="search words, RUN_ID TASK_ID ATTEMPT for report, DIR for export-md, RUN_ID NEW NAME for rename, "
                             "or [set NAME | unset] for host")
    parser.add_argument("--clear", action="store_true", help="rename: go back to the title the agent wrote")
    parser.add_argument("--agent", choices=("claude", "codex", "antigravity"))
    parser.add_argument("--repo", default="", help="only conversations whose repository path contains this text")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--pager", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--live", action="store_true",
                        help="export-md: save running sessions first, so they are written as they are now")
    options = parser.parse_args()
    if options.action == "list" and options.words:
        parser.error("list takes no words; use search")
    if options.action == "search" and not options.words:
        parser.error("search needs at least one word")
    if options.action == "report" and len(options.words) != 3:
        parser.error("usage: history report RUN_ID TASK_ID ATTEMPT")
    if options.action == "export-md" and len(options.words) != 1:
        parser.error("export-md needs exactly one target directory")
    if options.action == "rename" and (not options.words or (options.clear and len(options.words) != 1)):
        parser.error("usage: history rename RUN_ID NEW NAME  (or: history rename RUN_ID --clear)")
    if options.live and options.action != "export-md":
        parser.error("--live is only for export-md")
    if options.limit < 1:
        parser.error("--limit must be positive")
    if options.action == "host":
        host_command(options.words)
        return 0
    if options.live:
        save_running(Path.cwd() / ".agent-runs")
    db = connect()
    if db is None:
        if options.action in ("rename", "report"):
            raise ValueError("保存された会話はまだありません（" + str(history_root()) + "）")
        if options.action not in ("choices", "report-choices"):  # the wizard reads choices as data
            print("保存された会話はまだありません（" + str(history_root()) + "）。")
        return 0
    words = options.words if options.action == "search" else []
    try:
        # A command copied from an older note must keep naming that snapshot
        # even after more runs of the same conversation have been archived.
        archive_id = None
        if options.action == "report" and db.execute("SELECT 1 FROM conversations WHERE archive_id = ?",
                                                    (options.words[0],)).fetchone():
            archive_id = options.words[0]
        found, hidden = both_kinds(db, words, options.agent, options.repo, archive_id)
        if options.action != "export-md":
            hidden = []
    finally:
        db.close()
    if options.action == "export-md":
        export_markdown(found, Path(options.words[0]).expanduser().resolve(), hidden)
    elif options.action == "report":
        body = json.dumps(report(found, *options.words), ensure_ascii=False, indent=2)
        if options.pager and sys.stdout.isatty() and os.environ.get("TERM", "dumb") != "dumb" and shutil.which("less"):
            subprocess.run(["less", "-FX"], text=True, input=body + "\n", check=False)
        else:
            print(body)
    elif options.action == "report-choices":
        report_choices(found, options.limit)
    elif options.action == "rename":
        rename(found, options.words[0], " ".join(options.words[1:]), options.clear)
    elif options.action == "choices":
        choices(found, options.limit)
    else:
        show(found, words, options.limit)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, sqlite3.Error) as error:
        print("history: " + str(error), file=sys.stderr)
        sys.exit(2)
