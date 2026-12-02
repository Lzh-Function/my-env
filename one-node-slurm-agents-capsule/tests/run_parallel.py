#!/usr/bin/env python3
"""Run the unit tests in parallel, one process per test.

The same tests as `python -m unittest discover -s tests -p 'test_*.py'`, in a fraction of the
time: most of the suite waits on fake agents and subprocesses rather than the CPU.

    python3 tests/run_parallel.py            # all classes, as many at once as there are CPUs
    python3 tests/run_parallel.py -j 4 -v    # 4 at once, with each class's output
"""

import argparse
import os
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TESTS = Path(__file__).resolve().parent


def tests():
    """Every test, as "module.Class.test"; a module that fails to import is kept whole."""
    found = []
    for suite in unittest.defaultTestLoader.discover(str(TESTS), pattern="test_*.py", top_level_dir=str(TESTS)):
        names = set()
        stack = [suite]
        while stack:
            item = stack.pop()
            if isinstance(item, unittest.TestSuite):
                stack.extend(item)
            elif type(item).__name__ in ("_FailedTest", "ModuleImportFailure"):
                names.add(item.id().split(".")[-1])  # the module itself: run it to show the error
            else:
                names.add(item.id())
        found.extend(sorted(names))
    return found


# The tests drive interactive launches through their own terminals: those sessions start in place,
# as before v1.0.2, unless a test turns tmux windows on itself (with its own tmux server). Nothing
# reaches the tmux of the person who runs the tests.
ENV = {key: value for key, value in os.environ.items() if key not in ("TMUX", "TMUX_PANE")}
ENV["AGENTRUN_TMUX"] = "off"


def run(name):
    started = time.monotonic()
    result = subprocess.run([sys.executable, "-m", "unittest", name], cwd=TESTS, capture_output=True, text=True,
                            env=ENV)
    return name, result.returncode, result.stdout + result.stderr, time.monotonic() - started


def counts(output):
    ran = skipped = 0
    for line in output.splitlines():
        if line.startswith("Ran "):
            ran = int(line.split()[1])
        if "skipped=" in line:
            skipped = int(line.split("skipped=")[1].split(")")[0].split(",")[0])
    return ran, skipped


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 4)
    parser.add_argument("-v", "--verbose", action="store_true")
    options = parser.parse_args()
    sys.path.insert(0, str(TESTS))
    names = tests()
    started = time.monotonic()
    failed, total, skipped = [], 0, 0
    with ThreadPoolExecutor(max_workers=max(1, options.jobs)) as pool:
        for name, code, output, seconds in pool.map(run, names):
            ran, skip = counts(output)
            total, skipped = total + ran, skipped + skip
            if code != 0:
                failed.append(name)
            if code != 0 or options.verbose:
                print(f"--- {name} ({seconds:.1f}s, exit {code})\n{output}", flush=True)
    print(f"Ran {total} tests in {time.monotonic() - started:.1f}s ({options.jobs} at once)")
    if failed:
        print(f"FAILED ({len(failed)}): " + " ".join(failed))
        return 1
    print(f"OK (skipped={skipped})" if skipped else "OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
