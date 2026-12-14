import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime/agentrun"))
from task_pool import TaskPool


class ParallelPlan(unittest.TestCase):
    def setUp(self):
        self.pool = TaskPool()
        self.addCleanup(self.pool.close)

    def test_two_readers_then_writer_and_later_reader(self):
        barrier = threading.Barrier(2, timeout=3)
        joined = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        answers = []

        def read(stop):
            barrier.wait()
            joined.set()
            if not release.wait(3):
                raise TimeoutError()
            return threading.current_thread().name

        def collect(value, error, cancelled):
            answers.append(error or value)
            if len(answers) == 4:
                finished.set()

        for name in ("claude", "antigravity"):
            self.pool.submit(name, dict(agent=name, access="read"), 3, read, collect)
        self.assertTrue(joined.wait(4))
        self.pool.submit("implement", dict(agent="codex", access="write"), 3,
                         lambda stop: sorted(answers), collect)
        self.pool.submit("check", dict(agent="codex", access="read"), 3, lambda stop: "last", collect)
        self.assertEqual(answers, [])
        release.set()
        self.assertTrue(finished.wait(4))
        self.assertEqual(answers[2:], [["antigravity", "claude"], "last"])

    def test_cancel_pending_and_active(self):
        end = threading.Event()
        release = threading.Event()
        route = dict(agent="codex", access="write")
        self.pool.submit("a", route, 2, lambda stop: stop.wait(4),
                         lambda value, exc, cancelled: end.set() if cancelled else None)
        self.pool.submit("b", route, 2, lambda stop: release.set(), lambda *args: None)
        self.assertFalse(self.pool.cancel("b"))
        self.assertTrue(self.pool.cancel("a"))
        self.assertTrue(end.wait(2))
        self.assertFalse(release.is_set())
