"""Read-only background notification history. The inbox is writable inside a run.

Keep only public receipt fields, indexed by the exact notification ID. A wake
request, a handoff, a line in the parent's reply and a result read are separate
observations. None proves that a person saw it in the remote UI. Import inbox
locally because it uses obsidian_note.zone, and notes use this module.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import plan_store
import safe_files

NATIVE = "Claude Code task notification"
RELAY = "agentrun notification"
LABELS = {NATIVE: "Claude Code のタスク通知", RELAY: "agentrun の自動通知"}
# The hook's fixed stderr may be recorded without Claude's XML envelope.
WAKE = re.compile(r"agentrun has a background update\. Check the attached hook context\."
                  r"(?: Only if missing, run (?:agent-delegate wait-any --timeout 1|true agentrun-inbox)"
                  r" alone in Bash once for delivery\. Show the receipt once in a normal visible reply"
                  r" and continue the pending work\.)?")
MAX_FILES = 512
MAX_ENTRIES = 8192
INVALID = "Unreadable, unsafe or invalid notification data was omitted"
TRUNCATED = "Notification history exceeded the collection limit; some messages were omitted"
VIA = {"terminal": "端末入力", "hook-stop": "応答終了時のフック", "hook-midturn": "作業中のフック",
       "hook-prompt": "入力時のフック"}
HEADING = re.compile(r"^［([^ ］\r\n]{1,64})(?: [0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2})?］(?:[\r\n]|$)",
                     re.MULTILINE)


def relay_kind(text):
    """Recognise a complete inbox.render heading, never a question mentioning one."""
    import inbox

    heading = HEADING.match(text.lstrip())
    if heading:
        return next((kind for kind, title in inbox.HEADINGS.items() if title == heading[1]), None)
    return None


def relay_parts(text):
    """One terminal paste can include both completion notices and messages from people."""
    import inbox

    if not text.lstrip().startswith("［") or not relay_kind(text):
        return [text]
    # inbox.render quotes heading-like body lines. Only the reserved headings
    # can start a new message, including in a multi-line command or report.
    starts = [m.start() for m in HEADING.finditer(text) if m[1] in inbox.HEADINGS.values()]
    if len(starts) < 2:
        return [text]
    return [text[i:j].strip() for i, j in zip(starts, starts[1:] + [len(text)])]


def native_wake(text):
    if text.startswith("<task-notification>"):
        _, closing, tail = text.partition("</task-notification>")
        return bool(closing and (not tail.strip() or re.fullmatch(
            r"Read the output file to retrieve the result: [^\r\n]+", tail.strip())))
    return WAKE.fullmatch(text) is not None


def notification_label(text):
    """Also recognise pre-upgrade archives where the relay/wake was a User turn."""
    import inbox

    text = text.strip()
    if native_wake(text):
        return NATIVE
    if relay_kind(text) in inbox.BACKGROUND:
        return RELAY
    return None


def _files(run, directory, limit, warnings):
    """List only message IDs, with hard bounds even for an agent-created directory."""
    import inbox

    names = []
    try:
        fd = safe_files.open_dir(run, directory.parts)
        try:
            with os.scandir(fd) as entries:
                for index, entry in enumerate(entries):
                    if index >= MAX_ENTRIES:
                        warnings.add(TRUNCATED)
                        break
                    if entry.name.endswith(".json") and inbox.IDENT.fullmatch(entry.name[:-5]):
                        names.append(entry.name)
        finally:
            os.close(fd)
    except (OSError, safe_files.UnsafePath) as error:
        if not isinstance(error.__cause__, FileNotFoundError):
            warnings.add(INVALID)
    if len(names) > limit:
        warnings.add(TRUNCATED)
    return sorted(names)[-limit:]


def _load(run, relative, limit, warnings):
    try:
        raw = safe_files.read(run / relative, run, limit, single_link=True)
        if len(raw) <= limit:
            value = json.loads(raw.decode("utf-8"))
            if isinstance(value, dict):
                return value
    except FileNotFoundError:  # Optional marker, or a pending message claimed during collection.
        return None
    except (OSError, ValueError, RecursionError) as error:
        if isinstance(error.__cause__, FileNotFoundError):
            return None
    warnings.add(INVALID)
    return None


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _public(message):
    """Project the public fields used by inbox.receipt, without copying the message body."""
    import inbox

    kind = message["kind"]
    name = message.get("delegation")
    if kind == "process" and isinstance(name, str) and inbox.DELEGATION_ID.fullmatch(name):
        # agent-delegate used the process channel when older relays rejected the new kind.
        kind = "delegate"
    row = {"id": message["id"], "kind": kind, "created_at": _iso(message["created_at"])}
    phase, outcome = message.get("phase"), message.get("outcome")
    if kind == "delegate":
        if isinstance(name, str) and (inbox.DELEGATION_ID.fullmatch(name) or re.fullmatch(r"t-[0-9a-f]{20}", name)):
            row["delegation"] = name
            if outcome is None:  # Same fixed prefix as inbox.receipt for older coordinators.
                prefix = re.match(r"^Task (t-[0-9a-f]{20}) (work|review) ([a-z_]{1,24})\b", message["text"])
                if prefix and prefix[1] == name:
                    phase, outcome = prefix[2], prefix[3]
        if phase in ("work", "review"):
            row["phase"] = phase
        if message.get("capability") in ("implementation", "investigation", "documentation", "code_review"):
            row["capability"] = message["capability"]
        number = message.get("review_round")
        if type(number) is int and 0 <= number <= 99:
            row["review_round"] = number
        if group := inbox.review_group(message):
            row.update(review_group=group[0], review_groups=group[1])
        if plan := plan_store.task_plan(message):
            row["plan_id"] = plan
            if message.get("informational") is True:
                row["informational"] = True
    elif kind == "review":
        name = message.get("review_id")
        if isinstance(name, str) and re.fullmatch(r"review-[0-9a-f]{32}", name):
            row["review_id"] = name
    else:
        name = message.get("process")
        if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name):
            row["process"] = name
        for key in ("exit_code", "signal"):
            value = message.get(key)
            if type(value) is int and 0 <= value <= 255:
                row[key] = value
                break
    if outcome in inbox.OUTCOMES or (kind == "process" and outcome in ("exited", "killed")):
        row["outcome"] = outcome
    if type(message.get("result_reminder")) is bool:
        row["result_reminder"] = message["result_reminder"]
    original = message.get("notice_of")
    if isinstance(original, str) and inbox.IDENT.fullmatch(original) and original != row["id"]:
        row["notice_of"] = original
    row["receipt"] = inbox.receipt(dict(row, created_at=message["created_at"]))
    return row


def _ids(mark, key="ids"):
    ids = mark.get(key)
    return {v for v in ids if isinstance(v, str)} if isinstance(ids, list) else set()


def snapshot(run, warnings):
    """Most recent delivered notifications plus the pending queue for one run, in time order."""
    import inbox

    run, live = Path(run), Path("live")
    box = live / "inbox"
    messages = {}
    # Read pending first so a concurrent claim cannot hide a message, then deduplicate by ID.
    for directory, limit in ((box, inbox.PENDING_LIMIT), (box / "delivered", MAX_FILES)):
        for name in _files(run, directory, limit, warnings):
            raw = _load(run, directory / name, inbox.MESSAGE_BYTES, warnings)
            if raw is None or raw.get("kind") in inbox.FROM_USER:
                continue
            message = inbox.checked(raw)
            if not message or message.get("id") != name[:-5] or "created_at" not in message:
                warnings.add(INVALID)
                continue
            row = _public(message)
            row["state"] = "pending"
            if directory != box:
                for key in ("delivered_at", "wake_requested_at"):
                    if key in message:
                        row[key] = _iso(message[key])
                if message.get("via") in VIA:
                    row["via"] = message["via"]
                row["state"] = "delivered" if "delivered_at" in row else "unconfirmed"
            messages[row["id"]] = row
    if not messages:
        return []

    def mark(name):
        return _load(run, live / name, inbox.MARK_BYTES, warnings) or {}

    wake = mark(inbox.WAKE_REQUEST)
    requested, unconfirmed = _ids(wake), _ids(mark(inbox.UNCONFIRMED))
    seen = _ids(mark(inbox.RECEIPTS), "seen")
    progress = _load(run, live / inbox.PROGRESS, 65536, warnings) or {}
    progress = dict(list(progress.items())[-inbox.PROGRESS_LIMIT:])
    for ident, row in messages.items():
        claimed = row["state"] != "pending"
        fields = progress.get(ident)
        fields = fields if isinstance(fields, dict) else {}
        # Results can be read independently, including before the notice leaves the queue.
        for key in ("read", "resolved", "retired", "handoff", "activity", "visible"):
            at = inbox.moment(fields.get(key))
            if at and (claimed or key in ("read", "resolved", "retired")):
                row[key + "_at"] = _iso(at)
        original = fields.get("notice_of")
        if claimed and "retired_at" in row and "delivered_at" not in row:
            row["state"] = "retired"
        if isinstance(original, str) and inbox.IDENT.fullmatch(original) and original != ident:
            row.setdefault("notice_of", original)
        if row.get("result_reminder") is False:
            name = row.get("delegation") or row.get("review_id") or row.get("process")
            if name:
                source = "task" if name.startswith("t-") and row["kind"] == "delegate" else row["kind"]
                recovery = mark(".recovery/" + source + "-" + name)
                generation = recovery.get("generation")
                if (recovery.get("id") == ident and recovery.get("reminded") is False and
                        isinstance(generation, list) and generation[:2] == [source, name]):
                    row["recovered"] = True
        if ident in requested and inbox.moment(wake.get("at")):
            row.setdefault("wake_requested_at", _iso(wake["at"]))
        row["seen"] = claimed and (ident in seen or "visible_at" in row)
        if claimed and ident in unconfirmed:
            # Like inbox.acknowledged, an earlier read cannot confirm a later terminal paste.
            handoff = inbox.moment(fields.get("handoff"))
            acknowledged = handoff and any(inbox.moment(fields.get(key)) >= handoff
                                           for key in ("activity", "visible", "read", "resolved"))
            if not acknowledged:
                row["state"] = "unconfirmed"
    return sorted(messages.values(), key=lambda item: (item["created_at"], item["id"]))


def describe(item):
    """Compact, fixed vocabulary for a line following the public receipt."""
    state = item.get("state")
    labels = [{"pending": "配信待ち", "delivered": "配信済み", "retired": "配信前に追跡終了"}.get(state, "配信未確認")]
    via = item.get("via")
    if isinstance(via, str) and via in VIA:
        labels[0] += "（" + VIA[via] + "）"
    if item.get("wake_requested_at"):
        labels.append("自動復帰を要求")
    if item.get("recovered"):
        labels.append("通知を復旧")
    if item.get("result_reminder"):
        labels.append("再通知")
    if item.get("seen"):
        labels.append("親の応答に通知行あり")
    elif item.get("activity_at"):
        labels.append("親の次のフックを確認")
    if item.get("read_at"):
        labels.append("結果取得済み")
    if item.get("resolved_at"):
        labels.append("対応済み")
    if item.get("retired_at") and state != "retired":
        labels.append("追跡終了")
    return "、".join(labels)
