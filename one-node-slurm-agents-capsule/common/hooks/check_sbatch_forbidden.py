#!/usr/bin/env python3
"""Block sbatch/salloc submission from inside a Slurm allocation (no nested jobs).

Checked twice: the whole text the v1.0 way (SUBMIT_RE), then every command of the line
(shell_words.py): a second line, a pipeline, $( ), `bash -c`, env/timeout prefixes and
/usr/bin/sbatch included. When a quote or $( ) is left open, or the line cannot be split,
the whole text is also searched at the start of any line.
"""

from __future__ import annotations

import json
import os
import re
import sys

sys.dont_write_bytecode = True  # no __pycache__ beside the hooks (the folder is shared, often read-only)
from shell_words import COMMAND_START, commands, name, unclosed

SUBMIT_RE = re.compile(r"(^|[|;&]\s*)(sbatch|salloc)\b")
SUBMIT = {"sbatch", "salloc"}
SUBMIT_TEXT_RE = re.compile(COMMAND_START + r"(sbatch|salloc)\b", re.MULTILINE)


def _is_submit(command: str) -> bool:
    if SUBMIT_RE.search(command):
        return True
    try:
        if any(name(argv[0]) in SUBMIT for argv in commands(command)):
            return True
        plain = unclosed(command)
    except Exception:  # noqa: BLE001 - fall back to the plain-text search, never let it through
        plain = True
    return plain and bool(SUBMIT_TEXT_RE.search(command))


def main() -> int:
    if not os.environ.get("SLURM_JOB_ID"):
        return 0
    raw = sys.stdin.read()
    command = ""
    try:
        payload = json.loads(raw)
        command = payload.get("tool_input", {}).get("command", raw)
    except json.JSONDecodeError:
        command = raw
    if isinstance(command, list):
        command = " ".join(map(str, command))
    if _is_submit(command):
        print(json.dumps({"decision": "block", "reason": "Cannot submit Slurm jobs from inside a Slurm allocation."}))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
