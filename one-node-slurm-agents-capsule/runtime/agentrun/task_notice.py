"""Orchestrator notification delivery. An empty inbox does not mean the parent read the result."""

import json
import time

import inbox
import parent_wait
import plan_store
import review_batches
import safe_files

CHECK_INTERVAL = 10
RESULT_GRACE = 60
QUIET = ("retrieved", "informational", "retired")


def _research(task):
    if task.get("web_research"):
        return "literature"
    if task.get("data_only"):
        return "data_only"
    return None


class Notices:
    """One small receipt per task, keyed to the exact transition. Called under the coordinator lock."""

    def __init__(self, service, recovery, current_plan):
        self.service = service
        self.recovery = recovery
        self.current_plan = current_plan
        self.records = {}
        self.waiting = set()
        self.next_check = 0

    def path(self, key):
        return self.service.store / "orchestration/notices" / (key + ".json")

    def record(self, task, status, message_id=None):
        key = task["task_id"]
        mark = {"sequence": task["notice_seq"], "run_id": self.service.run_id,
                "status": status, "message_id": message_id, "at": time.time()}
        if status == "reminded":
            mark["notice_of"] = self.current(key)
        self.records[key] = mark
        parent_wait.publish(self.service.live, key, None if status in QUIET else task["status"], message_id,
                            plan_id=task["plan_id"], research=_research(task))
        try:
            safe_files.write(self.path(key), json.dumps(mark), self.service.store)
        except (OSError, safe_files.UnsafePath):
            pass  # Notification accounting must never break a result read or quarantine the workspace.

    def restore(self, task, *, archived=False):
        # No replay of historical tasks created before result tracking.
        if "notice_seq" not in task:
            return
        key = task["task_id"]
        try:
            mark = json.loads(safe_files.read(self.path(key), self.service.store, 4096))
        except (OSError, ValueError, RecursionError):
            mark = None
        if (isinstance(mark, dict) and mark.get("sequence") == task["notice_seq"]
                and mark.get("status") in ("posted", "reminded", *QUIET)):
            self.records[key] = mark
        if archived:
            self.retire(task)
        elif task.get("notice_informational") and key in self.records and mark["status"] not in QUIET:
            # A pre-upgrade stale transition may already have been announced.
            # Stop tracking that decision without claiming a report read.
            self.record(task, "informational", self.current(key))
        else:
            self._watch(task)

    def _backlog(self, task):
        return (task["status"] == "verified"
                and task.get("updated_run_id", task["run_id"]) != self.service.run_id)

    def state(self, task):
        status = self.records.get(task["task_id"], {}).get("status", "retrying")
        if status not in QUIET and self._backlog(task) and task["plan_id"] != self.current_plan:
            return "deferred"
        return status

    def _watch(self, task):
        key = task["task_id"]
        status = self.state(task)
        quiet = status in QUIET or status == "deferred"
        parent_wait.publish(self.service.live, key, None if quiet else task["status"], self.current(key),
                            plan_id=task["plan_id"], research=_research(task))
        if status in ("posted", "retrying"):
            self.waiting.add(key)
        else:
            self.waiting.discard(key)

    def select(self, tasks, current):
        """Defer old approvals outside the resumed plan. Fresh events always get their first delivery."""
        if self.current_plan == current:
            return
        previous, self.current_plan = self.current_plan, current
        # Inspect the ledger too. A full inbox or an interrupted receipt write
        # can leave a verified transition without any corresponding record.
        for task in tasks.values():
            if "notice_seq" in task and self._backlog(task) and task["plan_id"] in (previous, current):
                self._watch(task)

    def retire(self, task):
        """Archive reminder bookkeeping only. No change to task status, evidence or retrieval."""
        key = task["task_id"]
        self.waiting.discard(key)
        if "notice_seq" not in task:
            return
        ident = self.current(key)
        inbox.result_read(self.service.live, ident, retired=True, notice_of=self.records.get(key, {}).get("notice_of"))
        if self.records.get(key, {}).get("status") in QUIET:
            parent_wait.publish(self.service.live, key, None)
        else:
            self.record(task, "retired", ident)

    def forget(self, key):
        self.records.pop(key, None)
        self.waiting.discard(key)

    def send(self, task, reminder=False):
        key, phase, status = task["task_id"], task["phase"], task["status"]
        informational = task.get("notice_informational") or status == "cancelled"
        text = f"Task {key} {phase} {status} (plan {task['plan_id']})"
        if task.get("error_kind"):
            text += " (" + task["error_kind"] + ")"
        group = {"capability": task["current"]["capability"]}
        if task.get("data_only"):
            group["data_only"] = True
        if status == "verified" and task.get("parent_runs"):
            group["parent_run_count"] = task["parent_runs"]["count"]
        if phase == "review" and task.get("review_materials"):
            progress = review_batches.progress(task)
            if progress["total"] > 1:
                group.update(review_group=progress["index"], review_groups=progress["total"])
                text += f" (review group {progress['index']}/{progress['total']})"
        advice = self.recovery(task)
        if informational:
            text += ". Status update only. No report retrieval required. Do not confirm."
            if advice:
                text += " " + advice
        elif reminder:
            text += ". Latest result not retrieved. Use delegate_task_result now. Do not resubmit this task."
            if advice:
                text += " " + advice
        else:
            text += ". " + (advice or "Check delegate_task_result before proceeding.")
        if status == "verified" and not informational and (not _research(task) or not advice):
            text += " " + inbox.verification_hint(group)
        try:
            notice = inbox.put(self.service.live, "delegate", text, delegation=key, phase=phase,
                               plan_id=task["plan_id"], informational=bool(informational),
                               outcome=status,
                               review_round=task["round"], result_reminder=reminder,
                               notice_of=self.current(key) if reminder else None, **group)
        except (inbox.InboxError, OSError):
            # Preserve any original ID while a reminder cannot fit. Retry when space is available.
            if not reminder:
                parent_wait.publish(self.service.live, key, None if informational else status,
                                    plan_id=task["plan_id"], research=_research(task))
            self.waiting.add(key)
            return
        state = "reminded" if reminder else "posted"
        if informational:
            state = "retrieved" if "retrieved_attempt" in task else "informational"
        self.record(task, state, notice["id"])
        if reminder or informational:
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
            inbox.result_read(self.service.live, ident, notice_of=mark.get("notice_of"))
            self.record(task, "retrieved", ident)

    def check(self, tasks):
        """Local housekeeping only. Never call a provider, start a task or confirm a result."""
        if not self.waiting or time.monotonic() < self.next_check:
            return
        self.next_check = time.monotonic() + CHECK_INTERVAL
        def order(key):
            task = tasks[key]
            return (bool(task.get("notice_informational")), task["plan_id"] != self.current_plan,
                    key in self.records, plan_store.priority(task["status"]), task["updated_at"])

        for key in sorted(self.waiting, key=order):
            task = tasks[key]
            mark = self.records.get(key)
            if not mark:
                self.send(task)  # initial enqueue failed or the service stopped before enqueue
                continue
            if (mark.get("run_id") != self.service.run_id or
                    inbox.follow_up_due(self.service.live, mark.get("message_id"), mark.get("at"), RESULT_GRACE)):
                self.send(task, reminder=True)
