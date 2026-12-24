"""Run-local scheduler. Callbacks never hold a resource while waiting for another."""
import threading
import time
import unicodedata
from collections import deque


def overlaps(first, second):
    """Treat aliases on case-insensitive filesystems and file/directory prefixes as conflicts."""
    if not first or not second:
        return False

    def keys(paths):
        return [unicodedata.normalize("NFC", p.casefold().rstrip("/")) + "/" for p in paths]
    a, b = keys(first), keys(second)
    return any(x.startswith(y) or y.startswith(x) for x in a for y in b)


def conflicts(a, b):
    # Editors may consume the same prerequisite, but cannot change each other's inputs.
    return (overlaps(a["scope"], b["scope"] + b["inputs"]) or overlaps(b["scope"], a["inputs"]))


class TaskPool:
    """Short critical sections only. Reserved resources include the entire child lifetime.
    A direct writer is a barrier for workspace users. Public lookups take a provider slot only.
    """

    def __init__(self):
        self.lock = threading.RLock()
        self.pending = deque()
        self.active = {}
        self.closed = False
        self.quarantine = False

    def submit(self, key, route, limit, run, finish, *, scope=(), inputs=(), independent=False):
        with self.lock:
            if self.closed or key in self.active or any(item[0] == key for item in self.pending):
                raise ValueError("Pool closed or task already scheduled")
            if independent and (route["access"] != "read" or inputs or scope):
                raise ValueError("Independent tasks cannot use workspace files")
            self.pending.append((key, dict(route, scope=tuple(scope), inputs=tuple(inputs),
                                          independent=independent), limit, run, finish))
            self.pump()

    def pump(self):
        if self.closed or self.quarantine:
            return
        waiting_scopes = []
        barrier = False
        for item in list(self.pending):
            key, route, limit, run, finish = item
            current = [entry[0] for entry in self.active.values()]
            if len(current) >= limit:
                break
            workspace = [r for r in current if not r.get("independent")]
            if not route.get("independent"):
                if barrier or any(r["access"] == "write" and not r["scope"] for r in workspace):
                    continue
                if route["access"] == "write" and not route["scope"] and (waiting_scopes or workspace):
                    barrier = True
                    continue
            # An earlier request still reserves its place on overlapping paths.
            if any(conflicts(route, other) for other in waiting_scopes + current):
                waiting_scopes.append(route)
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
                    self.pump()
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
