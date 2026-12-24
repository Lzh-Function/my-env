"""One audit may require several independent, bounded reviewer sessions.

The original edit scope stays immutable. A group always includes the original
scope and common references, plus only the images assigned to that group.
"""
from __future__ import annotations

from dataclasses import dataclass

import review_materials
from review_snapshot import canonical, digest
from routing import require


@dataclass(frozen=True)
class Prepared:
    version: float | None
    plan: dict
    primary: list
    skipped: dict


def interrupted(task):
    return (task.get("phase") == "review" and task.get("status") == "unknown"
            and task.get("error_kind") == "service_interrupted" and "review_materials" in task
            and len(task["batch_approvals"]) < len(task["review_materials"]["groups"]))


def attempt_available(task):
    # Normal work and review decisions already have a round budget. Counting them
    # again here would prevent replies and retries late in a long audit.
    progress = {"execution_done", "batch_approved", "changes_requested", "verified"}
    return sum(a.get("outcome") not in progress for a in task["attempts"]) < 16


def reviewed_paths(task, materials=None):
    """Files actually checked by this review, independent of the writer's edit scope."""
    if materials is None:
        materials = task.get("review_materials", {})
    return set(task["paths"]) | set(materials.get("hashes", {}))


def selection(task, args):
    """Return (requests, primary, frozen names) or None, before any file I/O."""
    supplied = args.get("evidence_paths")
    if task is None:
        if supplied is None:
            return None
        return review_materials.validate_requests(supplied), args.get("paths", []), ()
    op = args.get("operation")
    pending = task["status"] == "needs_input"
    scope = op == "scope" and task["status"] == "needs_scope"
    alias = op in ("reply", "recheck") or (op == "scope" and pending)
    if "paths" in args and not alias and op not in ("scope", "replan"):
        raise ValueError("Additional paths require review reply, scope or recheck. "
                         "Use reference_paths on reply or replan to change investigation inputs.")
    prior = task.get("review_materials")
    extra = args.get("paths") if alias else None
    if supplied is None and extra is None and not (prior and (scope or op == "recheck")):
        return None
    require(scope or (alias and (task["phase"] == "review" or task["route"]["capability"] == "code_review")
                      and (pending if op != "recheck" else task["status"] in (
                          "changes_requested", "blocked", "stale", "verified", "completed", "unknown",
                          "cancelled", "dependency_failed", "failed"))),
            "Evidence is for a pending review question, review scope or recheck. "
            "Use reference_paths on reply or replan for an investigation.")
    # Additional evidence cannot silently replace files from the accepted scope.
    names = []
    for paths in (supplied, extra):
        if paths is not None:
            names.extend(review_materials.validate_requests(paths))
    primary = args.get("paths", task["paths"]) if scope else task["paths"]
    return list(dict.fromkeys(names)), primary, tuple(prior["hashes"]) if prior else ()


def reset(task, plan=None):
    """A new review round or a different evidence set invalidates all prior group approvals."""
    if plan is not None:
        task["review_materials"] = plan
    if "review_materials" in task:
        task["batch_approvals"] = []


def current(task):
    plan = task["review_materials"]
    index = len(task["batch_approvals"])
    paths = review_materials.batch_paths(plan, index)
    return dict(index=index + 1, total=len(plan["groups"]), paths=paths,
                bytes=sum(plan["sizes"][p] for p in paths), set_id=digest(canonical(plan)))


def progress(task):
    plan = task["review_materials"]
    approved = len(task["batch_approvals"])
    total = len(plan["groups"])
    return dict(index=min(approved + 1, total), total=total, approved=approved,
                files=len(plan["hashes"]), bytes=plan["bytes"])


def accept(task, attempt):
    """Record the one-based attempt number for each accepted batch in order."""
    if "review_materials" not in task:
        return True
    batch = current(task)
    require(attempt["review_batch"] == batch, "Review batch changed during execution")
    task["batch_approvals"].append(len(task["attempts"]))
    return batch["index"] == batch["total"]


def complete(task):
    """Confirm only a complete sequence of approvals over the same content and round."""
    try:
        if "review_materials" not in task:
            return "batch_approvals" not in task and not any("review_batch" in a for a in task["attempts"])
        plan = task["review_materials"]
        review_materials.validate_plan(plan)
        return _approvals_match(task, plan)
    except (KeyError, TypeError, ValueError, AttributeError, IndexError, RecursionError):
        return False


def _approvals_match(task, plan):
    proof = task["batch_approvals"]
    if (not isinstance(proof, list) or not proof or len(proof) != len(plan["groups"])
            or proof[-1] != len(task["attempts"]) or set(task["paths"]) != set(task["evidence"]["hashes"])
            or not set(task["paths"]).isdisjoint(plan["hashes"])):
        return False
    set_id = digest(canonical(plan))
    prior = 0
    for index, number in enumerate(proof, 1):
        if type(number) is not int or not prior < number <= len(task["attempts"]):
            return False
        prior = number
        attempt = task["attempts"][number - 1]
        batch = attempt.get("review_batch", {})
        names = plan["common"] + plan["groups"][index - 1]
        if (attempt.get("phase") != "review" or attempt.get("round") != task["round"]
                or attempt.get("before") != task["evidence"]
                or attempt.get("parent_revision") != task.get("parent_revision")
                or attempt.get("prerequisites", {}) != task["attempts"][-1].get("prerequisites", {})
                or attempt.get("outcome") != ("verified" if index == len(proof) else "batch_approved")
                or batch.get("index") != index or batch.get("total") != len(proof)
                or batch.get("set_id") != set_id
                or batch.get("paths") != names or batch.get("bytes") != sum(plan["sizes"][p] for p in names)):
            return False
    return True
