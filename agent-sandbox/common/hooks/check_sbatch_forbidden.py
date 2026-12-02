#!/usr/bin/env python3
"""Block sbatch/salloc submission from inside a Slurm allocation (no nested jobs).

Every command of the line is checked (shell_words.py): a second line, a pipeline, $( ),
`bash -c`, env/timeout prefixes and /usr/bin/sbatch included. When a quote or $( ) is left
open, the whole text is also searched the plain way.
"""

from __future__ import annotations

import json
import os
import re
import sys

from shell_words import COMMAND_START, command_text, commands, name, unclosed

SUBMIT = {"sbatch", "salloc"}
SUBMIT_TEXT_RE = re.compile(COMMAND_START + r"(sbatch|salloc)\b", re.MULTILINE)


def main() -> int:
    if not os.environ.get("SLURM_JOB_ID"):
        return 0
    raw = sys.stdin.read()
    reason = "Cannot submit Slurm jobs from inside a Slurm allocation."
    try:
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = raw
        command = command_text(payload)
        blocked = any(name(argv[0]) in SUBMIT for argv in commands(command)) or \
            (unclosed(command) and bool(SUBMIT_TEXT_RE.search(command)))
    except Exception as error:  # noqa: BLE001 - an unreadable call is refused, never let through
        reason = f"sbatch を確かめるフックがこの呼び出しを読めなかったので止めました（{type(error).__name__}）。"
        blocked = True
    if blocked:
        print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
