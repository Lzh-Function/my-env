"""Read bounded, public orchestration records as of a launch, without importing a provider."""

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import history_delivery
import history_events
import safe_files
import sessions

ROOT = "reviewers/orchestration/"
JOURNAL_LIMIT = 16 * 1024 * 1024
INVALID = (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, AttributeError)
KINDS = {"plans": "plan", "parent": "parent", "notifications": "notice"}
PLAN_FIELDS = ("goal", "decisions", "acceptance", "next_steps", "reason")


def subagent_parent(provider, metadata):
    """None for a session the person talks to; else the ID of the conversation that started it ("" if unknown)."""
    if provider == "claude":
        file = str(metadata.get("file", ""))
        if "/subagents/" in file:
            return Path(file).parent.parent.name
        return "" if metadata.get("isSidechain") is True else None
    if provider == "codex":
        source = metadata.get("source")
        if metadata.get("parent_thread_id") or (isinstance(source, dict) and "subagent" in source):
            return str(metadata.get("parent_thread_id") or "")
        return None
    return "" if metadata.get("started_by") else None


def heading(kind, record):
    # Each section can be assigned independently after /clear. Only a record from
    # the collector's metadata with this digest can be rendered as a callout.
    key = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()[:24]
    return f"## Orchestration {KINDS[kind]}: {key}"


def epoch(value):
    if type(value) not in (int, float) or not 0 <= value < 10**11:
        raise ValueError("Invalid history time")
    return value


def stamp(value):
    return datetime.fromtimestamp(epoch(value), timezone.utc).isoformat()


def name(value):
    if not isinstance(value, str) or not sessions.NATIVE_ID.fullmatch(value):
        raise ValueError("Invalid identifier")
    return value


def text(value, limit=2000):
    if not isinstance(value, str):
        raise TypeError("Invalid text")
    preview = sessions.safe_label(value[:limit * 4])
    return preview if len(preview) <= limit and len(value) <= limit * 4 else preview[:limit - 1] + "…"


def strings(values, limit):
    if not isinstance(values, list):
        raise TypeError("Invalid list")
    return [text(value, 512) for value in values[:limit]]


def read(root, rel, limit):
    path = root / rel
    if not safe_files.no_links(path, root):
        raise ValueError("Unsafe history file")
    if not path.exists():
        return None
    raw = safe_files.read(path, root, limit, single_link=True)
    if len(raw) > limit:
        raise ValueError("History file too large")
    return raw.decode("utf-8")


def journal(root, rel, warnings):
    try:
        raw = read(root, rel, JOURNAL_LIMIT)
    except INVALID:
        warnings.add(f"{rel} unreadable or too large, journal left out")
        return
    for line in (raw or "").split("\n"):
        if line:
            try:
                obj = json.loads(line)
                if not isinstance(obj, dict):
                    raise TypeError
                yield obj
            except INVALID:
                warnings.add(f"{rel} contains invalid entries, affected records left out")


def plan_record(plan_id, note, run_id):
    state, revision = note["status"], note["revision"]
    if (state not in ("open", "closed", "abandoned") or type(revision) is not int or revision <= 0
            or ("reason" in note) != (state == "abandoned")):
        raise ValueError("Invalid plan")
    result = dict(plan_id=name(plan_id), revision=revision, status=state, run_id=run_id,
                  created_at=stamp(note["updated_at"]))
    order = note.get("focus_order")
    if type(order) is int and 0 < order < 2**63:
        result["focus_order"] = order
    for key in PLAN_FIELDS:
        if key in note:
            result[key] = text(note[key], 8192)
    return result


def selected_plan(plans):
    """The last selection as of this conversation, independent of later edits to old plans."""
    latest = {row["plan_id"]: row for row in plans}
    marked = (row for row in latest.values() if type(row.get("focus_order")) is int
              and 0 < row["focus_order"] < 2**63)
    selected = max(marked, key=lambda row: row["focus_order"], default=None)
    return selected if selected and selected["status"] == "open" else None


def revision(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{32}", value):
        raise ValueError("Invalid parent revision")
    return value


def exclusions(values):
    if not isinstance(values, dict) or len(values) > 256:
        raise ValueError("Invalid exclusions")
    return {text(k, 512): text(v, 320) for k, v in values.items()}


def parent_record(raw, run_id):
    kind = raw["kind"]
    item = dict(kind=kind, run_id=run_id, created_at=stamp(raw["at"]))
    if kind in ("direct", "snapshot") and raw.get("reason"):
        item["reason"] = text(raw["reason"], 320)
    if kind == "direct" and item.get("reason"):
        return item
    if kind != "snapshot" or raw.get("revision"):
        item["revision"] = revision(raw["revision"])
    if kind == "exclusions":
        item["excluded_artifacts"] = exclusions(raw["excluded_artifacts"])
    elif kind == "cleared":
        item["review_due"] = False
    elif kind in ("edit", "snapshot"):
        field = "added_paths" if kind == "edit" else "paths"
        item[field] = strings(raw.get(field, []), 256)
        for key in ("review_due", "partial", "substantial"):
            if type(raw.get(key)) is not bool:
                raise ValueError("Invalid parent state")
            item[key] = raw[key]
        if type(raw.get("edits")) is int and raw["edits"] >= 0:
            item["edits"] = raw["edits"]
    else:
        raise ValueError("Invalid parent record")
    return item


class History:
    """Earlier launches share the native store. Future launches must never rewrite this run."""

    def __init__(self, run, data, store, warnings):
        self.data, self.warnings = data, warnings
        self.run_id = name(data["run_id"])
        self.until = None
        self.later = set()
        try:
            start = epoch(data.get("created_at", 0))
        except INVALID:
            start = 0
            warnings.add("Invalid session creation time")
        self.runs = [(start, self.run_id, run)]
        if "history_until" in data:
            try:
                self.until = epoch(data["history_until"])
            except INVALID:
                warnings.add("Invalid history cutoff")
        if data.get("parent_run_id") or (store / ROOT).exists():
            for path in sessions.runs(run.parent):
                if path == run:
                    continue
                try:
                    other = json.loads(read(path, "session.json", sessions.MAX_JSON))
                    if (other.get("version") != 1 or any(other.get(k) != data.get(k)
                            for k in ("session_key", "agent", "repo"))):
                        continue
                    ident, started = name(other["run_id"]), epoch(other["created_at"])
                except INVALID:
                    continue
                if ident == self.run_id:
                    continue
                if (started, ident) > self.runs[0][:2] or (self.until is not None and started >= self.until):
                    self.later.add(ident)
                    self.until = min(self.until, started) if self.until is not None else started
                elif data.get("parent_run_id"):
                    self.runs.append((started, ident, path))
        self.runs.sort()
        self.known = {ident for _, ident, _ in self.runs}
        self.events = {}
        self.records = {k: [] for k in KINDS}
        for _, ident, path in self.runs:
            for key, events in history_events.snapshot(path, ident, warnings).items():
                self.events.setdefault(key, []).extend(events)
            self.records["notifications"].extend(dict(notice, run_id=ident)
                                                 for notice in history_delivery.snapshot(path, warnings))
            for note in journal(path, "orchestration/plans.jsonl", warnings):
                try:
                    self.records["plans"].append(plan_record(note["plan_id"], note, ident))
                except INVALID:
                    warnings.add("Invalid plan revision omitted")
            for event in journal(path, "orchestration/parent-history.jsonl", warnings):
                try:
                    self.records["parent"].append(parent_record(event, ident))
                except INVALID:
                    warnings.add("Invalid parent activity omitted")
        self._shared(store)
        for rows in self.records.values():
            rows.sort(key=lambda r: r["created_at"])

    def future(self, ident=None, at=None):
        if ident is not None:
            name(ident)
            if ident in self.known:
                return False
            if ident in self.later or not self.data.get("parent_run_id"):
                return True
        if self.until is not None and at is not None:
            return epoch(at) >= self.until
        return ident is not None and ident > self.run_id

    def _owner(self, at):
        return next((ident for start, ident, _ in reversed(self.runs) if start <= at), self.data["session_key"])

    def _shared(self, store):
        """Recover the last available revision for older runs without journals."""
        plans, parent = self.records["plans"], self.records["parent"]
        present = {(row["plan_id"], row["revision"]) for row in plans}
        try:
            latest = json.loads(read(store, ROOT + "plans.json", 4 * 1024 * 1024) or "{}")
            for key, note in latest.items():
                try:
                    at = epoch(note["updated_at"])
                    if (key, note["revision"]) not in present and not self.future(at=at):
                        plans.append(plan_record(key, note, self._owner(at)))
                except INVALID:
                    self.warnings.add("Invalid plan omitted")
        except INVALID:
            self.warnings.add("Session plans unreadable, using available revisions")
        for event in journal(store, ROOT + "parent-exclusions.jsonl", self.warnings):
            try:
                at = epoch(event["at"])
                if not self.future(at=at):
                    parent.append(parent_record(dict(event, kind="exclusions"), self._owner(at)))
            except INVALID:
                self.warnings.add("Invalid parent exclusion omitted")
        if self.until is not None:
            return  # The old mutable parent state has no reliable timestamp.
        try:
            state = json.loads(read(store, ROOT + "parent-work.json", 512 * 1024) or "{}")
            if not state.get("revision") and not state.get("reason"):
                return
            seen = any(p.get("revision") == state.get("revision") for p in parent) if state.get("revision") else True
            known_reason = not state.get("reason") or any(p.get("reason") == state["reason"] for p in parent)
            if not (seen and known_reason):
                parent.append(parent_record(dict(state, kind="snapshot", at=self.runs[-1][0]), self.run_id))
        except INVALID:
            self.warnings.add("Invalid parent work snapshot omitted")
