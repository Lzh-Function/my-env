"""Orchestrator notification delivery. An empty inbox does not mean the parent read the result."""

import json
import time

import inbox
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
                               review_round=task["round"], result_reminder=reminder)
        except (inbox.InboxError, OSError):
            # Preserve any original ID while a reminder cannot fit. Retry when space is available.
            self.waiting.add(key)
            return
        self.record(task, "reminded" if reminder else "posted", notice["id"])
        if reminder or status == "cancelled":
            self.waiting.discard(key)
        else:
            self.waiting.add(key)

    def retrieved(self, task):
        key = task["task_id"]
        mark = self.records.get(key, {})
        if "notice_seq" in task and mark.get("status") != "retrieved":
            self.waiting.discard(key)
            self.record(task, "retrieved", mark.get("message_id"))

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
            message = None
            if mark.get("run_id") == self.service.run_id:
                message = inbox.state(self.service.live, mark.get("message_id"))
            if message:
                # A consumer can exit after rename and before stamping delivered_at.
                pending = inbox.folder(self.service.live) / (mark["message_id"] + ".json")
                if "delivered_at" not in message and pending.is_file():
                    continue
                delivered = inbox.moment(message.get("delivered_at")) or inbox.moment(mark.get("at"))
                if 0 <= time.time() - delivered < RESULT_GRACE:
                    continue
            self.send(task, reminder=True)
