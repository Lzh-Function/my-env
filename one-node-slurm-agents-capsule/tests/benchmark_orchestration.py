"""Offline P4 comparison. Use the same fake writer and working tree for every trial."""

import json
import random
import statistics
import time
from unittest.mock import patch

from test_orchestrate import Configured
from agent_cli import Delegate

MIB = 1024 * 1024
PATHS = ["README.md", "made-by-claude.txt", "out/report.txt"]


def stored_bytes(folder):
    return sum(p.stat().st_size for p in folder.rglob("*") if not p.is_symlink() and p.is_file())


def trial(mode):
    case = Configured()
    case.worker_agent = "codex"
    try:
        case.setUp()
        repo = case.workspace
        # Untracked, unrelated data exercises both Git object creation and checkout.
        data = random.Random(4).randbytes(8 * MIB)
        (repo / "sample.bin").write_bytes(data)
        (repo / ".gitignore").write_text(".venv/\n")
        (repo / ".venv").mkdir()
        (repo / ".venv/ignored").write_bytes(data)
        # Compare one write through integration in each mode. Independent review is
        # measured separately in the matrix and the compound scenario.
        for rule in case.policy["rules"]:
            rule.pop("review_capability", None)
        case.update()
        service = case.s
        if mode != "shared":
            service.close()
            service = case.service()

        launches = []
        turn = Delegate.turn

        def timed(*args, **kwargs):
            launches.append(time.monotonic())
            return turn(*args, **kwargs)

        with patch.object(Delegate, "turn", timed):
            start = time.monotonic()
            if mode == "shared":
                key = case.submit("write", task="mode=write", capability="implementation", paths=PATHS)["task_id"]
                status = service.call("task_status", dict(task_id=key, wait_seconds=20))
                case.assertEqual(status["status"], "verified", status)
                case.assertEqual(case.control(key, "confirm")["status"], "completed")
            else:
                key = case.start(service, "claude", workspace=mode, model="opus", paths=PATHS)
                result = case.finished(service, key)
                case.assertEqual(result["status"], "done", result)
                if mode == "isolated":
                    applied = service.call("apply", dict(id=key, request_id="apply"))
                    case.assertEqual(applied["status"], "applied")
            elapsed = time.monotonic() - start

        case.assertEqual(len(launches), 1)
        case.assertEqual((repo / "README.md").read_text(), "hello\nchanged by claude\n")
        case.assertEqual((repo / "made-by-claude.txt").read_text(), "hello\n")
        case.assertEqual((repo / "out/report.txt").read_text(), "report of claude\n")
        case.assertEqual((repo / "notes.txt").read_text(), "uncommitted\n")
        for name in ("sample.bin", ".venv/ignored"):
            case.assertEqual((repo / name).read_bytes(), data)
        folders = list((case.runs / "delegations").glob("d-*"))
        case.assertEqual(len(folders), 1)
        base = folders[0]
        if mode == "shared":
            for name in ("work", "objects", "result.patch"):
                case.assertFalse((base / name).exists())
        return dict(to_turn_ms=round((launches[0] - start) * 1000), total_ms=round(elapsed * 1000),
                    work_bytes=stored_bytes(base / "work"), object_bytes=stored_bytes(base / "objects"))
    finally:
        case.doCleanups()


if __name__ == "__main__":
    modes = ["isolated", "in_place", "shared"]
    results = {mode: [] for mode in modes}
    for index in range(len(modes)):
        for mode in modes[index:] + modes[:index]:
            results[mode].append(trial(mode))
    for mode, rows in results.items():
        print(json.dumps(dict(mode=mode, trials=len(rows),
                              medians={k: statistics.median(r[k] for r in rows) for k in rows[0]})))
