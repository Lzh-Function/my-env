#!/usr/bin/env python3
"""Append a command event and update live status for an agent run.

It also runs the session log's mid-turn check (session_log.midturn): waiting messages from the run's
inbox, and a progress line in a long turn, without starting another hook process for every command.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def command_fields(raw: str) -> dict:
    """Pick only the tool name and command from a hook payload.

    The full payload is not logged: PostToolUse payloads carry the tool's output
    (e.g. the result of `env`), which could copy secret values into /runs.
    """
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {"command": raw.strip()}
    if not isinstance(payload, dict):
        return {}
    command = payload.get("tool_input", {}).get("command", "")
    if not isinstance(command, str):
        command = " ".join(map(str, command))
    return {"tool": payload.get("tool_name", ""), "command": command}


def main() -> int:
    run_dir = Path(os.environ.get("AGENTRUN_DIR", "/runs"))
    live_dir = run_dir / "live"
    live_dir.mkdir(parents=True, exist_ok=True)

    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        payload = None
    event = {
        "ts": utc_now(),
        "event": "command",
        **command_fields(raw),
    }

    with (live_dir / "command_log.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")

    status = {
        "status": "running",
        "updated_at": utc_now(),
        "last_event": "command",
    }
    (live_dir / "status.json").write_text(
        json.dumps(status, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (live_dir / "heartbeat.txt").write_text(utc_now() + "\n", encoding="utf-8")
    # Antigravity's PostToolUse cannot answer; it runs the check before each model call instead.
    if isinstance(payload, dict) and payload.get("agent") != "antigravity":
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import session_log

        receipts = []
        reason = session_log.midturn(payload, receipts)
        if reason:
            session_log.emit({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": reason}},
                             receipts)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

