"""Collect public task report fields without importing any provider on the host.

The coordinator stores large reports outside tasks.json, which contains only a preview.
Keep searchable, verified projections in the private archive of the conversation, separate from
the index and any exported notes. Never copy a raw report, even for diagnostics.
"""

import hashlib
import json
import os
import re
from pathlib import Path

import safe_files
from sessions import NATIVE_ID

LIMIT = 8 * 1024 * 1024 + 64 * 1024  # task_report.STORED_LIMIT
LISTS = {"findings": 50, "questions": 50, "artifacts": 50, "checked_paths": 256}
DIGEST = re.compile("[0-9a-f]{64}")
CONTROLS = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))|"
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200b-\u200f\u202a-\u202e\u2060-\u206f"
    r"\ud800-\udfff\ufeff\ufff9-\ufffb\U000e0000-\U000e007f]"
)


def _public(report):
    if (not isinstance(report, dict) or report.get("status") not in ("done", "needs_input", "blocked", "failed")
            or not isinstance(report.get("summary"), str)):
        raise ValueError("Invalid report status or summary")
    result = {"status": report["status"], "summary": CONTROLS.sub("", report["summary"])}
    if "verdict" in report:
        if report["verdict"] not in ("approve", "request_changes", "incomplete"):
            raise ValueError("Invalid report verdict")
        result["verdict"] = report["verdict"]
    for key in LISTS:
        if key in report:
            values = report[key]
            if not isinstance(values, list) or len(values) > 1000 or not all(isinstance(s, str) for s in values):
                raise ValueError("Invalid report list")
            result[key] = [CONTROLS.sub("", s) for s in values]
    return result


def _truncated(report):
    return len(report["summary"]) > 2000 or any(
        len(report[key]) > limit or any(len(s) > 512 for s in report[key])
        for key, limit in LISTS.items() if key in report
    )


def _encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _unique(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate report keys")
    return value


def _digest(ref):
    sha = ref.get("sha256") if isinstance(ref, dict) else None
    if not isinstance(sha, str) or not DIGEST.fullmatch(sha):
        raise ValueError("Invalid report digest")
    if type(ref.get("bytes")) is not int or not 0 < ref["bytes"] <= LIMIT:
        raise ValueError("Invalid report size")
    return sha


def _verified(root, path, ref):
    raw = safe_files.read(path, root, ref["bytes"], single_link=True)
    if len(raw) != ref["bytes"] or hashlib.sha256(raw).hexdigest() != ref["sha256"]:
        raise ValueError("Report digest or length mismatch")
    return _public(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique))


def _reference(sha, size, number):
    return {"sha256": sha, "bytes": size, "report_attempt": number, "path": f"reports/{sha}.json"}


def _archive_digest(ref):
    sha = _digest(ref)
    if (type(ref.get("report_attempt")) is not int or ref["report_attempt"] < 1
            or ref.get("path") != f"reports/{sha}.json"):
        raise ValueError("Invalid archive reference")
    return sha


def storage(root, archive_id, session_key, create=False):
    """Share identical content only within one project and native conversation."""
    project = archive_id.rpartition("-")[2]
    if not NATIVE_ID.fullmatch(session_key) or not re.fullmatch("[0-9a-f]{16}", project):
        raise ValueError("Invalid conversation archive ID")
    parts = ("sessions", f"{session_key}-{project}")
    if create:
        os.close(safe_files.open_dir(root, parts, create=True))
    target = root.joinpath(*parts)
    if not safe_files.no_links(target, root):
        raise ValueError("Linked reports directory")
    return target


def read(target, ref):
    """Read an archive projection under the private conversation directory or raise ValueError."""
    try:
        sha = _archive_digest(ref)
        return _verified(target, Path(target) / "reports" / f"{sha}.json", ref)
    except (OSError, ValueError, RecursionError) as error:
        raise ValueError("Archived report unavailable or damaged") from error


def _store(target, name, raw):
    path = Path(target) / "reports" / name
    try:
        if safe_files.read(path, target, len(raw), single_link=True) == raw:
            return
    except FileNotFoundError:
        pass
    safe_files.write(path, raw, target)


def _archive(target, report, number, source):
    raw = _encode(report)
    if len(raw) > LIMIT:
        raise ValueError("Report too large")
    sha = hashlib.sha256(raw).hexdigest()
    os.close(safe_files.open_dir(target, ("reports",), create=True))
    _store(target, f"{sha}.json", raw)
    if source:
        # Source bytes may include private fields, so the two digests generally differ.
        # A digest-only map permits a later export after the original report disappeared.
        entry = {"sha256": sha, "bytes": len(raw), "source_sha256": source["sha256"], "source_bytes": source["bytes"]}
        _store(target, source["sha256"] + ".ref", _encode(entry))
    return _reference(sha, len(raw), number)


def _recover(target, source, number):
    path = Path(target) / "reports" / (source["sha256"] + ".ref")
    raw = safe_files.read(path, target, 512, single_link=True)
    if len(raw) > 512:
        raise ValueError("Invalid report map")
    entry = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    sha = _digest(entry)
    if (entry.get("source_sha256") != source["sha256"] or type(entry.get("source_bytes")) is not int
            or entry["source_bytes"] != source["bytes"]):
        raise ValueError("Wrong original report identity")
    ref = _reference(sha, entry["bytes"], number)
    return read(target, ref), ref


def collect(attempt, number, store, target, warnings, item):
    """Project one attempt and annotate its history item with any archive reference.

    store is the session root above reviewers/. target is the private conversation archive
    directory, or None to inspect without writing. Never discard the rest of a task
    if an external report is missing. Prefer a verified earlier copy to its preview.
    """
    source = attempt.get("report_ref")
    report = attempt.get("report")
    if "report_ref" in attempt:
        try:
            sha = _digest(source)
            if type(source.get("report_attempt")) is not int or source["report_attempt"] != number:
                raise ValueError("Wrong report attempt")
            try:
                report = _verified(store, Path(store) / "reviewers/orchestration/reports" / sha, source)
            except (OSError, ValueError, RecursionError):
                if target is None:
                    raise
                report, item["report_ref"] = _recover(target, source, number)
                item["report_recovered"] = True
                warnings.add("Original orchestration report unavailable, used a verified archive copy")
        except (OSError, ValueError, RecursionError):
            item["report_unavailable"] = item["truncated"] = True
            warnings.add("Orchestration report unavailable or damaged, only its preview may be available")
    if report is None:
        return None
    if not source and isinstance(report, dict) and report.get("truncated") is True:
        item["report_unavailable"] = item["truncated"] = True
        warnings.add("Orchestration report has only a preview and no original reference")
    try:
        if not source or item.get("report_unavailable"):
            report = _public(report)
    except ValueError:
        item["report_unavailable"] = True
        warnings.add("Invalid orchestration report omitted")
        return None
    if _truncated(report):
        item["truncated"] = True
    if (source or item.get("truncated")) and target is not None and not (
        item.get("report_recovered") or item.get("report_unavailable")
    ):
        try:
            item["report_ref"] = _archive(target, report, number, source)
        except (OSError, ValueError):
            item["report_unavailable"] = True
            warnings.add("Could not archive a full orchestration report")
    return report


def hits(tasks, target, words):
    """Yield task ID, attempt number and matching original terms for each archive hit."""
    terms = {word: word.lower() for word in words}
    if not terms:
        return
    cache = {}
    for task in tasks:
        if not isinstance(task, dict) or not isinstance(task.get("attempts"), list):
            continue
        for number, item in enumerate(task["attempts"], 1):
            if not isinstance(item, dict) or "report_ref" not in item:
                continue
            ref = item["report_ref"]
            try:
                sha = _archive_digest(ref)
                if ref["report_attempt"] != number:
                    continue
                key = sha, ref["bytes"]
                if key not in cache:
                    report = read(target, ref)
                    matched = set()
                    for field in report.values():
                        for line in field if isinstance(field, list) else [field]:
                            value = line.lower()
                            matched.update(word for word, term in terms.items() if term in value)
                    cache[key] = matched
                if cache[key]:
                    yield task.get("task_id"), number, cache[key]
            except ValueError:
                continue


def matches(tasks, target, words):
    """Match remaining search words across reports, keeping only term sets in memory."""
    remaining = set(words)
    for _, _, found in hits(tasks, target, remaining):
        remaining.difference_update(found)
        if not remaining:
            break
    return not remaining
