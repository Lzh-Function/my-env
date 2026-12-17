"""Reconcile interactive parent notifications inside the capsule, outside both CLI and services."""

import threading
import time

import inbox
import parent_process
import parent_wait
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


def send(live, item, reminder):
    name, status = item["id"], item["status"]
    fields = {"outcome": status, "result_reminder": reminder}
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
    text = f"{name} {status}. Inspect {command} {name}. Do not resubmit or approve automatically."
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
                    "reminders": self.reminders, "retrying": retrying}
        if self.last_report == counters and time.monotonic() - self.reported_at < 30:
            return
        try:
            inbox.write_json(self.live / inbox.WATCH_STATUS, dict(counters, at=time.time()))
        except OSError:
            return
        self.last_report, self.reported_at = counters, time.monotonic()

    def check(self):
        active, ready = parent_wait.snapshot(self.live, self.settled)
        retrying = False
        known = None
        keep = set()
        for item in ready:
            source, name, status = item["kind"], item["id"], item["status"]
            # A live coordinator owns its own durable, per-round accounting across resumes.
            if (status == "waiting" or (source == "task" and item["service_alive"])
                    or (source == "review" and item["service_alive"] and not item["message_id"])):
                continue
            key = source, name, status, item["at"], item.get("started_epoch")
            keep.add(key)
            age = time.time() - item["at"]
            if status != "service_lost" and 0 <= age < GRACE:
                continue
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
                    self.posted[key] = (item["message_id"], item["at"], False)
            posted = self.posted.get(key)
            if posted:
                ident, at, reminded = posted
                if reminded or not inbox.follow_up_due(self.live, ident, at, task_notice.RESULT_GRACE):
                    continue
            try:
                message = send(self.live, item, bool(posted))
            except (OSError, inbox.InboxError):
                retrying = True
                continue  # a full or temporarily unavailable inbox is retried on the next tick
            if posted:
                self.reminders += 1
            else:
                self.recovered += 1
            self.posted[key] = (message["id"], message["created_at"], bool(posted))
        self.posted = {k: v for k, v in self.posted.items() if k in keep}
        self.report(len(active), len(ready), retrying)

    def run(self):
        while not self.stopping.is_set():
            try:
                self.check()
            except Exception:  # noqa: BLE001 - one unreadable update must not stop future recovery
                self.report(0, 0, True)
            self.stopping.wait(INTERVAL)


def start(run):
    if (run / "overseer.json").exists() or not inbox.interactive(run):
        return None
    watch = Watch(run / "live")
    threading.Thread(target=watch.run, name="agentrun-notifications", daemon=True).start()
    return watch
