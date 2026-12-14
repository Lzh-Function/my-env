"""Run-local scheduler. Callbacks never hold a resource while waiting for another."""
from collections import deque
import threading
import time


class TaskPool:
    """Short critical sections only. Reserved resources include the entire child lifetime.
    A waiting writer is a barrier for later readers. Different providers may read together.
    """

    def __init__(self):
        self.lock = threading.RLock()
        self.pending = deque()
        self.active = {}
        self.parent = None
        self.closed = False
        self.quarantine = False

    def submit(self, key, route, limit, run, finish):
        with self.lock:
            if self.closed or key in self.active or any(item[0] == key for item in self.pending):
                raise ValueError("Pool closed or task already scheduled")
            self.pending.append((key, route, limit, run, finish))
            self.pump()

    def pump(self):
        if self.closed or self.parent or self.quarantine:
            return
        for item in list(self.pending):
            key, route, limit, run, finish = item
            current = [entry[0] for entry in self.active.values()]
            if len(current) >= limit or any(r["access"] == "write" for r in current):
                break
            if route["access"] == "write" and current:
                break
            if any(r["agent"] == route["agent"] for r in current):
                continue
            stop = threading.Event()
            job = threading.Thread(target=self._work, args=(key, run, finish, stop), daemon=True, name=key)
            self.pending.remove(item)
            self.active[key] = (route, job, stop)
            try:
                job.start()
            except Exception as exc:
                del self.active[key]
                finish(None, exc, False)

    def _work(self, key, run, finish, stop):
        result = error = None
        try:
            if not stop.is_set():
                result = run(stop)
        except Exception as exc:
            error = exc
        with self.lock:
            del self.active[key]
            try:
                finish(result, error, stop.is_set())
            except Exception:
                self.quarantine = True
                raise
            self.pump()

    def cancel(self, key):
        with self.lock:
            if key in self.active:
                self.active[key][2].set()
                return True
            for item in self.pending:
                if key == item[0]:
                    self.pending.remove(item)
                    break
            return False

    def close(self, seconds=20):
        with self.lock:
            self.closed = True
            self.pending.clear()
            jobs = list(self.active.values())
            for _, _, stop in jobs:
                stop.set()
        deadline = time.monotonic() + seconds
        for _, job, _ in jobs:
            job.join(max(0, deadline - time.monotonic()))
