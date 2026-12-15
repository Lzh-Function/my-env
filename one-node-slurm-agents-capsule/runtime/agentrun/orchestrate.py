"""Task graph owned by the existing session delegation service, never by a CLI client."""
import json
import os
import re
import secrets
import threading
import time
from copy import deepcopy
from pathlib import Path

import delegate_config
import inbox
import parent_artifact
import safe_files
import scoped_edits
import task_report
import task_review
from agent_cli import ProviderError
from review_snapshot import canonical, digest
from routing import NAME, Policy, keys, require, selection
from shared_lease import HOOK_SETUP, gate, hooks_ready, parent_read
from shared_turn import run_turn, sweep
from shared_workspace import evidence, validate_paths
from task_pool import TaskPool

ACTIONS = {"policy", "read", "read_artifact", "session_log", "task", "task_status", "task_wait",
           "task_result", "task_control"}
LIVE = {"execution_done", "waiting", "queued", "running", "review_queued", "reviewing", "cancelling"}
FAILED = {"failed", "cancelled", "unknown", "blocked", "stale", "dependency_failed"}
NEXT = {"needs_scope": "scope", "needs_input": "reply", "verified": "confirm", "changes_requested": "repair",
        "unknown": "inspect live changes", "stale": "inspect changed inputs", "failed": "inspect error",
        "dependency_failed": "inspect prerequisites and replan"}
MAX_STATE = 32 * 1024 * 1024
RECOVERY = {
    "sandbox_probe_failed": "Read-only isolation was not verified. Inspect the sandbox diagnostic before retrying.",
    "sandbox_unavailable": "Check nested sandbox support and the input MCP. Serializing readers will not fix it.",
    "input_reader_unavailable": "Check the capsule-input MCP installation and its preflight log before retrying.",
    "missing_authentication": "Configure the selected provider's credentials before retrying.",
    "authentication": "Refresh the selected provider's credentials before retrying.",
    "invalid_model": "Check the provider catalog and routing profile before retrying.",
    "rate_limit": "The configured retries and fallback are exhausted. Wait for quota to return.",
    "disk_low": "Free space before retrying.",
    "job_ending": "Resume in a fresh allocation before retrying.",
    "workspace_busy": "Wait for the active tool to finish and check PostToolUse. No child was launched.",
    "timeout": "The attempt timed out. Check the time budget before retrying the same task ID.",
    "report_too_large": "Check the original provider output in /runs/delegations/PROCESS_ID/exchange/ "
                        "using the attempt's process_id before considering any retry.",
}


def recovery(task):
    """Safe, bounded advice for status and notifications. Never echo provider output."""
    if task["status"] == "unknown":
        return "Check live changes and ownership. Do not resubmit automatically."
    if task["status"] != "failed":
        return None
    advice = RECOVERY.get(task["error_kind"], "Inspect delegate_task_result before retrying.")
    if task["phase"] == "review":
        advice += " Edits are live. Use retry on this task ID for the review only. Do not repeat implementation."
    return advice


def scoped_mode(route, paths, requested):
    require(type(requested) is bool, "Invalid parallel flag")
    if not requested or route["access"] == "read":
        return False  # Readers already share the workspace. No edit scope is needed.
    scoped_edits.check_scope(paths)
    return True


def identifier(value):
    require(isinstance(value, str) and NAME.fullmatch(value), "Invalid identifier")
    return value


def message(value):
    require(isinstance(value, str) and value.strip() and len(value.encode()) <= 16384, "Supply 1-16384 bytes of text")
    return value


def touched_workspace(task, attempt):
    """A launched direct writer can edit outside the declared paths."""
    if attempt.get("route", task["current"])["access"] != "write":
        return False
    if attempt.get("parallel", task.get("parallel", False)):
        return bool(attempt.get("publishing"))
    return "launched_at" in attempt


def pending_artifacts(task, store):
    # Older sessions kept only the first 64 paths in unverified_artifacts.
    last = json.loads(task_report.read(store, task["attempts"][-1]))
    return (set(last.get("artifacts", ())) | set(task.get("unverified_artifacts", ()))) - set(task["paths"])


def fallback(policy, route):
    name = route.get("on_rate_limit")
    if name and name != "report_to_parent":
        return dict(route, profile=name, effort=None, on_rate_limit="report_to_parent",
                    fallback=True) | selection(policy.profiles[name], route.get("size"))
    return None


class Coordinator:
    def __init__(self, service):
        self.service = service
        self.pool = TaskPool()
        self.changed = threading.Condition(self.pool.lock)
        self.root = service.runs / "orchestration"
        self.path = service.store / "orchestration/tasks.json"
        service.store.mkdir(parents=True, exist_ok=True)
        for root in (service.runs, service.store):
            os.close(safe_files.open_dir(root, ("orchestration",), create=True))
        self.policy_path = (Path(service.config["routing"]) if "routing" in service.config else
                            delegate_config.skills_dir() / "delegate/routing.json")
        try:
            data = safe_files.read(self.path, service.store, MAX_STATE)
        except FileNotFoundError:
            data = b'{"tasks":{},"sequence":0,"requests":{}}'
        self.data = json.loads(data)
        self.tasks = self.data["tasks"]
        self.recover_owners()
        # No unattended replay, even when a previous service died before reporting launch.
        for key, task in self.tasks.items():
            require(identifier(key) == task["task_id"], "Invalid stored task")
            if task["status"] in LIVE:
                self.transition(task, "unknown", "service_interrupted", "Inspect files before resubmitting")

    def recover_owners(self):
        """A crashed service releases flock even when its provider is still running."""
        pending = set(self.data.get("pending_cleanup", []))
        known = {}
        for task in self.tasks.values():
            for attempt in task["attempts"]:
                ident = attempt.get("process_id")
                if not ident:
                    continue
                require(re.fullmatch(r"d-[0-9]{8}-[0-9]{6}-[0-9a-f]{6}", ident), "Invalid process id")
                known[ident] = attempt
                if attempt.get("error_kind") == "ownership_unknown" and not attempt.get("cleaned"):
                    pending.add(ident)
                if (task["status"] in LIVE and "ended_at" not in attempt
                        and attempt.get("run_id", task["run_id"]) == self.service.run_id):
                    pending.add(ident)
        markers = list(self.root.glob("owner-*"))
        for marker in markers:
            pending.add(marker.name.removeprefix("owner-").removeprefix("read-"))
        if not pending:
            return
        # Never signal processes based only on a stray filename. Keep uncertain
        # owners durable even when the next allocation has a different runs dir.
        self.data["pending_cleanup"] = sorted(pending)
        self.save()
        for ident in pending & known.keys():
            try:
                sweep(ident)
                for prefix in ("owner-", "owner-read-"):
                    (self.root / (prefix + ident)).unlink(missing_ok=True)
            except (OSError, ValueError):
                continue
            known[ident]["cleaned"] = True
            self.data["pending_cleanup"].remove(ident)
        self.pool.quarantine = bool(self.data["pending_cleanup"])
        self.save()

    def policy(self):
        policy = Policy(self.policy_path)
        require(policy.enabled, "Automatic delegation disabled in ROUTING.json")
        return policy

    def save(self):
        raw = canonical(self.data)
        require(len(raw) <= MAX_STATE, "Orchestration history full. Start a fresh session.")
        safe_files.write(self.path, raw, self.service.store)

    def transition(self, task, status, kind=None, error=None):
        task.update(status=status, updated_at=time.time(), error_kind=kind, error=error)
        self.data["sequence"] += 1
        self.save()
        route = task["current"]
        event = dict(seq=self.data["sequence"], timestamp=task["updated_at"], task_id=task["task_id"],
                     run_id=self.service.run_id, parent_run_id=task["run_id"], phase=task["phase"],
                     capability=route["capability"], agent=route["agent"], access=route["access"],
                     status=status, plan_id=task["plan_id"], attempt=len(task["attempts"]), error_kind=kind,
                     revision=len(task.get("revisions", [])), parallel=task.get("parallel", False))
        safe_files.append(self.root / "events.jsonl", canonical(event) + b"\n", self.service.runs)
        with self.changed:
            self.changed.notify_all()
        if status not in LIVE and status != "completed" and not self.pool.closed:
            try:
                advice = recovery(task) or "Check delegate_task_result before proceeding."
                inbox.put(self.service.live, "delegate", f"Task {task['task_id']} {task['phase']} {status}"
                          + (f" ({kind})" if kind else "") + ". " + advice, delegation=task["task_id"])
            except (inbox.InboxError, OSError):
                task["notice_failed"] = True
                self.save()

    def wait_action(self):
        mark = inbox.read_mark(self.service.live, inbox.RELAY_STATUS)
        if (isinstance(mark, dict) and isinstance(mark.get("reason"), str)
                and mark["reason"] in inbox.RELAY_REASONS and mark["reason"] != "disabled"
                and os.environ.get("AGENTRUN_TERMINAL_RELAY") != "0"
                and len(inbox.pending(self.service.live)) < inbox.PENDING_LIMIT):
            return "await_notice"
        return "task_wait"

    def summary(self, task):
        fields = ("task_id", "plan_id", "request_id", "status", "phase", "depends_on", "required", "error_kind",
                  "notice_failed", "run_id", "updated_at")
        result = {key: task[key] for key in fields if key in task}
        status = task["status"]
        result["requires_acceptance"] = task["required"] or any(
            touched_workspace(task, a) for a in task["attempts"])
        if task["current"]["access"] == "read":
            result["workspace_mode"] = "captured_files"
        elif task.get("parallel"):
            result["workspace_mode"] = "scoped_edits"
        else:
            result["workspace_mode"] = "shared_workspace"
        advice = recovery(task)
        if advice:
            result["recovery"] = advice
            result["retryable_now"] = (status == "failed" and task["error_kind"] == "timeout"
                                       and len(task["attempts"]) < 16 and not self.pool.quarantine)
        if task["attempts"]:
            last = task["attempts"][-1]
            if last.get("input_access") and last["phase"] == task["phase"] and status not in ("queued", "review_queued"):
                result["input_access"] = last["input_access"]
        details = {"queued": "resources", "review_queued": "review resources", "waiting": "dependencies"}
        action = NEXT.get(status)
        if status in LIVE:
            action = "check_dependencies" if status == "waiting" else self.wait_action()
        return dict(result, waiting_for=details.get(status), resolved_profile=task["current"], attempt=len(task["attempts"]),
                    parallel=task.get("parallel", False), revision=len(task.get("revisions", [])),
                    next_action=action, quarantined=self.pool.quarantine)

    def get(self, key):
        require(identifier(key) in self.tasks, "Unknown task or dependency")
        return self.tasks[key]

    def call(self, action, args):
        if action in ("read", "read_artifact"):
            return self.read(args, artifact=action == "read_artifact")
        if action == "session_log":
            # Run metadata only. A failed log write must not quarantine the workspace.
            keys(args, "summary progress", action)
            summary, progress = args.get("summary"), args.get("progress", False)
            require(isinstance(summary, str) and summary.strip() and summary.isprintable()
                    and len(summary) <= 160 and type(progress) is bool, "Expected one short session log line")
            line = f"- {inbox.stamp(time.time())} " + ("（途中）" if progress else "") + summary.strip()
            safe_files.append(self.service.live / "session_log.md", line + "\n", self.service.runs, single_link=True)
            return {"logged": True}
        with self.pool.lock:
            try:
                return deepcopy(self.handle(action, args))
            except OSError:
                # A failed state write makes further submissions unsafe until recovery.
                self.pool.quarantine = True
                raise

    def handle(self, action, args):
        if action == "policy":
            policy = Policy(self.policy_path)
            ready = hooks_ready(self.service.runs)
            return dict(policy_digest=policy.digest, enabled=policy.enabled, hooks_ready=ready,
                        report_limit_bytes=task_report.LIMIT,
                        waiting="Do not poll status. For await_notice, yield the turn for inbox delivery. "
                                "For task_wait, wait once on all active IDs with agent-delegate task-wait ID ...",
                        quarantined=self.pool.quarantine,
                        hook_setup=None if ready else HOOK_SETUP,
                        investigation="Concurrent even on one provider. Captured files only, no commands. "
                                      "Use delegate_read for parent reads while waiting. For an exact experiment "
                                      "log, including Git-ignored logs, use delegate_read_artifact (parent only).",
                        classification=policy.classification, rules=policy.rules,
                        profiles=policy.profiles, limits=policy.limits)
        if action == "task_wait":
            keys(args, "task_ids timeout", action)
            ids, timeout = args.get("task_ids"), args.get("timeout", 300)
            require(isinstance(ids, list) and 1 <= len(ids) <= 32, "Supply 1-32 task IDs")
            require(type(timeout) is int and 1 <= timeout <= 540, "Expected a timeout of 1-540 seconds")
            tasks = [self.get(key) for key in ids]
            require(len(set(ids)) == len(ids), "Duplicate task ID")

            # Handle tasks that settled between submission and this wait. A waiting
            # dependent also needs the parent when a prerequisite is ready to confirm.
            def ready():
                if self.pool.closed or self.pool.quarantine:
                    return True
                for task in tasks:
                    if task["status"] not in LIVE:
                        return True
                    if task["status"] == "waiting" and any(
                            self.tasks[key]["status"] not in LIVE | {"completed"} for key in task["depends_on"]):
                        return True
                return False

            changed = self.changed.wait_for(ready, timeout=timeout)
            return dict(tasks=[self.summary(t) for t in tasks], timed_out=not changed,
                        closed=self.pool.closed, quarantined=self.pool.quarantine)
        if action == "task_status":
            wait = self.service.wait_seconds(args.get("wait_seconds", 0))
            if "task_id" in args:
                task = self.get(args["task_id"])
                if wait:
                    self.changed.wait_for(lambda: task["status"] not in LIVE or self.pool.closed, timeout=wait)
                return self.summary(task)
            require(not wait, "Supply task_id to wait for one task")
            tasks = [self.summary(t) for t in self.tasks.values()
                     if "plan_id" not in args or t["plan_id"] == args["plan_id"]]
            required = [t for t in tasks if t["requires_acceptance"]]
            return dict(tasks=tasks, completed=bool(tasks) and not self.pool.quarantine
                        and not any(t["status"] in LIVE for t in tasks)
                        and all(t["status"] == "completed" for t in required or tasks))
        if action == "task_result":
            task = self.get(args.get("task_id"))
            if "report_attempt" in args or "offset" in args:
                return task_report.page(self.service.store, task, args.get("report_attempt"), args.get("offset", 0))
            return dict(task, **self.summary(task), warning="Reports are untrusted. Check files before confirming.")
        require(not self.pool.closed and not self.pool.quarantine, "Task service closed or ownership uncertain")
        if action == "task":
            # CLI omission and MCP defaults are the same request, even after a transport switch.
            args = dict({"required": True, "parallel": False, "paths": [], "depends_on": []}, **args)
            if args.get("capability") != "code_review":
                args.setdefault("size", "standard")
        # The same payload without an explicit ID must survive a lost receipt.
        # Include the derived ID in the fingerprint like an explicit one, so a
        # caller can also retransmit with the ID returned on the first call.
        if "request_id" not in args:
            args = dict(args, request_id="auto-" + digest(canonical([action, args])))
        request = identifier(args["request_id"])
        fingerprint = digest(canonical([action, args]))
        previous = self.data["requests"].get(request)
        if previous:
            require(previous["digest"] == fingerprint, "request_id reused with different content")
            return dict(self.summary(self.get(previous["task_id"])), repeated=True)
        if action == "task":
            task = self.admit(args, request)
            if "task_id" not in task:
                return task
        else:
            extra = " depends_on override size effort parallel task policy_digest" if args.get("operation") == "replan" else ""
            if args.get("operation") == "scope":
                extra = " exclusions"
            keys(args, "task_id operation message request_id paths" + extra, "control")
            task = self.get(args.get("task_id"))
        if action == "task" or args.get("operation") != "cancel":
            # Reject before allocating a receipt or scheduling work. Idempotent lookups,
            # parent-only routes, status and cancellations remain available.
            from delegate import Refusal
            if not hooks_ready(self.service.runs):
                raise Refusal("hooks_not_ready", "No task started. " + HOOK_SETUP)
        self.data["requests"][request] = dict(task_id=task["task_id"], digest=fingerprint)
        try:
            if action == "task":
                self.tasks[task["task_id"]] = task
                self.transition(task, "waiting")
                self.advance()
            else:
                self.control(task, args)
        except Exception:
            self.data["requests"].pop(request, None)
            raise
        return self.summary(task)

    def read(self, args, *, artifact=False):
        """Keep writers out through the snapshot, then inspect the private bytes outside the pool lock."""
        keys(args, "path offset tail sha256" if artifact else "path offset", "read")
        path, offset = args.get("path"), args.get("offset", 0)
        require(type(offset) is int and offset >= 0, "Expected a nonnegative character offset")
        with self.pool.lock:
            require(not self.pool.quarantine and not self.pool.closed, "Workspace ownership uncertain")
            require(not any(route["access"] == "write" for route, _, _ in self.pool.active.values()),
                    "Workspace busy. Wait for the writer to finish.")
            try:
                with parent_read(self.service.runs):
                    if artifact:
                        raw = parent_artifact.read(self.service.workspace, path)
                    else:
                        state, files = evidence(self.service.workspace, [path])
            except OSError as error:
                raise ValueError("Cannot read the requested workspace file") from error
        if artifact:
            return parent_artifact.page(raw, **args)
        require(path in files, "File not found")
        text = files[path].decode("utf-8")
        require("\x00" not in text and offset <= len(text), "Expected UTF-8 text and an offset within the file")
        end = offset + 32768
        return dict(path=path, sha256=state["hashes"][path], content=text[offset:end],
                    next_offset=end if end < len(text) else None)

    def admit(self, args, request):
        keys(args, "task capability acceptance paths size language plan_id request_id depends_on required "
                   "policy_digest override reason effort parallel", "task")
        policy = self.policy()
        require(args.get("policy_digest", policy.digest) == policy.digest, "Policy changed. Reclassify first.")
        route = policy.resolve(identifier(args.get("capability")), args.get("size"), args.get("language"),
                               args.get("override"), args.get("reason"), args.get("effort"))
        if route["executor"] == "parent":
            return route
        plan = identifier(args.get("plan_id", "p-" + secrets.token_hex(8)))
        deps = args.get("depends_on", [])
        require(isinstance(deps, list) and len(deps) <= 32 and
                all(self.get(key)["plan_id"] == plan for key in deps) and len(deps) == len(set(deps)),
                "Dependencies must be distinct existing tasks of this plan")
        require(type(args.get("required", True)) is bool, "Invalid required flag")
        paths = validate_paths(args.get("paths", []))
        parallel = scoped_mode(route, paths, args.get("parallel", False))
        # Edges only point to previously accepted tasks. The graph cannot acquire a cycle.
        return dict(task_id="t-" + secrets.token_hex(10), plan_id=plan, request_id=request, depends_on=deps,
                    required=args.get("required", True), run_id=self.service.run_id,
                    task=message(args.get("task")), acceptance=message(args.get("acceptance", "Parent checks result")),
                    paths=paths, route=route, current=route, reason=message(args["reason"]) if "reason" in args else None,
                    parallel=parallel, language=args.get("language"), revisions=[],
                    override=args.get("override"), effort=args.get("effort"),
                    limits=policy.limits, fallback=fallback(policy, route), work_fallback=fallback(policy, route),
                    retry=0, attempts=[], round=0,
                    created_at=time.time(), messages=[], phase="work")

    def advance(self):
        if self.pool.closed or self.pool.quarantine:
            return
        # Replanning can give an older task a newer prerequisite. Propagate
        # failures regardless of insertion order.
        waiting = [t for t in self.tasks.values() if t["status"] == "waiting"]
        while waiting:
            failed = [t for t in waiting if any(self.tasks[k]["status"] in FAILED for k in t["depends_on"])]
            if not failed:
                break
            for task in failed:
                self.transition(task, "dependency_failed")
            waiting = [t for t in waiting if t["status"] == "waiting"]
        for task in waiting:
            if task["status"] == "waiting" and all(self.tasks[k]["status"] == "completed" for k in task["depends_on"]):
                self.schedule(task)

    def schedule(self, task):
        route = task["current"]
        self.transition(task, "queued" if task["phase"] == "work" else "review_queued")
        scope, inputs = [], []
        if task.get("parallel") and route["access"] == "write":
            scope = list(task["paths"])
            for key in task["depends_on"]:
                inputs.extend(self.tasks[key]["paths"])
        self.pool.submit(task["task_id"], route, task["limits"]["max_active_tasks"],
                         lambda stop: self.run(task, route, stop),
                         lambda result, exc, cancelled: self.finish(task, result, exc, cancelled),
                         scope=scope, inputs=inputs)

    def run(self, task, route, stop):
        def record(**values):
            with self.pool.lock:
                attempt.update(values)
                self.save()

        with self.pool.lock:
            attempt = dict(route=route, phase=task["phase"], started_at=time.time(),
                           run_id=self.service.run_id, parallel=task.get("parallel", False),
                           revision=len(task.get("revisions", [])))
            task["attempts"].append(attempt)
            self.transition(task, "running" if task["phase"] == "work" else "reviewing")
        if task["retry"] and stop.wait(2 ** (task["retry"] - 1)):
            raise InterruptedError()
        policy = self.policy()
        require(route["profile"] in policy.profiles and any(
            r["id"] == route["rule"] and r["enabled"] and "executor" not in r for r in policy.rules),
            "Selected rule or profile revoked")
        spec = dict(task=task["task"], acceptance=task["acceptance"], paths=task["paths"],
                    timeout=task["limits"]["timeout_seconds"], parallel=task.get("parallel", False))
        if task["phase"] == "work" and "repair_base" in task:
            spec["repair_base"] = task["repair_base"]
        if task["phase"] == "review":
            spec.update(audit=True, expected=task["evidence"], original=task["original"],
                        previous_sessions=[a.get("session_id") for a in task["attempts"]])
        if task["depends_on"]:
            # Only parent-accepted conclusions can cross provider boundaries.
            if task["phase"] == "work":
                spec["prerequisites"] = []
                for key in task["depends_on"]:
                    if key in task.get("consumed_dependencies", []):
                        continue
                    dep = self.tasks[key]
                    if dep["status"] != "completed":
                        raise ProviderError("stale", "Prerequisite no longer approved. Reconcile before resubmitting.")
                    spec["prerequisites"].append((dep["paths"], dep["evidence"]))
            spec["task"] += "\nAccepted prerequisites:\n" + "\n".join(
                self.tasks[key]["acceptance_evidence"] for key in task["depends_on"])
        if task["messages"]:
            spec["task"] += "\nParent clarifications:\n" + "\n".join(task["messages"])
        report = run_turn(self.service, route, spec, stop, record)
        ref = task_report.store_large(self.service.store, report, len(task["attempts"]))
        if ref:
            record(report_ref=ref)
        return report

    def finish(self, task, report, error, cancelled):
        last = task["attempts"][-1] if task["attempts"] else {}
        if "ended_at" in last:
            last = {}  # cancelled before this attempt started
        last.update(ended_at=time.time(),
                    report=task_report.preview(report) if report and "report_ref" in last else report)
        uncertain = touched_workspace(task, last)
        kind = "timeout" if isinstance(error, TimeoutError) else getattr(error, "kind", "execution_error")
        if error:
            last["error_kind"] = kind
        if kind == "ownership_unknown":
            self.pool.quarantine = True
            self.transition(task, "unknown", kind, str(error))
        elif cancelled:
            self.transition(task, "cancelled", "inspect_live_changes" if uncertain else None)
        elif error:
            if kind == "rate_limit" and not uncertain and not self.pool.closed:
                if task["retry"] < task["limits"]["max_retries"]:
                    task["retry"] += 1
                    self.schedule(task)
                    return
                if task["fallback"] and not task["current"].get("fallback"):
                    task.update(current=task["fallback"], retry=0)
                    self.schedule(task)
                    return
            self.transition(task, "unknown" if uncertain else "stale" if kind == "stale" else "failed",
                            kind, str(error)[:500])
        elif report["status"] != "done":
            # A structured failure is no more proof of a clean workspace than
            # a transport error. A question can resume only with intact inputs.
            if uncertain and (report["status"] != "needs_input" or report.get("artifacts")
                              or last.get("before") != last.get("after")):
                self.transition(task, "unknown", "inspect_live_changes", "Inspect the attempted edits before continuing")
            else:
                self.transition(task, report["status"])
        elif task["phase"] == "review":
            if task_review.accepted(report, task["paths"]):
                self.transition(task, "verified")
            elif task["round"] >= task["limits"]["max_review_rounds"]:
                self.transition(task, "blocked", "review_limit")
            else:
                self.transition(task, "changes_requested", "unresolved_findings")
        else:
            task["evidence"] = last["after"]
            task.pop("repair_base", None)
            task["consumed_dependencies"] = list(task["depends_on"])
            if task["current"].get("review_capability"):
                if "original" not in task:
                    task["original"] = deepcopy(next(a["before"] for a in task["attempts"]
                                                     if a.get("revision", 0) == len(task.get("revisions", []))
                                                     and "launched_at" in a))
                task["implementer"] = task["current"]
                self.transition(task, "execution_done")
                extra = sorted(set(report["artifacts"]) - set(task["paths"]))
                if not task["paths"] or extra:
                    if "report_ref" not in last:
                        task["unverified_artifacts"] = extra
                    self.transition(task, "needs_scope", "missing_scope",
                                    "Check the live workspace and explicitly supply all paths for review")
                else:
                    self.review(task)
            else:
                self.transition(task, "verified")
        self.advance()

    def review(self, task):
        if self.pool.closed:
            self.transition(task, "unknown", "service_interrupted")
            return
        try:
            policy = self.policy()
            route = policy.resolve(task["route"]["review_capability"])
            require(route.get("access") == "read", "Review must use a reader")
        except (ValueError, OSError) as error:
            self.transition(task, "blocked", "review_policy", str(error)[:500])
            return
        task.update(phase="review", current=route, fallback=fallback(policy, route), retry=0,
                    round=task["round"] + 1)
        self.schedule(task)

    def stable_workspace(self):
        # Control requests and record(publishing=True) hold pool.lock. Keep the
        # lock out of file I/O between disjoint editors, but never confirm mid-write.
        for key in self.pool.active:
            attempts = self.tasks[key]["attempts"]
            require(not attempts or not attempts[-1].get("publishing") or "ended_at" in attempts[-1],
                    "Edits are being published. Wait for task status.")
        return gate(self.service.runs, False)

    def check_approved(self, current):
        # Integrating another deliverable can invalidate an earlier approved implementation.
        for task in self.tasks.values():
            if (task["plan_id"] == current["plan_id"] and task["status"] == "completed"
                    and task["route"].get("review_capability")):
                actual, _ = evidence(self.service.workspace, task["paths"])
                if actual != task["evidence"]:
                    self.transition(task, "stale", "inputs_changed")

    def replan(self, task, args):
        """Edit a pending node in place. Its dependents, required flag and audit budget survive."""
        status = task["status"]
        repair = status == "changes_requested"
        require(status in ("waiting", "queued", "dependency_failed", "failed", "needs_input") or repair,
                "Replan only pending work or inspected findings")
        require(task["phase"] == "work" or repair, "Do not replace an independent review")
        if task["current"]["access"] == "write" and not task.get("parallel") and not repair:
            require(not any("launched_at" in a and a["phase"] == "work" for a in task["attempts"]),
                    "Inspect direct edits before resuming the original writer")
        revisions = task.get("revisions", [])
        require(len(revisions) < task["limits"].get("max_replans", 3), "Replan limit reached")
        note = message(args.get("message"))
        deps = args.get("depends_on", task["depends_on"])
        require(isinstance(deps, list) and len(deps) <= 32 and
                all(self.get(k)["plan_id"] == task["plan_id"] for k in deps)
                and len(set(deps)) == len(deps), "Invalid plan dependencies")
        stack, seen = list(deps), set()
        while stack:
            key = stack.pop()
            require(key != task["task_id"], "Cyclic dependencies")
            if key not in seen:
                seen.add(key)
                stack.extend(self.tasks[key]["depends_on"])
        paths = validate_paths(args.get("paths", task["paths"]))
        assignment = message(args.get("task", task["task"]))
        old = task["route"]
        policy = self.policy()
        require(args.get("policy_digest", policy.digest) == policy.digest, "Policy changed. Reclassify first.")
        override = args.get("override", task.get("override"))
        effort = args.get("effort", None if "override" in args else task.get("effort"))
        size = args.get("size", "large" if repair else old.get("size", "standard"))
        route = policy.resolve(old["capability"], size, task.get("language"), override, note, effort)
        require(route.get("access") == old["access"]
                and route.get("review_capability") == old.get("review_capability"),
                "Replanning cannot change the access or review contract")
        parallel = scoped_mode(route, paths, args.get("parallel", task.get("parallel", False)))
        if repair or "repair_base" in task:
            require(task["round"] < task["limits"]["max_review_rounds"] and paths == task["paths"]
                    and assignment == task["task"] and set(task["depends_on"]) <= set(deps),
                    "Keep the reviewed assignment, scope and prerequisites")
            with self.stable_workspace() as parent:
                require(parent.get("ready") and not parent.get("active"), "Check parent workspace lease")
                require(evidence(self.service.workspace, paths)[0] == task["evidence"], "Recheck changed files")
        if status == "queued":
            # The worker thread can already be reserved while waiting for this lock.
            require(task["task_id"] not in self.pool.active, "Already starting")
            self.pool.cancel(task["task_id"])
        revisions.append(dict(at=time.time(), reason=note, status=status, route=old, paths=task["paths"],
                              task=task["task"], depends_on=task["depends_on"], parallel=task.get("parallel", False)))
        if repair:
            task["repair_base"] = task["evidence"]
        task.update(revisions=revisions, route=route, current=route, phase="work", task=assignment,
                    paths=paths, depends_on=deps, parallel=parallel, override=override, effort=effort, reason=note,
                    retry=0, fallback=fallback(policy, route), work_fallback=fallback(policy, route))
        task["messages"].append(note)
        self.transition(task, "waiting")

    def control(self, task, args):
        op, status = args.get("operation"), task["status"]
        if op == "replan":
            self.replan(task, args)
        elif op == "cancel":
            require(status not in FAILED | {"completed"}, "Task already ended")
            running = self.pool.cancel(task["task_id"])
            self.transition(task, "cancelling" if running else "cancelled")
        elif op == "scope":
            require(status == "needs_scope", "No scope requested")
            paths = validate_paths(args.get("paths"))
            require(paths and set(task["paths"]).issubset(paths), "Keep all original paths in the review")
            exclusions = args.get("exclusions", {})
            require(isinstance(exclusions, dict), "Expected a mapping of excluded artifact to reason")
            require(set(exclusions) == pending_artifacts(task, self.service.store) - set(paths),
                    "Include all reported artifacts or explain each excluded path")
            for reason in exclusions.values():
                message(reason)
            note = message(args.get("message"))
            with self.stable_workspace() as parent:
                require(parent.get("ready") and not parent.get("active"), "Check parent workspace lease")
                current, _ = evidence(self.service.workspace, paths)
            task["original"]["uncaptured"] = sorted(set(paths) - set(task["original"]["hashes"]))
            if exclusions:
                task.setdefault("scope_exclusions", []).append(dict(round=task["round"] + 1, reasons=exclusions))
            task.pop("unverified_artifacts", None)
            task["messages"].append(note)
            task.update(paths=paths, evidence=current)
            self.review(task)
        elif op == "confirm":
            require(status == "verified", "Task has not passed verification")
            note = message(args.get("message"))
            with self.stable_workspace() as parent:
                require(parent.get("ready") and not parent.get("active"), "Check parent workspace lease")
                current, _ = evidence(self.service.workspace, task["paths"])
                if current != task["evidence"]:
                    self.transition(task, "stale", "inputs_changed")
                else:
                    self.check_approved(task)
                    task["acceptance_evidence"] = note
                    self.transition(task, "completed")
        elif op in ("repair", "recheck"):
            require(task["route"].get("review_capability") and task.get("original") and task["paths"]
                    and status in ("changes_requested", "blocked", "stale", "verified", "completed")
                    and task["round"] < task["limits"]["max_review_rounds"], "No review round available")
            note = message(args.get("message"))
            with self.stable_workspace() as parent:
                require(parent.get("ready") and not parent.get("active"), "Check parent workspace lease")
                current, _ = evidence(self.service.workspace, task["paths"])
                if op == "repair":
                    require(status == "changes_requested" and current == task["evidence"],
                            "Recheck changed files before repair")
                    task.update(phase="work", current=task["implementer"], retry=0,
                                repair_base=current, fallback=task["work_fallback"])
                    task["messages"].append(note)
                else:
                    task.update(evidence=current)
                    task["messages"].append(note)
            if op == "repair":
                self.schedule(task)
            else:
                self.review(task)
        elif op in ("reply", "retry"):
            require(status == ("needs_input" if op == "reply" else "failed"), "Invalid state for this operation")
            require(len(task["attempts"]) < 16, "Attempt limit reached")
            last = task["attempts"][-1] if task["attempts"] else {}
            if touched_workspace(task, last):
                # Also protect failed writers saved by an earlier version.
                require(op == "reply" and last.get("before") and last["before"] == last.get("after")
                        and not json.loads(task_report.read(self.service.store, last)).get("artifacts"),
                        "Inspect live edits. Cannot replay a started writer")
                task["repair_base"] = last["after"]
            task["messages"].append(message(args.get("message")))
            self.schedule(task)
        else:
            raise ValueError("Unknown task operation")
        self.advance()
