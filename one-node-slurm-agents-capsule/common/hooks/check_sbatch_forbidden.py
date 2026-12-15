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
from shell_words import COMMAND_START, guard_command, name, refused

SUBMIT_RE = re.compile(r"(^|[|;&]\s*)(sbatch|salloc)\b")
SUBMIT = {"sbatch", "salloc"}
SUBMIT_TEXT_RE = re.compile(COMMAND_START + r"(sbatch|salloc)\b", re.MULTILINE)


def _is_submit(command: str) -> bool:
    return refused(command, (SUBMIT_RE,), lambda argv: name(argv[0]) in SUBMIT, SUBMIT_TEXT_RE)


def check(raw: str) -> int:
    if not os.environ.get("SLURM_JOB_ID"):
        return 0
    command = guard_command(raw)
    if _is_submit(command):
        print(json.dumps({"decision": "block", "reason": "Cannot submit Slurm jobs from inside a Slurm allocation."}))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(check(sys.stdin.read()))
