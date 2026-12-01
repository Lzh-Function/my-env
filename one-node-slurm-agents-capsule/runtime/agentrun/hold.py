#!/usr/bin/env python3
"""Moved to runtime/backends/slurm/hold.py. This entry keeps the old path working: hold jobs submitted before the move run `python3 runtime/agentrun/hold.py dispatch`, and extensions (agent-groupchat) import `hold` from runtime/agentrun."""

import importlib.util
import runpy
import sys
from pathlib import Path

_REAL = Path(__file__).resolve().parents[1] / "backends/slurm/hold.py"

if __name__ == "__main__":
    sys.argv[0] = str(_REAL)
    runpy.run_path(str(_REAL), run_name="__main__")
else:
    _spec = importlib.util.spec_from_file_location(__name__, _REAL)
    _module = importlib.util.module_from_spec(_spec)
    sys.modules[__name__] = _module
    _spec.loader.exec_module(_module)
