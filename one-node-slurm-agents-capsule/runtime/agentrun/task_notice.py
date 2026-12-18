"""Orchestrator notification delivery. An empty inbox does not mean the parent read the result."""

import json
import time

import inbox
import parent_wait
import review_batches
import safe_files

CHECK_INTERVAL = 10
RESULT_GRACE = 60


class Notices:
    """One small receipt per task, keyed to the exact transition. Called under the coordinator lock."""

    def __init__(self, service, recovery):
        self.service = service
        self.recovery = recovery
        self.records = {}
        self.waiting = set()
        self.next_check = 0

    def path(self, key):
        return self.service.store / "orchestration/notices" / (key + ".json")

    def record(self, task, status, message_id=None):
        key = task["task_id"]
        mark = {"sequence": task["notice_seq"], "run_id": self.service.run_id,
                "status": status, "message_id": message_id, "at": time.time()}
        self.records[key] = mark
        parent_wait.publish(self.service.live, key, None if status == "retrieved" else task["status"], message_id)
        try:
            safe_files.write(self.path(key), json.dumps(mark), self.service.store)
        except (OSError, safe_files.UnsafePath):
            pass  # Notification accounting must never break a result read or quarantine the workspace.

    def restore(self, task):
        # No replay of historical tasks created before result tracking.
        if "notice_seq" not in task:
            return
        key = task["task_id"]
        try:
            mark = json.loads(safe_files.read(self.path(key), self.service.store, 4096))
        except (OSError, ValueError, RecursionError):
            mark = None
        if (isinstance(mark, dict) and mark.get("sequence") == task["notice_seq"]
                and mark.get("status") in ("posted", "reminded", "retrieved")):
            self.records[key] = mark
            parent_wait.publish(self.service.live, key, None if mark["status"] == "retrieved" else task["status"],
                                mark.get("message_id") if mark.get("run_id") == self.service.run_id else None)
            if mark["status"] != "posted":
                return
        self.waiting.add(key)

    def forget(self, key):
        self.records.pop(key, None)
        self.waiting.discard(key)

    def send(self, task, reminder=False):
        key, phase, status = task["task_id"], task["phase"], task["status"]
        text = f"Task {key} {phase} {status}"
        if task.get("error_kind"):
            text += " (" + task["error_kind"] + ")"
        group = {}
        if phase == "review" and task.get("review_materials"):
            progress = review_batches.progress(task)
            if progress["total"] > 1:
                group = dict(review_group=progress["index"], review_groups=progress["total"])
                text += f" (review group {progress['index']}/{progress['total']})"
        advice = self.recovery(task)
        if reminder:
            text += ". Latest result not retrieved. Use delegate_task_result now. Do not resubmit this task."
            if advice:
                text += " " + advice
        else:
            text += ". " + (advice or "Check delegate_task_result before proceeding.")
        try:
            notice = inbox.put(self.service.live, "delegate", text, delegation=key, phase=phase,
                               capability=task["current"]["capability"], outcome=status,
                               review_round=task["round"], result_reminder=reminder,
                               notice_of=self.current(key) if reminder else None, **group)
        except (inbox.InboxError, OSError):
            # Preserve any original ID while a reminder cannot fit. Retry when space is available.
            if not reminder:
                parent_wait.publish(self.service.live, key, status)
            self.waiting.add(key)
            return
        self.record(task, "reminded" if reminder else "posted", notice["id"])
        if reminder or status == "cancelled":
            self.waiting.discard(key)
        else:
            self.waiting.add(key)

    def current(self, key):
        mark = self.records.get(key, {})
        if mark.get("run_id") == self.service.run_id:
            return mark.get("message_id")
        return None

    def retrieved(self, task):
        key = task["task_id"]
        mark = self.records.get(key, {})
        if "notice_seq" in task and mark.get("status") != "retrieved":
            self.waiting.discard(key)
            ident = self.current(key)
            inbox.result_read(self.service.live, ident)
            self.record(task, "retrieved", ident)

    def check(self, tasks):
        """Local housekeeping only. Never call a provider, start a task or confirm a result."""
        if not self.waiting or time.monotonic() < self.next_check:
            return
        self.next_check = time.monotonic() + CHECK_INTERVAL
        for key in list(self.waiting):
            task = tasks[key]
            mark = self.records.get(key)
            if not mark:
                self.send(task)  # initial enqueue failed or the service stopped before enqueue
                continue
            if (mark.get("run_id") != self.service.run_id or
                    inbox.follow_up_due(self.service.live, mark.get("message_id"), mark.get("at"), RESULT_GRACE)):
                self.send(task, reminder=True)
