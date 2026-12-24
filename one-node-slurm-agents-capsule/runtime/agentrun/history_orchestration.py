"""Read the coordinator's session snapshot for host history. No provider or container imports."""

import json
import math
import re

import history_events
import history_reports
import review_batches
from history_context import INVALID, exclusions, name, read, revision, stamp, strings, text

STATE = "reviewers/orchestration/tasks.json"
LIMIT = 32 * 1024 * 1024  # orchestrate.MAX_STATE
TASK_ID = re.compile(r"t-[0-9a-f]{20}")


def research_details(attempt):
    """Format bounded counts for both notes and the report picker."""
    counts = attempt.get("research")
    if not isinstance(counts, dict):
        return []
    fields = (("searches", "公開検索"), ("fetches", "公開資料取得"),
              ("workspace_files", "参照ファイル"), ("data_files", "マウント内ファイル"),
              ("data_directories", "マウント内ディレクトリ"))
    return [f"{label} {counts[key]} 件" for key, label in fields
            if type(counts.get(key)) is int and 0 < counts[key] < 10**6]


def route_summary(route):
    result = {"agent": name(route["agent"]), "model": text(route["model"], 128)}
    for field in ("effort", "size"):
        if route.get(field):
            result[field] = name(route[field])
    if route.get("fallback") is True:
        result["fallback"] = True
    return result


def attempt_summary(attempt, number, paths, store, target, warnings):
    item = dict(route_summary(attempt["route"]), phase=name(attempt["phase"]))
    if attempt.get("reported_model") and attempt["reported_model"] != item["model"]:
        item["reported_model"] = text(attempt["reported_model"], 128)
    if type(attempt.get("revision")) is int and attempt["revision"] > 0:
        item["revision"] = attempt["revision"]
    if attempt.get("error_kind"):
        item["error_kind"] = name(attempt["error_kind"])
    if attempt.get("gpu_status") in ("available", "busy", "disabled", "not_allocated", "unverified"):
        item["gpu_status"] = attempt["gpu_status"]
    # Grants and access receipts may carry private mount names or query text.
    # Show only the counts the provider actually used on this attempt.
    for proof, fields in (("observations", ("workspace_files", "data_files", "data_directories")),
                          ("web_sources", ("searches", "fetches"))):
        counts = attempt.get(proof)
        if isinstance(counts, dict):
            for key in fields:
                if type(counts.get(key)) is int and 0 < counts[key] < 10**6:
                    item.setdefault("research", {})[key] = counts[key]
    for key in ("parent_run_count", "extended_seconds", "idle_notices"):
        if type(attempt.get(key)) is int and attempt[key] > 0:
            item[key] = attempt[key]
    elapsed = attempt.get("elapsed")
    if type(elapsed) in (float, int) and math.isfinite(elapsed) and elapsed >= 0:
        item["seconds"] = round(elapsed, 2)
    usage = attempt.get("usage")
    if isinstance(usage, dict):
        for key in ("input_tokens", "output_tokens", "tokens"):
            if type(usage.get(key)) is int and usage[key] >= 0:
                item[key] = usage[key]
    # Only compare the declared scope. A delegate's artifact list is a separate self-report.
    if item["phase"] == "work" and "before" in attempt and "after" in attempt:
        before, after = attempt["before"]["hashes"], attempt["after"]["hashes"]
        if isinstance(before, dict) and isinstance(after, dict):
            changed = [path for path in before if path in after and before[path] != after[path]]
            if changed:
                item["changed_paths"] = strings(changed, 64)
    report = history_reports.collect(attempt, number, store, target, warnings, item)
    if item["phase"] == "review" or attempt["route"].get("capability") == "code_review":
        history_events.coverage(attempt, report, item, paths)
        if item.get("invalid_batch"):
            warnings.add("Invalid review batch metadata omitted")
    if report is not None:
        if target is None and (item.get("truncated") or attempt.get("report_ref")):
            item["report_unavailable"] = True
        item["status"] = name(report["status"])
        # Keep whitespace in short, already sanitized reports. The report
        # command can return these verbatim without another copy on disk.
        summary = report["summary"]
        item["summary"] = summary if len(summary) <= 2000 else text(summary)
        if report.get("verdict"):
            item["verdict"] = name(report["verdict"])
        for key, limit in history_reports.LISTS.items():
            if key in report:
                item[key] = [s if len(s) <= 512 else text(s, 512) for s in report[key][:limit]]
                if len(report[key]) > limit:
                    item[key + "_count"] = len(report[key])
    return item


def task_summary(key, task, store, target, warnings, events):
    if not TASK_ID.fullmatch(key) or task["task_id"] != key:
        raise ValueError("Invalid task ID")
    route = task["route"]
    attempts, revisions = task["attempts"], task.get("revisions", [])
    if not isinstance(attempts, list) or not isinstance(revisions, list):
        raise TypeError("Invalid task history")
    item = {
        "task_id": key,
        "plan_id": name(task["plan_id"]),
        "run_id": name(task["run_id"]),
        "created_at": stamp(task["created_at"]),
        "status": name(task["status"]),
        "capability": name(route["capability"]),
        "route": route_summary(route),
        "paths": strings(task["paths"], 256),
        "depends_on": strings(task["depends_on"], 32),
        "parallel": task.get("parallel") is True,
        "replans": len(revisions),
        "attempts": [attempt_summary(a, n, task["paths"], store, target, warnings)
                     for n, a in enumerate(attempts, 1)],
    }
    if task.get("updated_at"):
        item["updated_at"] = stamp(task["updated_at"])
    if task.get("parent_revision") or task.get("parent_review"):
        item["parent_review"] = True
        if task.get("parent_revision"):
            item["parent_revision"] = revision(task["parent_revision"])
        if task.get("parent_exclusions"):
            item["excluded_artifacts"] = exclusions(task["parent_exclusions"])
    if task.get("error_kind"):
        item["error_kind"] = name(task["error_kind"])
    if item["status"] == "completed" and task.get("acceptance_evidence"):
        item["acceptance_evidence"] = text(task["acceptance_evidence"])
    history_events.enrich(task, item, events)
    has_proof = "review_materials" in task or "batch_approvals" in task
    if item["status"] in ("verified", "completed") and (
            not history_events.complete_batch_review(item["attempts"])
            or (has_proof and not review_batches.complete(task))):
        warnings.add("Incomplete batch review history, approval not inferred")
        item["status"] = "unknown"
        for field in ("acceptance_evidence", "confirmed_at", "confirmed_run_id"):
            item.pop(field, None)
        if item["attempts"] and item["attempts"][-1].get("outcome") == "verified":
            item["attempts"][-1]["outcome"] = "unknown"
    return item


def as_of(task, history, events):
    """Clip a shared ledger at the first later attempt, replan or confirmation.

    A confirmation can happen without another provider attempt. In particular,
    never attribute its evidence to the launch that only requested a review.
    """
    future = history.future
    attempts, revisions = task["attempts"], task.get("revisions", [])
    cut = next((n for n, a in enumerate(attempts) if future(a.get("run_id"), a.get("started_at"))), len(attempts))
    plan = next((n for n, r in enumerate(revisions) if future(r.get("run_id"), r.get("at"))), len(revisions))
    if (cut == len(attempts) and plan == len(revisions)
            and not future(task.get("updated_run_id"), task.get("updated_at"))):
        return task
    result = dict(task, attempts=attempts[:cut], revisions=revisions[:plan])
    if plan < len(revisions):
        for field in ("route", "paths", "depends_on", "parallel"):
            result[field] = revisions[plan][field]
    # Only the latest snapshot owns this proof. An older run can use its own
    # attempt manifests, never a later revision's inventory or approvals.
    for field in ("acceptance_evidence", "error_kind", "updated_at", "updated_run_id",
                  "review_materials", "batch_approvals"):
        result.pop(field, None)
    # A torn journal may end before the last known provider attempt. Retain
    # attempts with independent provenance even when the last event was lost.
    partial = bool(events and events[-1]["attempt"] < cut and
                   all(a.get("run_id") in history.known for a in attempts[events[-1]["attempt"]:cut]))
    if events and not partial:
        last = events[-1]
        # Completed is a terminal state. A later task update contradicts that
        # assertion, so a journal alone cannot establish parent acceptance.
        if last["status"] == "completed" or last["attempt"] > cut:
            last = dict(last, status="unknown", error_kind=None)
            history.warnings.add("Inconsistent earlier task events, confirmation not inferred")
        result.update(status=last["status"], updated_at=last["timestamp"], updated_run_id=last["run_id"],
                      error_kind=last.get("error_kind"), attempts=attempts[:min(cut, last["attempt"])])
    else:
        latest = attempts[cut - 1] if cut else {}
        outcome = latest.get("outcome")
        result.update(status=outcome if outcome in history_events.OUTCOMES else "unknown",
                      error_kind=latest.get("error_kind"))
        history.warnings.add("Earlier task state incomplete, later changes omitted")
    if result["attempts"]:
        last = result["attempts"][-1]
        if result["status"] == "needs_scope" and isinstance(last.get("before", {}).get("hashes"), dict):
            result["paths"] = list(last["before"]["hashes"])
        if task.get("parent_revision") and last.get("parent_revision") != task["parent_revision"]:
            result.update(parent_review=True, parent_revision=last.get("parent_revision"))
            result.pop("parent_exclusions", None)
    return result


def snapshot(store, history, target):
    """Join as-of tasks to their run-local audit trail. Never archive private task instructions."""
    warnings = history.warnings
    try:
        raw = read(store, STATE, LIMIT)
        if raw is None:
            return []
        tasks = json.loads(raw)["tasks"]
        if not isinstance(tasks, dict):
            raise TypeError("Invalid tasks")
    except INVALID:
        warnings.add(f"{STATE} unreadable or invalid; orchestration tasks left out")
        return []
    result = []
    for key, task in tasks.items():
        try:
            origin = name(task["run_id"])
            if history.future(origin, task.get("created_at")):
                continue
            events = history.events.get(key, [])
            result.append(task_summary(key, as_of(task, history, events), store, target, warnings, events))
        except INVALID:
            warnings.add(f"{STATE} contains invalid task data; affected tasks left out")
    return sorted(result, key=lambda t: (t["created_at"], t["task_id"]))


def counts(tasks):
    detail = history_events.counts(tasks)
    completed = sum(t["status"] == "completed" for t in tasks)
    summary = (f"委任 {len(tasks)} 件 / レビュー {detail['reviews']} 件 / "
               f"差し戻し {detail['returned']} 件 / 完了 {completed} 件")
    # A repeated reply in one batch is another attempt, not another batch.
    batches = {(n, a.get("round"), b["set_id"], b["index"])
               for n, task in enumerate(tasks) for a in task["attempts"]
               if (b := a.get("review_batch")) and b["total"] > 1}
    if batches:
        rounds = len({key[:2] for key in batches})
        summary += f" / 分割監査 {rounds} ラウンド（{len(batches)} 組）"
    for key, label in (("parent_reviews", "親の作業の監査"), ("review_coverage", "監査範囲の不一致"),
                       ("incomplete", "確認不足"), ("rechecks", "再監査"), ("repairs", "修正")):
        if detail[key]:
            summary += f" / {label} {detail[key]} 件"
    for status, label in (("verified", "親の確認待ち"), ("needs_input", "回答待ち"),
                          ("needs_scope", "範囲指定待ち"), ("unknown", "状態不明")):
        count = sum(t["status"] == status for t in tasks)
        if count:
            summary += f" / {label} {count} 件"
    return summary


def context_counts(records):
    plans = {p["plan_id"]: p for p in records["plans"]}
    parent, notices = records["parent"], records["notifications"]
    summary = []
    if plans:
        opened = sum(p["status"] == "open" for p in plans.values())
        summary.append(f"計画 {len(plans)} 件（進行中 {opened} 件）")
    if parent:
        due = next((p["review_due"] for p in reversed(parent) if "review_due" in p), False)
        edits = sum(p["kind"] == "edit" for p in parent)
        activity = f"親の編集 {edits} 回" if edits else "親の直接作業の記録あり"
        summary.append(activity + ("（要監査）" if due else ""))
    if notices:
        pending = sum(n["state"] == "pending" for n in notices)
        unknown = sum(n["state"] == "unconfirmed" for n in notices)
        extra = f"、配信未確認 {unknown} 件" if unknown else ""
        summary.append(f"通知 {len(notices)} 件（配信待ち {pending} 件{extra}）")
    return " / ".join(summary)
