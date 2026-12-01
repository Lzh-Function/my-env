#!/usr/bin/env python3
"""Slurm queries the Slurm backend shares (the core keeps only backend-neutral helpers)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Core modules (sessions, common_util, ...) live in runtime/agentrun.
CORE = Path(__file__).resolve().parents[2] / "agentrun"
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

from common_util import query  # noqa: E402


def squeue_running(fields):
    """squeue output for the user's running jobs, in the given --format."""
    return query(["squeue", "--noheader", "--user", str(os.getuid()), "--states=RUNNING", "--format=" + fields])
