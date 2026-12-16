"""Read the coordinator's session snapshot for host history. No provider or container imports."""

import json
import math
import re
from datetime import datetime, timezone

import safe_files
from sessions import NATIVE_ID, safe_label

STATE = "reviewers/orchestration/tasks.json"
LIMIT = 32 * 1024 * 1024  # orchestrate.MAX_STATE
TASK_ID = re.compile(r"t-[0-9a-f]{20}")


def name(value):
    if not isinstance(value, str) or not NATIVE_ID.fullmatch(value):
        raise ValueError("Invalid identifier")
    return value


def text(value, limit=2000):
    if not isinstance(value, str):
        raise TypeError("Invalid text")
    value = safe_label(value)
    return value if len(value) <= limit else value[: limit - 1] + "…"


def strings(values, limit):
    if not isinstance(values, list):
        raise TypeError("Invalid list")
    return [text(value, 512) for value in values[:limit]]


def route_summary(route):
    result = {"agent": name(route["agent"]), "model": text(route["model"], 128)}
    for field in ("effort", "size"):
        if route.get(field):
            result[field] = name(route[field])
    if route.get("fallback") is True:
        result["fallback"] = True
    return result


def attempt_summary(attempt):
    item = dict(route_summary(attempt["route"]), phase=name(attempt["phase"]))
    if attempt.get("reported_model") and attempt["reported_model"] != item["model"]:
        item["reported_model"] = text(attempt["reported_model"], 128)
    if type(attempt.get("revision")) is int and attempt["revision"] > 0:
        item["revision"] = attempt["revision"]
    if attempt.get("error_kind"):
        item["error_kind"] = name(attempt["error_kind"])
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
    report = attempt.get("report")
    if report is not None:
        item["status"] = name(report["status"])
        item["summary"] = text(report["summary"])
        if report.get("verdict"):
            item["verdict"] = name(report["verdict"])
        for key in ("findings", "artifacts"):
            if report.get(key):
                item[key] = strings(report[key], 50)
    return item


def task_summary(key, task):
    if not TASK_ID.fullmatch(key) or task["task_id"] != key:
        raise ValueError("Invalid task ID")
    route = task["route"]
    if type(task["created_at"]) not in (int, float):
        raise ValueError("Invalid task time")
    created = datetime.fromtimestamp(task["created_at"], timezone.utc)
    attempts, revisions = task["attempts"], task.get("revisions", [])
    if not isinstance(attempts, list) or not isinstance(revisions, list):
        raise TypeError("Invalid task history")
    item = {
        "task_id": key,
        "plan_id": name(task["plan_id"]),
        "run_id": name(task["run_id"]),
        "created_at": created.isoformat(),
        "status": name(task["status"]),
        "capability": name(route["capability"]),
        "route": route_summary(route),
        "paths": strings(task["paths"], 256),
        "depends_on": strings(task["depends_on"], 32),
        "parallel": task.get("parallel") is True,
        "replans": len(revisions),
        "attempts": [attempt_summary(a) for a in attempts],
    }
    if task.get("error_kind"):
        item["error_kind"] = name(task["error_kind"])
    if item["status"] == "completed" and task.get("acceptance_evidence"):
        item["acceptance_evidence"] = text(task["acceptance_evidence"])
    return item


def snapshot(store, data, warnings):
    """One latest record per task, including earlier runs of a resumed conversation.

    The coordinator replaces tasks.json atomically. Do not concatenate per-run event logs
    (which have no reports), or copy assignments, private messages, file contents or raw logs.
    """
    path = store / STATE
    try:
        if not safe_files.no_links(path, store):
            raise ValueError("Linked task store")
        if not path.parent.exists():
            return []
        raw = safe_files.read(path, store, LIMIT)
        if len(raw) > LIMIT:
            raise ValueError("Task history too large")
        tasks = json.loads(raw.decode("utf-8"))["tasks"]
        if not isinstance(tasks, dict):
            raise TypeError("Invalid tasks")
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        warnings.add(f"{STATE} unreadable or invalid; orchestration tasks left out")
        return []
    result = []
    for key, task in tasks.items():
        try:
            origin = name(task["run_id"])
            if origin == data["run_id"] or (data.get("parent_run_id") and origin < data["run_id"]):
                result.append(task_summary(key, task))
        except (KeyError, TypeError, AttributeError, ValueError, OverflowError, OSError):
            warnings.add(f"{STATE} contains invalid task data; affected tasks left out")
    return sorted(result, key=lambda t: (t["created_at"], t["task_id"]))


def counts(tasks):
    reviews = [
        a for t in tasks for a in t["attempts"] if a["phase"] == "review" or t["capability"] == "code_review"
    ]
    completed = sum(t["status"] == "completed" for t in tasks)
    changes = sum(a.get("verdict") == "request_changes" for a in reviews)
    return f"委任 {len(tasks)} 件 / レビュー {len(reviews)} 件 / 差し戻し {changes} 件 / 完了 {completed} 件"
