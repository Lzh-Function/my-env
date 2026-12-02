#!/usr/bin/env python3
"""Retired: no longer registered for any agent; does nothing.

It used to add a worktree at ../<branch> after `git checkout -b` / `git switch -c`. That could
never work: the new branch is already checked out in the current worktree (git refuses to check
it out twice), and inside the container the parent of /workspace is `/`, which is not writable.

The file stays only because the hook settings of a run started before (a saved Claude
settings.json, a run's copy of agy's hooks.json) may still name it; it reads its input and exits 0.
"""

import sys

if __name__ == "__main__":
    sys.stdin.read()
    raise SystemExit(0)
