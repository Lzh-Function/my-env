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

    def test_scoped_writers_respect_overlaps_and_a_waiting_exclusive_writer(self):
        route = dict(agent="codex", access="write")
        release, entered, done = (threading.Event() for _ in range(3))
        starts = []

        def start(key, paths):
            def turn(stop):
                starts.append(key)
                if key == "a":
                    entered.set()
                    release.wait(5)
                if key == "last":
                    done.set()
            self.pool.submit(key, route, 3, turn, lambda *args: None, scope=paths,
                             inputs=["shared.md"] if paths else [])

        start("a", ["pkg/a"])
        self.assertTrue(entered.wait(2))
        start("b", ["pkg/A", "pkg/b"])
        start("c", ["pkg/b/child"])
        start("direct", [])
        start("last", ["other"])
        self.assertEqual(starts, ["a"])
        release.set()
        self.assertTrue(done.wait(3))
        self.assertEqual(starts, ["a", "b", "c", "direct", "last"])

    def test_shared_input_is_readable_by_both_editors_but_reserved_against_writes(self):
        route = dict(agent="codex", access="write")
        release, entered, changed = (threading.Event() for _ in range(3))
        self.addCleanup(release.set)
        for name in ("left", "right"):
            self.pool.submit(name, route, 3, lambda stop: release.wait(4), lambda *args: None,
                             scope=[name], inputs=["shared"])
        self.assertEqual(set(self.pool.active), {"left", "right"})
        self.pool.submit("change", route, 3, lambda stop: entered.set(), lambda *args: changed.set(),
                         scope=["shared"])
        self.assertNotIn("change", self.pool.active)
        release.set()
        self.assertTrue(changed.wait(3))
        self.assertTrue(entered.is_set())

    def test_disjoint_reader_and_editor_run_together_but_directory_and_prerequisite_conflicts_wait(self):
        release, done = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        read, edit = dict(access="read"), dict(access="write")
        for key, route, scope, inputs in (
            ("read", read, [], ["Docs/", "config"]),
            ("independent", edit, ["src/a"], ["config"]),
            ("directory", edit, ["docs/guide.md"], []),
            ("dependency", edit, ["config"], []),
            ("overlap", read, [], ["src/a"]),
        ):
            self.pool.submit(key, route, 6, lambda stop: release.wait(5), lambda *args: done.set(),
                             scope=scope, inputs=inputs)
        self.assertEqual(set(self.pool.active), {"read", "independent"})
        release.set()
        self.assertTrue(done.wait(3))
