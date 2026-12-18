"""Parent handoff notes. The coordinator's existing task graph is the only work ledger.

The service serializes updates with its task lock. Hooks read a small projection, never the
notes, task briefs or reports. Neither path takes a workspace lease or calls a provider.
"""

import json
import re
import time
from pathlib import Path

import safe_files
from review_snapshot import canonical, read_file
from routing import NAME, keys, require, unique

NOTES = "orchestration/plans.json"
INDEX = "orchestration/plan-status.json"
LIMIT = 4 * 1024 * 1024
PAGE = 20
FIELDS = ("goal", "decisions", "acceptance", "next_steps")
COUNTS = ("active_tasks", "pending_reviews", "awaiting_acceptance", "blocked")
TASK = re.compile(r"t-[0-9a-f]{20}")


def digest(run, store=None):
    """Only counts and validated IDs from a bounded file, also before the first RPC on resume."""
    roots = [(Path(run), True)]
    if store is not None or Path(run) == Path("/runs"):
        roots.append((Path(store or "/reviewer-sessions"), False))
    for root, local in roots:
        try:
            data = json.loads(read_file(root / INDEX, (root,), limit=4096, single_link=True),
                              object_pairs_hook=unique)
            counts = {k: data[k] for k in (*COUNTS, "open_plans", "completed_plans", "total_tasks",
                                          "accepted", "run_tasks")}
            ids, name, at = data["attention_ids"], data["latest_plan_id"], data["last_dispatch_at"]
            if (not all(type(v) is int and 0 <= v <= 10**9 for v in counts.values())
                    or not (isinstance(ids, list) and len(ids) <= 6 and all(TASK.fullmatch(k) for k in ids))
                    or not (name is None or NAME.fullmatch(name))
                    or not (type(at) in (int, float) and 0 <= at < 10**11)):
                continue
            if not local:
                counts["run_tasks"], at = 0, 0
            return dict(counts, attention_ids=ids, latest_plan_id=name, last_dispatch_at=at)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            continue
    return {}


def check_text(value):
    require(isinstance(value, str) and value.strip() and len(value.encode()) <= 8192
            and all(c.isprintable() or c in "\n\t\u3000" for c in value),
            "Expected 1-8192 UTF-8 bytes of plain text per plan field")


def load(store):
    try:
        data = json.loads(read_file(store / NOTES, (store,), limit=LIMIT, single_link=True),
                          object_pairs_hook=unique)
    except FileNotFoundError:
        return {}
    require(isinstance(data, dict), "Invalid plan notes")
    for name, note in data.items():
        keys(note, "goal decisions acceptance next_steps status reason revision updated_at", "plan notes")
        require(NAME.fullmatch(name) and note["status"] in ("open", "closed", "abandoned")
                and type(note["revision"]) is int and note["revision"] >= 1
                and type(note["updated_at"]) in (float, int) and 0 < note["updated_at"] < 10**11
                and ("reason" in note) == (note["status"] == "abandoned"), "Invalid plan notes")
        for key in (*FIELDS, "reason"):
            if key in note:
                check_text(note[key])
    return data


def preview(value):
    return value if len(value) <= 180 else value[:179] + "…"


def page(items, offset):
    require(type(offset) is int and 0 <= offset <= len(items), "Invalid plan offset")
    end = offset + PAGE
    return items[offset:end], end if end < len(items) else None


class Plans:
    def __init__(self, service, tasks, live, requires_acceptance):
        self.service = service
        self.tasks = tasks
        self.live = live
        self.required = requires_acceptance
        self.previous = None
        self.warning = None
        try:
            self.notes = load(service.store)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            # Bad handoff metadata must not stop cancellation, task recovery or result collection.
            self.notes = {}
            self.warning = "Plan notes unreadable. Showing task records only. Inspect orchestration/plans.json."

    def completed(self, tasks):
        required = [t for t in tasks if self.required(t)]
        return (bool(tasks) and not any(t["status"] in self.live for t in tasks)
                and all(t["status"] == "completed" for t in required or tasks))

    def group(self):
        groups = {name: [] for name in self.notes}
        for task in self.tasks.values():
            groups.setdefault(task["plan_id"], []).append(task)
        return groups

    def entry(self, name, tasks):
        note = self.notes.get(name, {})
        complete = self.completed(tasks)
        state = note.get("status", "completed" if complete else "open")
        active = sum(t["status"] in self.live for t in tasks)
        # A stale or edited handoff must never hide running tasks or falsely claim acceptance.
        if active or (state == "closed" and tasks and not complete):
            state = "open"
        accepted = sum(t["status"] == "completed" for t in tasks)
        verified = sum(t["status"] == "verified" for t in tasks)
        reviews = sum(t["status"] not in ("completed", "verified", "cancelled")
                      and bool(t["route"].get("review_capability") or t["route"]["capability"] == "code_review")
                      for t in tasks)
        updated = max([note.get("updated_at", 0)] + [t["updated_at"] for t in tasks])
        return {"plan_id": name, "status": state, "revision": note.get("revision", 0), "updated_at": updated,
                "total_tasks": len(tasks), "accepted": accepted, "awaiting_acceptance": verified,
                "pending_reviews": reviews, "active_tasks": active, "blocked": len(tasks) - active - accepted - verified}

    def publish(self):
        """Best effort. A malformed cache or write failure must not affect task transitions."""
        try:
            groups = self.group()
            entries = [self.entry(name, tasks) for name, tasks in groups.items()]
            opened = sorted((e for e in entries if e["status"] == "open"),
                            key=lambda e: e["updated_at"], reverse=True)
            attention = [t for e in opened for t in groups[e["plan_id"]]
                         if t["status"] not in self.live and t["status"] != "completed"]
            # A new result must stay visible even with several old blocked or cancelled tasks.
            attention.sort(key=lambda t: t["updated_at"], reverse=True)
            dispatched = [t["created_at"] for t in self.tasks.values() if t["run_id"] == self.service.run_id]
            counts = {k: sum(e[k] for e in opened) for k in COUNTS}
            data = dict(counts, open_plans=len(opened), latest_plan_id=opened[0]["plan_id"] if opened else None,
                        completed_plans=sum(e["status"] in ("completed", "closed") for e in entries),
                        accepted=sum(e["accepted"] for e in entries), total_tasks=len(self.tasks),
                        attention_ids=[t["task_id"] for t in attention[:6]],
                        run_tasks=len(dispatched), last_dispatch_at=max(dispatched, default=0))
            if data != self.previous:
                for root in (self.service.runs, self.service.store):
                    safe_files.write(root / INDEX, canonical(data), root)
                self.previous = data
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            pass

    def check_open(self, name):
        require(self.notes.get(name, {}).get("status", "open") == "open",
                "Plan is archived. Use agent-delegate plan PLAN_ID --reopen before adding or revising work.")

    def update(self, name, tasks, args, pool):
        require(not self.warning, self.warning)
        require(not pool.closed, "Task service closed")
        note = self.notes.get(name, {})
        revision = note.get("revision", 0)
        wanted = args.get("if_revision", revision)
        require(type(wanted) is int and wanted == revision, "Plan changed. Read the current plan before updating.")
        require(note or tasks or "goal" in args, "Supply a goal for a new plan")
        edited = dict(note)
        for key in FIELDS:
            if key in args:
                check_text(args[key])
                edited[key] = args[key]
        close, reopen, abandon = args.get("close", False), args.get("reopen", False), args.get("abandon")
        require(sum((close, reopen, abandon is not None)) <= 1, "Choose one plan operation")
        edited["status"] = "open"
        if reopen:
            edited.pop("reason", None)
        if close:
            require(not pool.quarantine and (not tasks or self.completed(tasks)),
                    "Check pending tasks, required reviews and acceptance before closing the plan")
            edited["status"] = "closed"
        if abandon is not None:
            check_text(abandon)
            require(not any(t["status"] in self.live for t in tasks),
                    "Plan still running. Leave it open for background work or cancel the tasks first.")
            edited.update(status="abandoned", reason=abandon)
        if edited == note:
            return
        if not reopen:
            self.check_open(name)
        edited.update(updated_at=time.time(), revision=revision + 1)
        notes = {**self.notes, name: edited}
        raw = canonical(notes)
        require(len(raw) <= LIMIT, "Session plan notes exceed 4 MiB. Shorten the notes.")
        safe_files.write(self.service.store / NOTES, raw, self.service.store)
        # plans.json is shared across resumes. Keep a run-local copy of just the
        # changed plan for as-of exports, never on a read or a no-op update.
        try:
            run = self.service.runs
            safe_files.append(run / "orchestration/plans.jsonl",
                              canonical(dict(edited, plan_id=name)) + b"\n", run, single_link=True)
        except (OSError, ValueError):
            pass  # History must not turn a committed edit into a failed RPC.
        self.notes = notes
        self.publish()

    def call(self, args, pool, summary):
        keys(args, "plan_id goal decisions acceptance next_steps close abandon reopen if_revision all offset", "plan")
        name, offset = args.get("plan_id"), args.get("offset", 0)
        require(all(type(args.get(k, False)) is bool for k in ("all", "close", "reopen")), "Invalid plan flag")
        changing = any(k in args for k in (*FIELDS, "abandon")) or args.get("close") or args.get("reopen")
        require(type(offset) is int and offset >= 0 and (not changing or (name and not offset)),
                "Updates need a plan ID and no offset")
        require(changing or "if_revision" not in args, "if_revision requires a plan update")
        groups = self.group()
        warning = {"warning": self.warning} if self.warning else {}
        if name is None:
            rows = []
            for key, tasks in groups.items():
                entry = self.entry(key, tasks)
                if args.get("all") or entry["status"] == "open":
                    entry["goal"] = preview(self.notes.get(key, {}).get("goal", ""))
                    rows.append(entry)
            rows.sort(key=lambda row: (-row["updated_at"], row["plan_id"]))
            shown, more = page(rows, offset)
            return dict(plans=shown, total=len(rows), next_offset=more, **warning)
        require(isinstance(name, str) and NAME.fullmatch(name) and not args.get("all"), "Invalid plan ID or --all")
        tasks = groups.get(name, [])
        if changing:
            self.update(name, tasks, args, pool)
        require(name in self.notes or tasks, "Unknown plan ID")
        tasks.sort(key=lambda t: (t["created_at"], t["task_id"]))
        shown, more = page(tasks, offset)
        rows = []
        for t in shown:
            info = summary(t)
            item = {k: info[k] for k in ("task_id", "phase", "status", "depends_on", "required",
                                         "requires_acceptance", "next_action")}
            item.update(capability=t["route"]["capability"], review_capability=t["route"].get("review_capability"),
                        review_round=t["round"], task=preview(t["task"]), acceptance=preview(t["acceptance"]))
            if "review_progress" in info:
                item["review_progress"] = info["review_progress"]
            if t["status"] == "completed":
                item["conclusion"] = preview(t["acceptance_evidence"])
            rows.append(item)
        return {**self.notes.get(name, {}), **self.entry(name, tasks), **warning,
                "tasks": rows, "next_offset": more, "quarantined": pool.quarantine}
