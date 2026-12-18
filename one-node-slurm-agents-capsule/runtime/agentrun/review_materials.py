"""Freeze supplemental review inputs separately from an implementer's write scope.

A plan contains only names, digests, sizes and a deterministic image partition.
The review worker reads the shared references and one image group at a time.
"""
import fnmatch
import os
import re
from collections.abc import Iterable
from pathlib import Path
from subprocess import TimeoutExpired

import parent_artifact
import parent_discovery
from review_snapshot import InputTooLarge, digest, read_file
from routing import require
from shared_workspace import check_ignored, validate_paths

MAX_FILES = 256
MAX_BYTES = 256 * 1024 * 1024
MAX_COMMON = 64 * 1024 * 1024
MAX_IMAGE = 20 * 1024 * 1024  # review_inputs.view_image
BATCH_IMAGES = 8
BATCH_BYTES = 24 * 1024 * 1024
IMAGES = {
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".gif": (b"GIF87a", b"GIF89a"),
    ".webp": (b"RIFF",),
}


def limits():
    return {"files": MAX_FILES, "bytes": MAX_BYTES, "common_bytes": MAX_COMMON, "image_bytes": MAX_IMAGE,
            "images_per_batch": BATCH_IMAGES, "image_bytes_per_batch": BATCH_BYTES}


def _path(name, *, pattern=False):
    validate_paths([name])
    require(not any(p.startswith(".") or parent_artifact.SENSITIVE_NAME.search(p) for p in name.casefold().split("/")),
            "Supply non-private review material paths")
    folder, _, file = name.rpartition("/")
    require(not any(c in name for c in "[]{}\\:") and not any(c in folder for c in "*?")
            and "**" not in file and file.strip("*?.") and (pattern or not any(c in file for c in "*?")),
            "Supply relative file names. Only * and ? within a specific final name are supported.")


def validate_requests(paths):
    """Check the request syntax without touching the workspace or expanding patterns."""
    require(isinstance(paths, list) and 0 < len(paths) <= MAX_FILES, f"Supply 1-{MAX_FILES} review materials")
    for name in paths:
        _path(name, pattern=True)
    return list(dict.fromkeys(paths))


def _expand(repo, requests, primary, frozen):
    exact, folders = set(), {}
    # Prior names stay mandatory, even when a new glob no longer matches one.
    require(isinstance(frozen, Iterable) and not isinstance(frozen, (str, bytes)), "Invalid frozen review paths")
    for index, name in enumerate(frozen):
        require(index < MAX_FILES, f"Review materials exceed {MAX_FILES} files")
        _path(name)
        require(name not in primary, "Frozen review materials cannot become primary paths")
        exact.add(name)
    for name in requests:
        if "*" not in name and "?" not in name:
            exact.add(name)
        else:
            folder, _, pattern = name.rpartition("/")
            folders.setdefault(folder, set()).add(pattern)
    exact.difference_update(primary)
    require(len(exact) <= MAX_FILES, f"Review materials exceed {MAX_FILES} files")
    if folders:
        check_ignored(repo, [f for f in folders if f])
    visited = 0
    for folder, patterns in folders.items():
        missing = patterns.copy()
        # One bounded, descriptor-relative scan per directory. Never follow links
        # or silently drop unsafe matches and present a partial review as complete.
        with parent_discovery._directory(repo, folder) as fd, os.scandir(fd) as entries:
            for entry in entries:
                visited += 1
                require(visited <= parent_discovery.MAX_ENTRIES, "Too many entries. Narrow the review material paths.")
                hits = [p for p in patterns if fnmatch.fnmatchcase(entry.name, p)]
                if not hits:
                    continue
                missing.difference_update(hits)
                name = f"{folder}/{entry.name}" if folder else entry.name
                _path(name)
                if name not in primary:
                    exact.add(name)
                    require(len(exact) <= MAX_FILES, f"Review materials exceed {MAX_FILES} files")
        require(not missing, "No review material matched " + min(missing, default=""))
    require(exact, "Additional review materials must include a file outside the primary scope")
    return sorted(exact)


def _layout(hashes, sizes):
    """Recompute all grouping and budget decisions, including for persisted plans."""
    require(isinstance(hashes, dict) and isinstance(sizes, dict) and 0 < len(hashes) <= MAX_FILES
            and sizes.keys() == hashes.keys(), "Invalid review material inventory")
    for name, sha in hashes.items():
        _path(name)
        require(isinstance(sha, str) and re.fullmatch("[0-9a-f]{64}", sha)
                and type(sizes[name]) is int and sizes[name] >= 0, "Invalid review material digest or size")
    total = sum(sizes.values())
    require(total <= MAX_BYTES, "Review materials exceed the total byte limit")
    common, groups = [], [[]]
    common_size = group_size = 0
    for name in sorted(hashes):
        size = sizes[name]
        if Path(name).suffix.lower() not in IMAGES:
            common.append(name)
            common_size += size
            require(common_size <= MAX_COMMON, "Shared review references exceed the common byte limit")
            continue
        require(size <= MAX_IMAGE and size <= BATCH_BYTES, "Review image exceeds the per-image byte limit")
        if len(groups[-1]) >= BATCH_IMAGES or group_size + size > BATCH_BYTES:
            groups.append([])
            group_size = 0
        groups[-1].append(name)
        group_size += size
    return {"hashes": hashes, "sizes": sizes, "bytes": total, "common": common, "groups": groups}


def _read(repo, name, limit):
    try:
        data = read_file(repo / name, (repo,), limit=limit, single_link=True, reject_nested=True)
    except InputTooLarge as error:
        raise ValueError(f"Review material {name} needs {error.size} bytes, only {limit} available. "
                         "Choose a smaller file or narrow the selection.") from error
    except OSError as error:
        raise ValueError(f"Cannot read review material {name}. Check the path and permissions.") from error
    suffix = Path(name).suffix.lower()
    if suffix in IMAGES:
        require(data.startswith(IMAGES[suffix]) and (suffix != ".webp" or data[8:12] == b"WEBP"),
                f"Review image has the wrong file signature: {name}")
    elif suffix == ".pdf":
        require(data.startswith(b"%PDF-"), f"Review PDF has the wrong file signature: {name}")
    else:
        # Reuse the whole-file UTF-8 and credential checks, including across chunks.
        return data, parent_artifact.page(data, name)["sha256"]
    return data, digest(data)


def prepare(repo, paths, *, primary=(), frozen=()):
    """Combine new requests with previously frozen names and recheck all selected bytes."""
    requests = [] if paths == [] and frozen else validate_requests(paths)
    try:
        names = _expand(repo, requests, set(primary), frozen)
        check_ignored(repo, names)
    except (OSError, TimeoutExpired) as error:
        raise ValueError("Cannot safely expand review materials or check Git ignore rules") from error
    hashes, sizes = {}, {}
    remaining, common = MAX_BYTES, MAX_COMMON
    for name in names:
        image = Path(name).suffix.lower() in IMAGES
        data, hashes[name] = _read(repo, name, min(remaining, MAX_IMAGE if image else common))
        sizes[name] = len(data)
        remaining -= len(data)
        if not image:
            common -= len(data)
        del data
    return _layout(hashes, sizes)


def validate_plan(plan):
    require(isinstance(plan, dict) and type(plan.get("bytes")) is int
            and _layout(plan.get("hashes"), plan.get("sizes")) == plan, "Invalid review material plan")


def batch_paths(plan, index):
    """The complete list the reviewer must check for this zero-based batch."""
    validate_plan(plan)
    require(type(index) is int and 0 <= index < len(plan["groups"]), "Invalid review material batch")
    return plan["common"] + plan["groups"][index]


def capture(repo, plan, index):
    """Refuse drift or a newly unsafe selection before handing it to the reviewer."""
    names = batch_paths(plan, index)
    try:
        check_ignored(repo, names)
    except (OSError, TimeoutExpired) as error:
        raise ValueError("Cannot check Git ignore rules for review materials") from error
    result = {}
    for name in names:
        data, sha = _read(repo, name, plan["sizes"][name])
        require(sha == plan["hashes"][name] and len(data) == plan["sizes"][name],
                f"Review material changed: {name}")
        result[name] = data
    return result


def matches(repo, plan):
    """Recheck all frozen files before accepting the review or using its approval."""
    try:
        validate_plan(plan)
        check_ignored(repo, list(plan["hashes"]))
        # The reviewer only ever receives bytes vetted at capture. Confirmation
        # needs identity, not a second credential scan of unchanged large CSVs
        # under the scheduler lock. Recheck path safety on every open.
        for name, expected in plan["hashes"].items():
            data = read_file(repo / name, (repo,), limit=plan["sizes"][name], single_link=True, reject_nested=True)
            if len(data) != plan["sizes"][name] or digest(data) != expected:
                return False
            del data
        return True
    except (OSError, ValueError, TimeoutExpired):
        return False
