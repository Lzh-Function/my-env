"""Reconcile interactive parent notifications inside the capsule, outside both CLI and services."""

import json
import os
import threading
import time

import inbox
import parent_process
import parent_wait
import resource_activity
import safe_files
import task_notice

INTERVAL = 5
GRACE = 5  # procwatch and cross-review allow 3s for synchronous consumption first


def process_notices(live):
    """Old procwatch versions did not expose the notification ID. Check pending before delivered
    so a hook renaming a notice between the two scans cannot cause a duplicate."""
    result = {}
    if not inbox.safe_dir(inbox.folder(live)):
        return result
    for message in [inbox.read(path) for path in inbox.pending(live)] + inbox.delivered(live):
        if not message or message["kind"] != "process" or not inbox.IDENT.fullmatch(message.get("id", "")):
            continue
        name = message.get("process")
        if not isinstance(name, str):
            continue
        started, ended = (inbox.moment(message.get(key)) for key in ("started_epoch", "ended_epoch"))
        if started or ended:
            result[name, started, ended] = message
    return result


def send(live, item, reminder, notice_of=None):
    name, status = item["id"], item["status"]
    fields = {"outcome": status, "result_reminder": reminder, "notice_of": notice_of}
    if item["kind"] == "process":
        fields.update({k: item[k] for k in ("started_epoch", "ended_epoch", "exit_code", "signal")})
        how = {"lost": "終了記録がなく、プロセスを確認できません",
               "elsewhere": "別ホストのため状態を確認できません",
               "exited": f"終了しました（exit {item['exit_code']}）",
               "killed": f"停止しました（signal {item['signal']}）"}[status]
        text = f"プロセス {name} の状態を確認してください。{how}。"
        if reminder:
            text += " 結果がまだ取得されていません。"
        return inbox.put(live, "process", text, process=name, **fields)
    review = item["kind"] == "review"
    command = {"review": "agent-review status", "delegate": "agent-delegate result",
               "task": "agent-delegate task-result"}[item["kind"]]
    fields["review_id" if review else "delegation"] = name
    if item.get("plan_id"):
        fields["plan_id"] = item["plan_id"]
    if item.get("research") == "literature":
        fields["capability"] = "literature"
    elif item.get("research") == "data_only":
        fields.update(capability="investigation", data_only=True)
    plan = f" (plan {item['plan_id']})" if item.get("plan_id") else ""
    text = f"{name} {status}{plan}. Inspect {command} {name}. Do not resubmit or approve automatically."
    if status == "verified" and item.get("research"):
        text += " " + inbox.verification_hint(fields)
    return inbox.put(live, "review" if review else "delegate", text, **fields)


class Watch:
    """One per run. Track only unobserved generations. No shell, RPC, model calls or workspace access."""

    def __init__(self, live):
        self.live = live
        self.posted = {}
        self.settled = {}
        self.stopping = threading.Event()
        self.recovered = self.reminders = 0
        self.last_report = None
        self.reported_at = 0

    def report(self, active, attention, retrying):
        counters = {"active": active, "attention": attention, "recovered": self.recovered,
                    "reminders": self.reminders, "retrying": retrying,
                    "disabled": os.environ.get("AGENTRUN_TERMINAL_RELAY") == "0"}
        if self.last_report == counters and time.monotonic() - self.reported_at < 30:
            return
        try:
            inbox.write_json(self.live / inbox.WATCH_STATUS, dict(counters, at=time.time()))
        except OSError:
            return
        self.last_report, self.reported_at = counters, time.monotonic()

    def remember(self, key, message):
        """Keep one recovery/reminder per generation, including after restarting the watcher."""
        mark = {"generation": key, "id": message["id"], "at": message["created_at"],
                "reminded": message["result_reminder"]}
        try:
            safe_files.write(self.live / ".recovery" / (key[0] + "-" + key[1]), json.dumps(mark), self.live)
        except (OSError, ValueError):
            pass
        self.posted[key] = (mark["id"], mark["at"], mark["reminded"])

    def restore(self, key):
        mark = inbox.read_mark(self.live, ".recovery/" + key[0] + "-" + key[1])
        if (isinstance(mark, dict) and mark.get("generation") == list(key)
                and isinstance(mark.get("id"), str) and inbox.IDENT.fullmatch(mark["id"])
                and inbox.moment(mark.get("at"))):
            self.posted[key] = (mark["id"], mark["at"], mark.get("reminded") is True)

    def retire(self, key):
        """Reconcile a recovered process notice even when its supervisor gave us no ID."""
        source, name, status, at, started, code, sig = key
        ident = self.posted.pop(key)[0]
        if source == "process":
            try:
                record = parent_process._record(self.live.parent, name)
                generation = parent_process.generation(record)
                if (generation[0] == started and (generation[1] or started) == at
                        and generation[2:] == [code, sig]
                        and parent_process._status(record) == status
                        and (record.get("seen") is True
                             or inbox.read_mark(self.live, ".process-checked/" + name) == generation)):
                    inbox.result_read(self.live, ident)
                    return
            except (OSError, ValueError, RecursionError, OverflowError):
                pass
        # Clearing or supplanting a marker alone never establishes a read or a decision.
        inbox.result_read(self.live, ident, retired=True)

    def check(self):
        active, ready = parent_wait.snapshot(self.live, self.settled, note_seen=True)
        resource_activity.publish(self.live, active)
        retrying = False
        known = None
        keep = set()
        for item in ready:
            source, name, status = item["kind"], item["id"], item["status"]
            # A live coordinator owns its own durable, per-round accounting across resumes.
            if (status == "waiting" or (source == "task" and item["service_alive"])
                    or (source == "review" and item["service_alive"] and not item["message_id"])):
                continue
            key = (source, name, status, item["at"], item.get("started_epoch"),
                   item.get("exit_code"), item.get("signal"))
            keep.add(key)
            age = time.time() - item["at"]
            if status != "service_lost" and 0 <= age < GRACE:
                continue
            if key not in self.posted:
                self.restore(key)
            if key not in self.posted:
                if source == "process":
                    # No race with the primary sender when its grace period runs long.
                    if 0 <= age < 30 and parent_process._alive(item["supervisor"], item["ticks"]):
                        continue
                    if item["legacy"]:
                        if known is None:
                            known = process_notices(self.live)
                        message = known.get((name, item["started_epoch"], item["ended_epoch"]))
                        if not message and item["ended_epoch"]:
                            message = known.get((name, 0, item["ended_epoch"]))
                    else:
                        message = inbox.state(self.live, item["message_id"])
                        if message and (message.get("id") != item["message_id"] or message["kind"] != "process"
                                        or message.get("process") != name
                                        or message.get("started_epoch") != item["started_epoch"]
                                        or message.get("ended_epoch") != item["ended_epoch"]):
                            message = None
                    if message:
                        self.posted[key] = (message["id"], message.get("created_at"),
                                            bool(message.get("result_reminder")))
                elif item.get("message_id"):
                    message = inbox.state(self.live, item["message_id"])
                    self.posted[key] = (item["message_id"], item["at"], bool((message or {}).get("result_reminder")))
            posted = self.posted.get(key)
            if posted:
                ident, at, reminded = posted
                if reminded or not inbox.follow_up_due(self.live, ident, at, task_notice.RESULT_GRACE):
                    continue
            try:
                message = send(self.live, item, bool(posted), posted[0] if posted else None)
            except (OSError, inbox.InboxError):
                retrying = True
                continue  # a full or temporarily unavailable inbox is retried on the next tick
            if posted:
                self.reminders += 1
            else:
                self.recovered += 1
            self.remember(key, message)
        for key in self.posted.keys() - keep:
            self.retire(key)
        self.report(len(active), len(ready), retrying)

    def observe(self):
        """A shared batch job has no interactive listener. Only sample its own activity."""
        while not self.stopping.is_set():
            try:
                active, _ = parent_wait.snapshot(self.live, self.settled)
                resource_activity.publish(self.live, active)
            except Exception:
                pass
            self.stopping.wait(INTERVAL)

    def run(self):
        with inbox.listener(self.live, inbox.WATCH_LOCK) as registered:
            if not registered and inbox.listening(self.live, inbox.WATCH_LOCK):
                return  # another watcher is already handling this run
            while not self.stopping.is_set():
                try:
                    self.check()
                except Exception:  # noqa: BLE001 - one unreadable update must not stop future recovery
                    self.report(0, 0, True)
                self.stopping.wait(INTERVAL)


def start(run):
    passive = (run / "overseer.json").exists() or not inbox.interactive(run)
    if passive and os.environ.get("AGENTRUN_SHARED_JOB") != "1":
        return None
    watch = Watch(run / "live")
    threading.Thread(target=watch.observe if passive else watch.run, name="agentrun-notifications", daemon=True).start()
    return watch
