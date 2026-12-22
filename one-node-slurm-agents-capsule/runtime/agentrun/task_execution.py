"""Live per-provider time budgets. No workspace lock, timer shell or model polling."""
import math
import time

import inbox
from routing import LIMITS, require


class AttemptClock:
    """One CLI call. Only its worker checks the clock, the parent may extend it under the pool lock."""

    def __init__(self, task, changed, live):
        self.task = task
        self.changed = changed
        self.live = live
        self.number = len(task["attempts"])
        self.attempt = task["attempts"][-1]
        self.limit = task["limits"]["timeout_seconds"]
        self.interval = task["limits"].get("idle_notice_seconds", LIMITS["idle_notice_seconds"][0])
        self.started = None
        self.output = None
        self.alert = None
        self.pending = False
        self.retry_at = 0

    def __enter__(self):
        with self.changed:
            self.started = self.activity = time.monotonic()
        return self

    def __exit__(self, *_):
        with self.changed:
            self.started = None
            self.clear()

    def clear(self):
        if self.alert:
            inbox.retire_idle(self.live, self.alert)
            self.alert = None
            self.pending = False

    def snapshot(self):
        now = time.monotonic()
        elapsed = max(0, now - self.started)
        return dict(attempt=self.number, timeout_seconds=self.limit, elapsed_seconds=int(elapsed),
                    remaining_seconds=max(0, math.ceil(self.limit - elapsed)) if self.limit else None,
                    idle_seconds=max(0, int(now - self.activity)), idle_notice=bool(self.alert))

    def extend(self, number, seconds, save):
        require(type(number) is int and number == self.number, "Specify the current attempt number from task-status")
        require(type(seconds) is int and seconds > 0, "Expected positive integer seconds")
        require(self.limit > 0, "This attempt has no CLI time limit")
        require(self.started is not None and time.monotonic() - self.started < self.limit, "Attempt already ended")
        require(self.limit + seconds <= LIMITS["timeout_seconds"][2], "Maximum per attempt is 86400 seconds")
        previous = self.attempt.get("extended_seconds", 0)
        self.attempt["extended_seconds"] = previous + seconds
        try:
            save()
        except Exception:
            if previous:
                self.attempt["extended_seconds"] = previous
            else:
                self.attempt.pop("extended_seconds")
            raise
        self.limit += seconds

    def tick(self, size, mtime):
        now = time.monotonic()
        if self.limit and now - self.started >= self.limit:
            # Serialize expiry with a last-moment extension.
            with self.changed:
                if now - self.started >= self.limit:
                    raise TimeoutError("Delegated CLI time budget exhausted")
        if self.output != (size, mtime):
            self.activity, self.output = now, (size, mtime)
            if self.alert:
                with self.changed:
                    self.clear()
            return
        if self.alert or now - self.activity < self.interval or now < self.retry_at:
            return
        with self.changed:
            task = self.task
            if task["status"] not in ("running", "reviewing"):
                return
            key = task["task_id"]
            silent = int(now - self.activity)
            try:
                event = inbox.put(
                    self.live, "delegate",
                    f"Task {key} attempt {self.number} is still running. No CLI output for {silent}s. "
                    "This can include reasoning or a quiet command. Check delegate_task_status once. "
                    "Do not repeat the work or fetch a result yet. Extend the active attempt if needed.",
                    delegation=key, plan_id=task["plan_id"], phase=task["phase"], informational=True,
                    capability=task["current"]["capability"], outcome="running", idle_seconds=silent)
            except (inbox.InboxError, OSError):
                self.retry_at = now + 10
                return
            self.alert = event["id"]
            self.pending = True
            self.attempt["idle_notices"] = self.attempt.get("idle_notices", 0) + 1
            self.changed.notify_all()
