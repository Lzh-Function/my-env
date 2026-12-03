"""Helpers shared by several test modules (not a test module itself: the runners collect test_*.py)."""

import json
import os


def write_jsonl(path, entries, when=None):
    """Write entries to path as JSON Lines (creating its folder); set its mtime to when if given."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries))
    if when is not None:
        os.utime(path, (when, when))
    return path
