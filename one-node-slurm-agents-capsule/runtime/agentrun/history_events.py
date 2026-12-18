"""Host-side reconstruction of coordinator decisions. Never replay work or copy event payloads."""

import io
import json
import re
from datetime import datetime, timezone

import safe_files
from sessions import NATIVE_ID, safe_line

EVENTS = "orchestration/events.jsonl"
LIMIT = 16 * 1024 * 1024
TASK_ID = re.compile(r"t-[0-9a-f]{20}")
KIND = re.compile(r"[a-z][a-z0-9_]{0,63}")
OUTCOMES = {
    "execution_done", "verified", "changes_requested", "needs_input", "needs_scope", "blocked",
    "unknown", "cancelled", "failed", "stale",
}
STATUSES = OUTCOMES | {
    "waiting", "queued", "running", "review_queued", "reviewing", "cancelling", "dependency_failed", "completed",
}
OPERATIONS = {
    "submit", "auto_review", "parent_review", "recheck", "repair", "retry", "reply", "replan",
    "scope", "auto_retry", "fallback", "confirm", "cancel", "review_batch",
}
ISSUES = {"review_coverage", "unresolved_findings", "incomplete"}


def _timestamp(value):
    return type(value) in (int, float) and 0 <= value < 10**11


def _iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def _number(value):
    return type(value) is int and 0 <= value < 2**63


def _event(line, run_id, previous):
    if len(line) > 8192:
        raise ValueError("Oversized event")
    data = json.loads(line.decode("utf-8"))
    key = data["task_id"]
    if (not TASK_ID.fullmatch(key) or data["run_id"] != run_id or not NATIVE_ID.fullmatch(run_id)
            or not _number(data["seq"]) or data["seq"] <= previous or not _timestamp(data["timestamp"])
            or data["phase"] not in ("work", "review") or data["status"] not in STATUSES
            or not _number(data["attempt"]) or not _number(data.get("revision", 0))):
        raise ValueError("Invalid event")
    event = dict(seq=data["seq"], run_id=run_id, timestamp=data["timestamp"], phase=data["phase"],
                 status=data["status"], attempt=data["attempt"], revision=data.get("revision", 0))
    if _number(data.get("round")):
        event["round"] = data["round"]
    if data.get("operation") in OPERATIONS:
        event["operation"] = data["operation"]
    if data.get("error_kind") and KIND.fullmatch(data["error_kind"]):
        event["error_kind"] = data["error_kind"]
    return key, event


def snapshot(run, run_id, warnings):
    """Read an optional, run-local timeline. Keep intact events around damaged or partial records."""
    path = run / EVENTS
    try:
        if not safe_files.no_links(path, run):
            raise ValueError("Linked event file")
        if not path.parent.exists():
            return {}
        raw = safe_files.read(path, run, LIMIT, single_link=True)
        if len(raw) > LIMIT:
            raise ValueError("Event history too large")
    except FileNotFoundError:
        return {}
    except (ValueError, OSError):
        warnings.add(f"{EVENTS} unreadable or too large; timeline left out")
        return {}
    events = {}
    previous = 0
    for line in io.BytesIO(raw):
        try:
            key, event = _event(line, run_id, previous)
        except (KeyError, TypeError, ValueError, RecursionError):
            warnings.add(f"{EVENTS} contains invalid events; affected events left out")
            continue
        previous = event["seq"]
        events.setdefault(key, []).append(event)
    return events


def _bounds(events, attempts):
    """Queued transitions count the preceding attempts. A later confirmation is not a provider outcome."""
    starts, ends = {}, {}
    queued = set()
    for event in events:
        num, status = event["attempt"], event["status"]
        if status in ("queued", "review_queued", "waiting"):
            queued.add(num)
            continue
        if not 0 < num <= len(attempts) or num in queued or event.get("operation") in ("cancel", "confirm"):
            continue
        raw = attempts[num - 1]
        # Older runs may have no surviving journal. A later stale confirmation
        # or a failed attempt to schedule a new audit must not rewrite a result.
        if (event["phase"] != raw["phase"] or event.get("error_kind") == "review_policy"
                or (raw.get("run_id") and raw["run_id"] != event["run_id"]
                    and event.get("error_kind") != "service_interrupted")):
            continue
        if status in ("running", "reviewing"):
            starts[num] = event
        elif (status in OUTCOMES and raw.get("outcome", status) == status
              and (num not in ends or (status == "needs_scope" and ends[num]["status"] == "execution_done"))):
            ends[num] = event
    return starts, ends


def _operation(attempt, prior, parent_review):
    """Infer only distinguishable actions for sessions predating recorded operations."""
    if attempt.get("revision", 0) > prior.get("revision", 0):
        return "replan"
    if not prior:
        return "parent_review" if parent_review else "submit"
    outcome = prior.get("outcome") or prior.get("status")
    if attempt["phase"] != prior["phase"]:
        if attempt["phase"] == "review":
            return "scope" if outcome == "needs_scope" else "auto_review"
        if outcome == "changes_requested":
            return "repair"
    elif outcome == "needs_input":
        return "reply"
    elif outcome == "batch_approved":
        return "review_batch"
    elif prior.get("error_kind") == "rate_limit":
        if attempt.get("fallback") and not prior.get("fallback"):
            return "fallback"
    elif outcome == "failed" and not parent_review:
        return "retry"
    elif (attempt["phase"] == "review" or parent_review) and outcome in (
            "changes_requested", "verified", "blocked", "stale", "done"):
        return "recheck"
    return None


def review_batch(raw):
    """Keep the per-attempt manifest, never the generated files or a later batch plan."""
    index, total, size = raw["index"], raw["total"], raw["bytes"]
    paths, ident = raw["paths"], raw["set_id"]
    if (not _number(index) or not _number(total) or not 1 <= index <= total <= 256
            or not _number(size) or size > 256 * 1024**2 or not re.fullmatch("[0-9a-f]{64}", ident)
            or not isinstance(paths, list) or not 1 <= len(paths) <= 256
            or not all(isinstance(p, str) and p.isprintable() and 0 < len(p.encode()) <= 512
                       and not set(p.split("/")) & {"", ".", ".."} for p in paths)
            or len(set(paths)) != len(paths)):
        raise ValueError("Invalid review batch")
    return dict(index=index, total=total, bytes=size, paths=paths, set_id=ident)


def coverage(raw_attempt, verified_report, item, paths=None):
    """Compare exact verified paths before projection. Older attempts may lack their own scope."""
    if raw_attempt.get("phase") == "review" and "review_batch" in raw_attempt:
        try:
            item["review_batch"] = review_batch(raw_attempt["review_batch"])
        except (ValueError, KeyError, TypeError):
            item["invalid_batch"] = True
            return
    if not verified_report:
        return
    before = raw_attempt.get("before")
    if isinstance(before, dict) and isinstance(before.get("hashes"), dict):
        paths = before["hashes"]
    checked = verified_report.get("checked_paths")
    if (checked is None and "review_batch" in item and not item.get("report_unavailable")
            and verified_report.get("status") == "done" and verified_report.get("verdict") == "approve"):
        checked = []  # Batch reviews always require an explicit list.
    if not isinstance(checked, list) or not isinstance(paths, (list, dict)):
        return
    expected, actual = set(paths), set(checked)
    expected.update(item.get("review_batch", {}).get("paths", []))
    if expected != actual:
        delta = {}
        for key, names in (("missing", expected - actual), ("extra", actual - expected)):
            delta[key] = [safe_line(path[:512]) for path in sorted(names)[:64]]
            if len(names) > 64:
                delta[key + "_count"] = len(names)
        item["coverage"] = delta


def _issue(attempt):
    """Recover legacy review causes from public fields, including in previously exported notes."""
    verdict = attempt.get("verdict")
    if attempt.get("status") in ("needs_input", "failed", "blocked"):
        return None  # Some schemas require a verdict even before a review finishes.
    if verdict == "incomplete":
        return "incomplete"
    if attempt.get("status") == "done" and (verdict == "request_changes" or attempt.get("findings")
                                            or attempt.get("questions")):
        return "unresolved_findings"
    if verdict == "approve" and attempt.get("status") == "done" and "coverage" in attempt:
        return "review_coverage"
    if attempt.get("error_kind") in ISSUES:
        return attempt["error_kind"]
    return None


def enrich(task, item, events=()):
    """Add execution and review metadata after report validation and run-boundary filtering."""
    if events:
        item["events"] = list(events)
    if task.get("parent_revision"):
        item["parent_review"] = True
    starts, ends = _bounds(events, task["attempts"])
    prior = {}
    for num, (raw, attempt) in enumerate(zip(task["attempts"], item["attempts"]), 1):
        start, end = starts.get(num, {}), ends.get(num, {})
        # Recovery may run in a later allocation. Its timestamp and run ID
        # are not evidence that the provider finished or ran in that allocation.
        finished = {} if end.get("error_kind") == "service_interrupted" else end
        run_id = raw.get("run_id") or start.get("run_id") or finished.get("run_id")
        if isinstance(run_id, str) and NATIVE_ID.fullmatch(run_id):
            attempt["run_id"] = run_id
        for field, event in (("started_at", start), ("ended_at", finished)):
            when = raw.get(field, event.get("timestamp"))
            if _timestamp(when):
                attempt[field] = _iso(when)
        revision = raw.get("parent_revision")
        if isinstance(revision, str) and re.fullmatch("[0-9a-f]{32}", revision):
            attempt["parent_revision"] = revision
        operation = (raw.get("operation") or start.get("operation")
                     or _operation(attempt, prior, item.get("parent_review")))
        if operation in OPERATIONS:
            attempt["operation"] = operation
        round_ = raw.get("round", start.get("round"))
        if round_ is None and operation in OPERATIONS and (not prior or "round" in prior):
            starts_review = operation in ("scope", "auto_review", "parent_review", "recheck")
            round_ = prior.get("round", 0) + int(starts_review)
        if _number(round_):
            attempt["round"] = round_
        outcome = raw.get("outcome") or end.get("status")
        kind = raw.get("error_kind") or end.get("error_kind")
        if not outcome and attempt.get("status") in ("needs_input", "failed", "blocked"):
            outcome = attempt["status"]
        if not outcome and num < len(item["attempts"]):
            if attempt["phase"] == "work" and item["attempts"][num]["phase"] == "review":
                outcome = "execution_done"
            elif kind == "rate_limit":
                outcome = "failed"
        elif not outcome:
            stale_confirmation = (item["status"] == "stale" and attempt.get("status") == "done"
                                  and not raw.get("inputs_changed"))
            if item["status"] == "completed":
                outcome = "verified"
            elif item["status"] in OUTCOMES and not stale_confirmation:
                outcome = item["status"]
                kind = kind or item.get("error_kind")
        # A batch is a provider decision only. It never terminates the task
        # or counts as an additional review round.
        if attempt.get("invalid_batch") and outcome in ("batch_approved", "verified"):
            outcome = "unknown"
        if outcome in OUTCOMES or outcome == "batch_approved":
            attempt["outcome"] = outcome
        if isinstance(kind, str) and KIND.fullmatch(kind):
            attempt["error_kind"] = kind
        if attempt["phase"] == "review" or item["capability"] == "code_review":
            issue = raw.get("review_issue") or _issue(attempt)
            if issue in ISSUES:
                attempt["review_issue"] = issue
                if not outcome and attempt.get("status") == "done":
                    attempt["outcome"] = "changes_requested"
        prior = attempt
    if item["status"] == "completed":
        confirmed = next((e for e in reversed(events) if e["status"] == "completed"
                          and e["attempt"] == len(task["attempts"])), {})
        when = confirmed.get("timestamp", task.get("updated_at"))
        run_id = confirmed.get("run_id", task.get("updated_run_id"))
        if _timestamp(when):
            item["confirmed_at"] = _iso(when)
        if isinstance(run_id, str) and NATIVE_ID.fullmatch(run_id):
            item["confirmed_run_id"] = run_id
    return item


def complete_batch_review(attempts):
    """Earlier rounds, retries and superseded inputs cannot fill gaps in the latest approval."""
    if not attempts:
        return True
    last = attempts[-1]
    if last.get("invalid_batch") or last.get("outcome") == "batch_approved":
        return False
    final = last.get("review_batch")
    if not final:
        # Materials remain in scope on reply, retry and recheck. Losing the
        # last manifest cannot turn a partial audit into a regular approval.
        return not any("review_batch" in a or a.get("invalid_batch") or a.get("operation") == "review_batch"
                       or a.get("outcome") == "batch_approved" for a in attempts)
    needed = final["total"]
    for attempt in reversed(attempts):
        batch = attempt.get("review_batch")
        if (not batch or attempt.get("round") != last.get("round") or batch["set_id"] != final["set_id"]
                or batch["total"] != final["total"]):
            return False
        if batch["index"] == needed + 1:
            continue  # Earlier question or interrupted attempt for an already accounted group.
        expected = "verified" if needed == final["total"] else "batch_approved"
        if batch["index"] != needed or attempt.get("outcome") != expected or attempt.get("review_issue"):
            return False
        needed -= 1
        if not needed:
            return True
    return False


def counts(tasks):
    """Count individual reviews and interventions without confusing a verdict with the gate decision."""
    result = dict(reviews=0, returned=0, request_changes=0, review_coverage=0, unresolved_findings=0,
                  incomplete=0, parent_reviews=0, rechecks=0, repairs=0)
    for task in tasks:
        for attempt in task["attempts"]:
            result["rechecks"] += attempt.get("operation") == "recheck"
            result["repairs"] += attempt.get("operation") == "repair"
            if attempt["phase"] == "review" or task["capability"] == "code_review":
                result["reviews"] += 1
                result["parent_reviews"] += bool(task.get("parent_review"))
                requested = (attempt.get("verdict") == "request_changes"
                             and attempt.get("status") not in ("needs_input", "failed", "blocked"))
                result["request_changes"] += requested
                issue = attempt.get("review_issue") or _issue(attempt)
                # An approval can fail multiple checks. Count that round only once.
                result["returned"] += requested or issue in ISSUES or attempt.get("outcome") == "changes_requested"
                if issue in ISSUES:
                    result[issue] += 1
    return result
