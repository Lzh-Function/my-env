"""Convert native transcripts into Markdown snapshots and a local SQLite index."""

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import html
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import stat
import sys
import tempfile

import safe_files
from sessions import AGY_REQUEST


ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
PROVIDERS = ("codex", "claude", "antigravity")
RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
SECTION_HEAD = re.compile(r"^## (?:Session: |Review: |Archive notes$)", re.MULTILINE)
SESSION_ROLE = re.compile(r"## Session: .* \((worker|reviewer), (?:codex|claude|antigravity)\)\n")
AGY_LOGS = ".gemini/antigravity-cli/brain/*/.system_generated/logs"
TURN_STAMP = re.compile(r"^### (?:User|Assistant) · (\S+)$", re.MULTILINE)
# A session log line: "- 2026-11-20 16:40 <what the turn did>" (the time in AGENTRUN_TIMEZONE).
LOG_LINE = re.compile(r"^-\s*(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2})\s+(.+?)\s*$")
# The heads export_run writes: a session or review heading is followed by its metadata fence.
SESSION_HEAD_LINE = re.compile(r"## Session: .* \((?:worker|reviewer), (?:codex|claude|antigravity)\)\n\n`{3,}json\n")
REVIEW_HEAD_LINE = re.compile(r"## Review: [^\n]*\n\n`{3,}json\n")
NOTES_HEAD_LINE = re.compile(r"## Archive notes\n\n- ")
DETAIL_OPEN = re.compile(r"<details>\n<summary>[^\n]*</summary>\n\n(`{3,})[^`\n]*\n")
REVIEW_FILE_OPEN = re.compile(r"### (?:conversation\.md|review_findings\.json|response\.json)\n\n(`{3,})(?:json|markdown)\n")
SESSION_LOG_LIMIT = 16 * 1024 * 1024  # bytes of live/session_log.md read (the agent writes it)
RUN_FILE_LIMIT = 64 * 1024 * 1024  # bytes of any other file of a run folder read here


def run_file(run, rel, limit=RUN_FILE_LIMIT):
    """The text of run/rel, read without following symbolic links (the agent can write the run folder).

    None when it is missing, is a link or not a regular file anywhere on the way, or cannot be read.
    """
    try:
        raw = safe_files.read(Path(run) / rel, run, limit)
    except (OSError, ValueError):
        return None
    return raw[:limit].decode("utf-8", errors="replace")


def parse_session_log(text):
    """Session log text as [{"time", "text"}]; a line without a time keeps time None."""
    lines = []
    for line in ANSI.sub("", text).splitlines():
        line = line.strip()
        if not line:
            continue
        match = LOG_LINE.match(line)
        if match:
            lines.append({"time": match.group(1).replace("T", " "), "text": match.group(2)})
        elif line.startswith(("- ", "* ")):
            lines.append({"time": None, "text": line[2:].strip()})
    return lines


def session_log(run):
    """The run's live/session_log.md as [{"time", "text"}]; a line without a time keeps time None."""
    return parse_session_log(run_file(run, "live/session_log.md", SESSION_LOG_LIMIT) or "")


def history_root():
    configured = os.environ.get("AGENTRUN_HISTORY_DIR")
    return (Path(configured).expanduser() if configured else Path.home() / ".agentrun/history").resolve()


def archive_key(parent, run_id):
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("Invalid run ID for history archive")
    # The same timestamp-based run ID can occur in different projects.
    project = hashlib.sha256(str(parent.resolve()).encode("utf-8")).hexdigest()[:16]
    return f"{run_id}-{project}"


def atomic_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".history-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        Path(name).replace(path)
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def staged_files(files):
    """Write each (path, text) of files to a temporary file beside it; the context value replaces
    them all. Temporary files left (on an error) are removed."""
    names = []
    try:
        for path, text in files:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix=".history-", dir=path.parent)
            names.append((name, path))
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(text)

        def replace_all():
            for name, path in names:
                Path(name).replace(path)
        yield replace_all
    finally:
        for name, _ in names:
            Path(name).unlink(missing_ok=True)


def open_transcript(path, root=None):
    """A text stream of a transcript. With root, no step below root (the file included) may be a
    symbolic link and the file must be a regular one: the agent can write its session store."""
    if root is None:
        return Path(path).open(encoding="utf-8")
    relative = Path(os.path.normpath(path)).relative_to(os.path.normpath(root)).parts
    if not relative or ".." in relative:
        raise safe_files.UnsafePath(f"{path} is not inside {root}")
    parent = safe_files.open_dir(Path(root), relative[:-1])
    try:
        descriptor = os.open(relative[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except FileNotFoundError:
        raise
    except OSError as error:
        raise safe_files.UnsafePath(f"{Path(path).name}: a symbolic link or not a regular file") from error
    finally:
        os.close(parent)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise safe_files.UnsafePath(f"{Path(path).name}: not a regular file")
    return os.fdopen(descriptor, encoding="utf-8")


def records(path, warnings, root=None):
    """Read the entire transcript. A record that is not JSON (a torn line, or one an interrupted
    write left joined to the next) or not an object is left out with a warning; the rest is kept."""
    skipped = []
    with open_transcript(path, root) as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError:
                if not line.endswith("\n"):
                    warnings.add(f"{path.name}:{number}: incomplete final record omitted")
                    break
                skipped.append(number)
                continue
            if not isinstance(record, dict):
                skipped.append(number)
                continue
            yield record
    if skipped:
        shown = ", ".join(map(str, skipped[:5])) + (", …" if len(skipped) > 5 else "")
        warnings.add(f"{path.name}: {len(skipped)} invalid JSONL record(s) omitted (line {shown})")


def text_content(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if not isinstance(item, dict):
                continue
            if item.get("type") in ("text", "input_text", "output_text"):
                parts.append(str(item.get("text", "")))
            elif item.get("type") in ("image", "input_image", "output_image", "audio"):
                parts.append("[Non-text content: see the original transcript.]")
        return "\n".join(parts)
    return json.dumps(value, ensure_ascii=False, indent=2)


def clean(text):
    return ANSI.sub("", str(text)).replace("\x00", "")


def fence(text, language="text"):
    text = clean(text)
    width = max([2, *(len(m.group()) for m in re.finditer(r"`+", text))]) + 1
    mark = "`" * width
    return f"{mark}{language}\n{text.rstrip()}\n{mark}\n"


def detail(label, text, language="text"):
    return f"\n<details>\n<summary>{html.escape(clean(label))}</summary>\n\n{fence(text, language)}\n</details>\n"


def thinking(stamp, text):
    """The model's visible reasoning, kept as its own folded detail (never a conversation turn)."""
    return detail(f"Thinking · {stamp}", text)


def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2)


def within(path, root):
    return path.resolve().is_relative_to(root.resolve())


def inside(path, root):
    """Whether path lies under root by its name alone (.. collapsed, links not followed)."""
    path, root = os.path.normpath(path), os.path.normpath(root)
    return path != root and Path(path).is_relative_to(root)


def companion_output(value, run, store, warnings):
    """Resolve only persisted run files, never arbitrary paths from a transcript.

    The scratch folders and the session store are the agent's to write, so no step of the path
    below them may be a symbolic link (one could point anywhere on the host)."""
    name = str(value).strip()
    mappings = (("/home/sandbox/.reviewer/claude/.claude/projects/", store / ".claude/projects"),
                ("/reviewer-sessions/claude/.claude/projects/", store / ".claude/projects"),
                ("/home/sandbox/.claude/projects/", store / ".claude/projects"),
                ("/scratch/", run / "scratch"), ("/runs/", run))
    path = Path(name)
    for prefix, root in mappings:
        if name.startswith(prefix):
            path = root / name[len(prefix):]
            break
    roots = [root for root in (store, run / "scratch", run / "reviews/runtime/claude/scratch")
             if path.is_absolute() and inside(path, root)]
    if not roots:
        warnings.add("An external tool output is outside persisted session/scratch storage")
        return "[External output was not archived: outside persisted storage.]"
    root = roots[0]
    path = Path(os.path.normpath(path))
    if root != store and not safe_files.no_links(root, run):
        warnings.add(f"Companion output folder is a symbolic link; not archived: {path.name}")
        return f"[Companion output was not archived (a symbolic link): {path.name}]"
    if not path.exists() and not path.is_symlink():
        warnings.add(f"Missing companion output: {path.name}")
        return f"[Companion output is missing: {path.name}]"
    if path.suffix == ".jsonl":
        return f"[Subagent transcript is stored separately: {path.name}]"
    try:
        raw = safe_files.read(path, root)
    except FileNotFoundError:
        warnings.add(f"Missing companion output: {path.name}")
        return f"[Companion output is missing: {path.name}]"
    except (OSError, ValueError):
        warnings.add(f"Companion output is a symbolic link or not a regular file; not archived: {path.name}")
        return f"[Companion output was not archived (a symbolic link or not a regular file): {path.name}]"
    try:
        return raw.decode("utf-8")
    except UnicodeError:
        warnings.add(f"Non-text companion output: {path.name}")
        return f"[Non-text companion output: {path.name}]"


def turn(entries, role, stamp, text):
    """One message as Markdown; with entries (a list), also kept as ("turn", role, stamp, text)."""
    text = clean(text)
    if entries is not None:
        entries.append(("turn", role, str(stamp or ""), text.strip()))
    return f"\n### {role} · {stamp}\n\n{text}\n"


def tool_call(entries, name, stamp, arguments):
    """Keep a tool call as ("tool", name, stamp, its arguments) when entries are collected."""
    if entries is not None:
        entries.append(("tool", str(name), str(stamp or ""), arguments))


def codex_transcript(path, warnings, entries=None, root=None):
    """(metadata, Markdown) of a Codex rollout. With entries (a list), every message and tool call is
    also added to it as a tuple (see turn, tool_call); with root, the file is read without following links."""
    metadata = {}; calls = {}; has_messages = False
    for record in records(path, warnings, root):
        payload = record.get("payload", {})
        if not isinstance(payload, dict):
            continue
        if record.get("type") == "session_meta":
            metadata = {k: payload[k] for k in (
                "id", "session_id", "timestamp", "cli_version", "cwd", "git", "source", "originator",
                "history_mode", "parent_thread_id", "forked_from_id", "history_base") if k in payload}
        if record.get("type") == "response_item":
            if payload.get("role") in ("user", "assistant") and payload.get("type", "message") == "message":
                has_messages = True
            if payload.get("type") in ("function_call", "custom_tool_call"):
                calls[payload.get("call_id")] = payload.get("name", "tool")
    if metadata.get("history_base"):
        warnings.add(f"{path.name}: this transcript references earlier paginated/forked history")
    parts = []; seen = set()
    for record in records(path, warnings, root):
        payload = record.get("payload", {})
        if not isinstance(payload, dict):
            continue
        typ = payload.get("type")
        if record.get("type") == "response_item":
            if typ in ("message", None) and payload.get("role") in ("user", "assistant"):
                if payload.get("phase") == "analysis" or payload.get("channel") == "analysis":
                    text = text_content(payload.get("content", []))
                    if text.strip():
                        parts.append(thinking(record.get("timestamp", ""), text))
                    continue
                text = text_content(payload.get("content", []))
                key = ("message", payload.get("id")) if payload.get("id") else None
                if text.strip() and (key is None or key not in seen):
                    parts.append(turn(entries, payload["role"].title(), record.get("timestamp", ""), text))
                    seen.add(key)
            elif typ == "reasoning":
                # Codex keeps the reasoning itself encrypted; only its readable summary, if any, is kept.
                texts = [item.get("text", "") for key in ("summary", "content")
                         for item in payload.get(key) or [] if isinstance(item, dict)
                         and item.get("type") in ("summary_text", "reasoning_text", "text")]
                text = "\n\n".join(t for t in texts if isinstance(t, str) and t.strip())
                if text:
                    parts.append(thinking(record.get("timestamp", ""), text))
            elif typ in ("function_call", "custom_tool_call"):
                key = ("call", payload.get("call_id"))
                if key in seen:
                    continue
                seen.add(key)
                value = payload.get("arguments", payload.get("input", ""))
                tool_call(entries, payload.get("name", "tool"), record.get("timestamp", ""), text_content(value))
                parts.append(detail(f"Tool call: {payload.get('name', 'tool')} · {payload.get('call_id', '')} · {record.get('timestamp', '')}",
                                    text_content(value)))
            elif typ in ("function_call_output", "custom_tool_call_output"):
                parts.append(detail(f"Tool result: {calls.get(payload.get('call_id'), 'tool')} · {payload.get('call_id', '')} · {record.get('timestamp', '')}",
                                    text_content(payload.get("output", ""))))
        elif record.get("type") == "event_msg":
            item = payload.get("item", {})
            if typ == "item_completed" and isinstance(item, dict):
                kind = item.get("type")
                if kind == "CommandExecution":
                    fields = {k: item[k] for k in ("id", "command", "cwd", "exit_code", "status", "duration", "process_id") if k in item}
                    if record.get("timestamp"):
                        fields["timestamp"] = record["timestamp"]
                    body = json_text(fields)
                    # Newer CLI versions keep only aggregated output. Older ones
                    # can retain more text here than in the formatted tool result.
                    separate = any(isinstance(item.get(k), str) and item[k] for k in ("stdout", "stderr"))
                    if separate:
                        for key in ("stdout", "stderr"):
                            if isinstance(item.get(key), str):
                                body += f"\n\n{key}:\n{item[key]}"
                    else:
                        body += "\n\nCombined output:\n" + str(item.get("aggregated_output") or item.get("formatted_output") or "")
                    parts.append(detail(f"Command execution · {item.get('id', '')}", body))
                elif kind == "FileChange":
                    parts.append(detail("File changes", json_text({k: item[k] for k in ("changes", "status", "stdout", "stderr") if k in item}), "json"))
            elif not has_messages and typ in ("user_message", "agent_message"):
                role = "User" if typ == "user_message" else "Assistant"
                text = payload.get("message", "")
                if isinstance(text, str) and text.strip():
                    parts.append(turn(entries, role, record.get("timestamp", ""), text))
        elif record.get("type") == "compacted":
            parts.append("\n_Context compacted; original records above remain part of this archive._\n")
    return metadata, "".join(parts)


def claude_transcript(path, run, store, warnings, entries=None):
    """(metadata, Markdown) of a Claude Code transcript in the session store `store` (read without
    following links below it). With entries, messages and tool calls are also collected there."""
    metadata = {}; parts = []; seen = set(); calls = {}
    for record in records(path, warnings, store):
        if record.get("type") not in ("user", "assistant"):
            continue
        for key in ("sessionId", "version", "cwd", "gitBranch", "agentId", "isSidechain"):
            if key in record:
                metadata[key] = record[key]
        message = record.get("message", {})
        if not isinstance(message, dict):
            continue
        role = message.get("role", record["type"])
        content = message.get("content", [])
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if not isinstance(content, list):
            continue
        for index, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            key = (record.get("uuid"), index)
            if record.get("uuid") and key in seen:
                continue
            seen.add(key)
            typ = block.get("type")
            if typ == "text" and role in ("user", "assistant") and not record.get("isMeta"):
                text = block.get("text", "")
                if isinstance(text, str) and text.strip():
                    parts.append(turn(entries, role.title(), record.get("timestamp", ""), text))
            elif typ == "thinking" and isinstance(block.get("thinking"), str) and block["thinking"].strip():
                parts.append(thinking(record.get("timestamp", ""), block["thinking"]))
            elif typ == "tool_use":
                ident = block.get("id", "")
                calls[ident] = block.get("name", "tool")
                tool_call(entries, calls[ident], record.get("timestamp", ""), json_text(block.get("input", {})))
                parts.append(detail(f"Tool call: {calls[ident]} · {ident} · {record.get('timestamp', '')}", json_text(block.get("input", {})), "json"))
            elif typ == "tool_result":
                ident = block.get("tool_use_id", "")
                text = text_content(block.get("content", ""))
                result = record.get("toolUseResult")
                body = f"is_error: {block.get('is_error', 'unknown')}\n\n{text}"
                if isinstance(result, dict):
                    for name in ("stdout", "stderr"):
                        if isinstance(result.get(name), str) and result[name] != text:
                            body += f"\n\n{name}:\n{result[name]}"
                    extra = {k: result[k] for k in ("interrupted", "backgroundTaskId", "status", "structuredPatch", "filePath", "outputFile") if k in result}
                    if extra:
                        body += "\n\nStructured result:\n" + json_text(extra)
                    if result.get("outputFile"):
                        body += "\n\nCompanion output:\n" + companion_output(result["outputFile"], run, store, warnings)
                # Large synchronous tool results can refer to a spilled file.
                for name in re.findall(r"(?im)^\s*(?:Full output saved to|Output saved to):\s*(/[^\r\n<]+)", text):
                    body += "\n\nFull output:\n" + companion_output(name, run, store, warnings)
                parts.append(detail(f"Tool result: {calls.get(ident, 'tool')} · {ident} · {record.get('timestamp', '')}", body))
    return metadata, "".join(parts)


AGY_TIMES = re.compile(r"^(?:Created At|Completed At): .*\n?", re.MULTILINE)


def antigravity_transcript(path, warnings, entries=None, root=None):
    """agy's transcript log: one JSON object per step, in step order.

    USER_INPUT steps are what the person (or agentrun's launch prompt) sent, and
    PLANNER_RESPONSE steps are the model's thinking, reply and the tools it called. Each tool's
    result is a later step of its own (GENERIC, status ERROR when it failed), in the
    order the calls were made.
    """
    metadata = {"conversation_id": path.parents[2].name, "transcript": path.name}
    parts, pending = [], []
    for record in records(path, warnings, root):
        kind = str(record.get("type", "STEP"))
        stamp = record.get("created_at", "")
        step = record.get("step_index", "")
        content = record.get("content") if isinstance(record.get("content"), str) else ""
        if isinstance(record.get("model"), str):
            metadata.setdefault("model", record["model"])
        if kind == "USER_INPUT":
            found = AGY_REQUEST.search(content)
            text = found.group(1) if found else content
            if record.get("source") not in (None, "USER_EXPLICIT"):
                metadata.setdefault("started_by", record.get("source"))
            if text.strip():
                parts.append(turn(entries, "User", stamp, text))
        elif kind == "PLANNER_RESPONSE":
            if isinstance(record.get("thinking"), str) and record["thinking"].strip():
                parts.append(thinking(stamp, record["thinking"]))
            if content.strip():
                parts.append(turn(entries, "Assistant", stamp, content))
            for call in record.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                name = str(call.get("name", "tool"))
                pending.append(name)
                tool_call(entries, name, stamp, json_text(call.get("args", {})))
                parts.append(detail(f"Tool call: {name} · {step} · {stamp}",
                                    json_text(call.get("args", {})), "json"))
        elif kind == "GENERIC":
            name = pending.pop(0) if pending else "tool"
            failed = record.get("status") == "ERROR"
            body = AGY_TIMES.sub("", content).strip()
            if failed and record.get("error") and record["error"] not in body:
                body = str(record["error"]) + ("\n\n" + body if body else "")
            parts.append(detail(f"Tool result: {name} · {step} · {stamp}", f"is_error: {failed}\n\n{body}"))
        elif kind == "SYSTEM_MESSAGE":
            # Reminders agy adds on its own; the model reads them, the person did not write them.
            parts.append(detail(f"System message · {step} · {stamp}", content))
        else:
            body = {k: v for k, v in record.items() if k not in ("type", "created_at", "thinking")}
            parts.append(detail(f"Tool result: {kind.lower()} · {step} · {stamp}", json_text(body), "json"))
    return metadata, "".join(parts)


def antigravity_logs(directory):
    """One transcript per agy conversation: the full log when it was written, else the short one."""
    found = []
    for logs in sorted(directory.glob(AGY_LOGS)):
        for name in ("transcript_full.jsonl", "transcript.jsonl"):
            if (logs / name).is_file():
                found.append(logs / name)
                break
    return found


def native_paths(directory, provider):
    """The CLI's own transcript files in a session store."""
    if provider == "codex":
        return sorted({*directory.glob(".codex/sessions/**/*.jsonl"),
                       *directory.glob(".codex/archived_sessions/**/*.jsonl")})
    if provider == "antigravity":
        return antigravity_logs(directory)
    return sorted(directory.glob(".claude/projects/**/*.jsonl"))


@contextmanager
def archive_lock(directory):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / ".lock").open("a") as lock:
        os.chmod(lock.name, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def started(section):
    """The earliest message time in an archived session section (None if it has none)."""
    moments = []
    for stamp in TURN_STAMP.findall(section):
        try:
            moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            continue
        moments.append(moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc))
    return min(moments) if moments else None


REVIEW_FILE_NEXT = re.compile(r"\n(?:### (?:conversation\.md|review_findings\.json|response\.json)\n|## Review: |## Archive notes\n)")


def block_end(markdown, position):
    """The end of the folded block or review file that export_run wrote at position (a line start),
    or None when the text there only looks like one.

    fence() makes the mark longer than any run of backticks in the content, so in what the
    exporter wrote the first line holding just the mark is the close. A message is written as it
    is, so its own <details> (a GitHub-style fold, or one left open) may share the opening; it is
    taken for a block only when that first close is followed by exactly what the exporter writes
    next. Otherwise nothing is skipped, and the lines are read one by one as before.
    """
    if markdown.startswith("<details>\n", position):
        opened = DETAIL_OPEN.match(markdown, position)
        if opened:
            ending = "\n" + opened.group(1) + "\n"
            close = markdown.find(ending, opened.end() - 1)
            after = "\n</details>\n"
            if close >= 0 and markdown.startswith(after, close + len(ending)):
                return close + len(ending) + len(after)
    elif markdown.startswith("### ", position):
        opened = REVIEW_FILE_OPEN.match(markdown, position)
        if opened:
            ending = "\n" + opened.group(1) + "\n"
            close = markdown.find(ending, opened.end() - 1)
            if close >= 0:
                end = close + len(ending)
                if end == len(markdown) or REVIEW_FILE_NEXT.match(markdown, end):
                    return end
    return None


def section_starts(markdown):
    """Where the sections of an archive (## Session / ## Review / ## Archive notes) begin.

    A line is a section head only in the form export_run writes it (a session or review heading
    followed by its metadata fence; the notes heading followed by a list), and never inside a
    tool call, tool result, thinking block or review file the exporter folded (block_end). So a
    tool output that prints an archive, or a bare heading in a message, is not taken for a
    section. A message that quotes a whole section head (the heading, a blank line and a json
    fence) still is: messages are written as they are, as in earlier archives.
    """
    starts = []
    position, size = 0, len(markdown)
    while position < size:  # position is always at the start of a line
        end = block_end(markdown, position)
        if end is not None:
            position = end
            continue
        if markdown.startswith("## ", position) and (
                SESSION_HEAD_LINE.match(markdown, position) or REVIEW_HEAD_LINE.match(markdown, position)
                or NOTES_HEAD_LINE.match(markdown, position)):
            starts.append(position)
        newline = markdown.find("\n", position)
        if newline < 0:
            break
        position = newline + 1
    return starts


def detail_spans(markdown):
    """[(start, end)] of the archive's folded blocks (tool calls, tool results, thinking), whose
    contents may quote anything, messages of an archive included."""
    spans, position = [], 0
    for opened in re.finditer(r"(?m)^<details>\n", markdown):
        if opened.start() < position:
            continue
        end = block_end(markdown, opened.start())
        if end is None:
            continue
        position = end
        spans.append((opened.start(), end))
    return spans


def outside_details(matches, markdown):
    """The regular expression matches that do not start inside a folded block of markdown."""
    spans = detail_spans(markdown)
    return [m for m in matches if not any(start <= m.start() < end for start, end in spans)]


def chronological(markdown):
    """Put the session sections of an archive in the order they started.

    Transcript files are found by name (Claude names them with random UUIDs), so a resumed
    conversation could read newest session first. Worker sessions stay before reviewer
    sessions; sessions without any message time keep their place at the end of their group.
    """
    heads = section_starts(markdown)
    sessions = []
    for index, start in enumerate(heads):
        role = SESSION_ROLE.match(markdown, start)
        if not role:
            break  # reviews and notes follow all sessions
        end = heads[index + 1] if index + 1 < len(heads) else len(markdown)
        sessions.append((role.group(1), markdown[start:end]))
    later = (SESSION_ROLE.match(markdown, start) for start in heads[len(sessions):])
    if len(sessions) < 2 or any(later):
        return markdown  # a message line looked like a heading: leave the archive as it is
    never = datetime.max.replace(tzinfo=timezone.utc)
    ordered = sorted(enumerate(sessions), key=lambda item: (
        item[1][0] != "worker", started(item[1][1]) or never, item[0]))
    if [index for index, _ in ordered] == list(range(len(sessions))):
        return markdown
    begin, end = heads[0], heads[0] + sum(len(text) for _, text in sessions)
    body = "".join(text if text.endswith("\n") else text + "\n" for _, (_, text) in ordered)
    return markdown[:begin] + body + markdown[end:]


def export_run(run, data, store):
    """Archive all native sessions, including subagents and /new sessions in a run."""
    archive_id = archive_key(run.parent, data["run_id"])
    root = history_root()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = root / "runs" / archive_id
    with archive_lock(target):
        warnings = set(); transcript_metadata = []; parts = []
        if data["agent"] not in PROVIDERS:
            raise ValueError("Unsupported agent for history export")
        paths = [(p, data["agent"], "worker", store) for p in native_paths(store, data["agent"])]
        for provider in PROVIDERS:
            reviewer_store = store / "reviewers" / provider
            paths.extend((p, provider, "reviewer", reviewer_store) for p in native_paths(reviewer_store, provider))
        archived = 0
        for path, provider, role, native_store in paths:
            # The session store is the CLI's home in the container: a transcript there may be a
            # symbolic link, or broken. Such a file is left out with a note; the others are kept.
            if not inside(path, store) or not safe_files.no_links(path, store):
                warnings.add(f"{path.name}: a symbolic link in the session store; not archived")
                continue
            name = path.stem
            try:
                if provider == "codex":
                    metadata, body = codex_transcript(path, warnings, root=native_store)
                elif provider == "antigravity":
                    metadata, body = antigravity_transcript(path, warnings, root=native_store)
                    name = metadata["conversation_id"]
                else:
                    metadata, body = claude_transcript(path, run, native_store, warnings)
            except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
                # A broken file (UnicodeError, a link: safe_files.UnsafePath, records of another shape)
                warnings.add(f"{path.name}: could not be read; not archived ({error})")
                continue
            archived += 1
            metadata["file"] = str(path.relative_to(store))
            metadata.update(provider=provider, role=role)
            transcript_metadata.append(metadata)
            parts.append(f"\n## Session: {name} ({role}, {provider})\n\n{fence(json_text(metadata), 'json')}{body}")
        reviews = []
        # The run folder is /runs in the container: every file of it is read without following links.
        directories = [*(run / "reviews").glob("review-*"), *(run / "reviews").glob("thread-*/review-*")]
        for directory in sorted(directories, key=lambda d: d.name):
            if not safe_files.no_links(directory, run) or not directory.is_dir():
                continue
            raw = run_file(run, directory.relative_to(run) / "state.json")
            if raw is None:
                continue
            try:
                state = json.loads(raw)
            except ValueError:
                state = None
            if not isinstance(state, dict):
                warnings.add(f"{directory.name}/state.json is not a JSON object; review left out")
                continue
            review = {k: state.get(k) for k in ("review_id", "review_thread_id", "round", "provider",
                      "session_id", "status", "target_id", "verdict", "error")}
            reviews.append(review)
            parts.append(f"\n## Review: {directory.name}\n\n{fence(json_text(review), 'json')}")
            for name in ("conversation.md", "review_findings.json", "response.json"):
                text = run_file(run, directory.relative_to(run) / name)
                if text is not None:
                    parts.append(f"\n### {name}\n\n" + fence(text, "json" if name.endswith(".json") else "markdown"))
        info = {k: data[k] for k in ("run_id", "agent", "repo", "mode", "session_key", "parent_run_id") if k in data}
        title_lines = (run_file(run, "artifacts/run_title.txt", 64 * 1024) or "").strip().splitlines()
        if title_lines:  # else the agent has not written a title (yet)
            info["title"] = title_lines[0]
        info.update(archive_id=archive_id, run_parent=str(run.parent.resolve()),
                    launcher_cwd=data.get("launcher_cwd"),
                    archived_at=datetime.now(timezone.utc).isoformat(), archive_host=socket.gethostname(),
                    transcripts=transcript_metadata, reviews=reviews, warnings=sorted(warnings))
        # The agent's own one-line summaries of its turns (written for the session log hook),
        # read once: the copy is exactly what was parsed.
        log_text = run_file(run, "live/session_log.md", SESSION_LOG_LIMIT) or ""
        log = parse_session_log(log_text)
        staged = []  # (path, text): written aside, and put in place only with the index row
        if log:
            info["session_log"] = log
            staged.append((target / "session_log.md", log_text))
        markdown = "# Conversation archive\n\n" + fence(json_text({k: v for k, v in info.items() if k not in ("transcripts", "session_log")}), "json")
        markdown += "".join(parts) if parts else "\nNo persisted conversation records were found.\n"
        markdown = chronological(markdown)
        if warnings:
            markdown += "\n## Archive notes\n\n" + "".join(f"- {clean(w)}\n" for w in sorted(warnings))
        markdown_path = target / "conversation.md"
        staged += [(markdown_path, markdown), (target / "metadata.json", json_text(info) + "\n")]
        database = root / "index.sqlite3"
        # A save that fails anywhere here leaves the previous archive as it was: the files are
        # written aside first, and replaced inside the index transaction (rolled back on error).
        with staged_files(staged) as replace_all, sqlite3.connect(database, timeout=30) as db:
            os.chmod(database, 0o600)
            db.execute("""CREATE TABLE IF NOT EXISTS conversations (
                archive_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, run_parent TEXT NOT NULL,
                agent TEXT NOT NULL, repo TEXT NOT NULL, launcher_cwd TEXT,
                session_key TEXT NOT NULL, markdown_path TEXT NOT NULL,
                metadata_json TEXT NOT NULL, markdown TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            db.execute("""INSERT INTO conversations (
                archive_id, run_id, run_parent, agent, repo, launcher_cwd, session_key,
                markdown_path, metadata_json, markdown, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(archive_id) DO UPDATE SET
                launcher_cwd=excluded.launcher_cwd,
                markdown_path=excluded.markdown_path, metadata_json=excluded.metadata_json,
                markdown=excluded.markdown, updated_at=excluded.updated_at""",
                (archive_id, data["run_id"], info["run_parent"], data["agent"], data["repo"],
                 info["launcher_cwd"], data["session_key"], str(markdown_path),
                 json_text(info), markdown, info["archived_at"]))
            replace_all()
        # "empty" also when every transcript found was left out (the warnings say why).
        status = {"status": "success" if archived or reviews else "empty", "archive_host": info["archive_host"],
                  "archive_id": archive_id,
                  "markdown": str(markdown_path), "database": str(database),
                  "transcripts": archived, "warnings": sorted(warnings)}
        write_status(run, status)
        return status


def write_status(run, value):
    """live/history_export.json of the run, written without following links (the agent can write live/)."""
    try:
        safe_files.write(Path(run) / "live/history_export.json", json_text(value) + "\n", run)
    except (OSError, ValueError) as error:
        print(f"注意: {run}/live/history_export.json に保存の状態を書けませんでした（{error}）", file=sys.stderr)
