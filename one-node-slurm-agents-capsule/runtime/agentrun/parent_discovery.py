"""Bounded, read-only worktree discovery for the interactive parent and captured inputs."""
import json
import os
import stat
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from parent_artifact import SENSITIVE_NAME
from review_snapshot import read_file
from routing import require
from shared_workspace import READ_BYTES, READ_FILES, ignored_paths, validate_paths

MAX_ENTRIES = 50000
MAX_OUTPUT = 128 * 1024
SEARCH_FILES = 4096
SEARCH_BYTES = 64 * 1024 * 1024
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _path(name, *, root=False):
    if isinstance(name, str):
        name = name.removesuffix("/")
    if root and name == ".":
        return name
    validate_paths([name])
    return name


@contextmanager
def _directory(repo, path):
    """Check every component, including ancestors of an explicitly requested subdirectory."""
    fd = os.open(repo, DIR_FLAGS)
    try:
        for part in Path(path).parts:
            child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            try:
                os.stat(".git", dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise ValueError("Nested repositories are outside the discovery scope")
        yield fd
    finally:
        os.close(fd)


def _size(info):
    if stat.S_ISDIR(info.st_mode):
        return None
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Expected a regular workspace file without links")
    return info.st_size


def _inspect(repo, name, *, allow_missing=False):
    if name == ".":
        return None
    path = Path(name)
    try:
        with _directory(repo, path.parent) as fd:
            return _size(os.stat(path.name, dir_fd=fd, follow_symlinks=False))
    except FileNotFoundError:
        if allow_missing:
            return 0  # Keep an exact absent path for evidence() to record its null digest.
        raise ValueError("Workspace path not found") from None
    except OSError as error:
        raise ValueError("Cannot inspect workspace path without following links") from error


class _Scope:
    """Scan one level at a time so Git checks a batch before any descent or content read."""

    def __init__(self, repo):
        self.repo = repo
        self.skipped = Counter()
        self.visited = 0
        self.folders = set()
        self.truncated = False

    def _children(self, folder):
        with _directory(self.repo, folder) as fd, os.scandir(fd) as entries:
            for entry in entries:
                if self.visited >= MAX_ENTRIES:
                    self.truncated = True
                    return
                self.visited += 1
                name = entry.name if folder == "." else folder + "/" + entry.name
                try:
                    _path(name)
                    # Explicit source names such as auth.py can still be requested.
                    if any(SENSITIVE_NAME.search(part) for part in name.casefold().split("/")):
                        self.skipped["sensitive_name"] += 1
                        continue
                    yield name, _size(entry.stat(follow_symlinks=False))
                except (ValueError, OSError):
                    self.skipped["excluded"] += 1

    def walk(self, path, recursive):
        pending = [path]
        while pending and not self.truncated:
            level = {}
            for folder in pending:
                if folder in self.folders:
                    continue  # An overlapping input has already enumerated this subtree.
                self.folders.add(folder)
                try:
                    level.update(self._children(folder))
                except (ValueError, OSError):
                    if folder == path:
                        raise ValueError("Expected an accessible directory outside nested repositories") from None
                    self.skipped["excluded"] += 1
                if self.truncated:
                    break
            ignored = ignored_paths(self.repo, level)
            if ignored:
                self.skipped["ignored"] += len(ignored)
            pending = []
            for name in sorted(level.keys() - ignored):
                size = level[name]
                if size is None:
                    if recursive:
                        pending.append(name)
                        continue
                    try:
                        with _directory(self.repo, name):
                            pass  # Do not list a nested repository even on a shallow page.
                    except (ValueError, OSError):
                        self.skipped["excluded"] += 1
                        continue
                yield name, size

    def page(self, path, offset, next_offset=None, **data):
        result = dict(path=path, offset=offset, next_offset=next_offset, skipped=dict(self.skipped),
                      truncated=self.truncated or next_offset is not None, parent_only=True, **data)
        if self.truncated:
            result["warning"] = f"Discovery limited to {MAX_ENTRIES} entries. Narrow the directory path."
        elif self.skipped["too_large"]:
            result["warning"] = (f"Search skips files over {READ_BYTES // 2**20} MiB. "
                                 "Use delegate_list for sizes and delegate_read for a selected text file.")
        return result


def _request(repo, path, offset, limit, maximum):
    require(type(offset) is int and offset >= 0, "Expected a nonnegative offset")
    require(type(limit) is int and 1 <= limit <= maximum, f"Expected a limit between 1 and {maximum}")
    name = _path(path, root=True)
    require(name == "." or not ignored_paths(repo, [name]),
            "Ignored path. Use delegate_read_artifact for an exact log.")
    return name


def list_files(repo, path=".", *, recursive=False, offset=0, limit=200):
    """List direct children or, recursively, safe files only. Never load file contents."""
    require(type(recursive) is bool, "Expected a boolean recursive flag")
    path = _request(repo, path, offset, limit, 500)
    scope = _Scope(repo)
    entries, budget = [], MAX_OUTPUT - 4096
    for index, (name, size) in enumerate(scope.walk(path, recursive)):
        if index < offset:
            continue
        entry = {"path": name, "type": "directory"} if size is None else {"path": name, "type": "file", "size": size}
        budget -= len(json.dumps(entry)) + 2
        if len(entries) == limit or budget < 0:
            return scope.page(path, offset, index, entries=entries)
        entries.append(entry)
    return scope.page(path, offset, entries=entries)


def _matches(text, query, start):
    """One match per line with a bounded excerpt, even for single-line data files."""
    number = text.count("\n", 0, start) + 1
    while (pos := text.find(query, start)) >= 0:
        number += text.count("\n", start, pos)
        left = text.rfind("\n", 0, pos) + 1
        right = text.find("\n", pos)
        begin = max(left, pos - 128)
        excerpt = text[begin:min(right if right >= 0 else len(text), begin + 768)].rstrip("\r")
        yield pos, {"line": number, "column": pos - left + 1, "text": excerpt}
        if right < 0:
            break
        start, number = right + 1, number + 1


def search_files(repo, query, path=".", *, offset=0, limit=100):
    """Literal UTF-8 search. Pass next_offset back unchanged while the live tree is stable."""
    require(isinstance(query, str) and 0 < len(query.encode()) <= 512
            and not any(c in query for c in "\0\r\n"), "Expected a single-line literal of 1-512 UTF-8 bytes")
    path = _request(repo, path, offset, limit, 200)
    scope = _Scope(repo)
    size = _inspect(repo, path)
    files = scope.walk(path, True) if size is None else [(path, size)]
    matches, budget = [], MAX_OUTPUT - 4096
    scanned = total = cursor = 0
    for name, size in files:
        # Reserve size + 1 cursor positions per file. A character position always fits
        # in its UTF-8 byte length, so completed files can be skipped without rereading.
        base, cursor = cursor, cursor + size + 1
        if cursor <= offset:
            continue
        if size > READ_BYTES:
            scope.skipped["too_large"] += 1
            continue
        if scanned == SEARCH_FILES or total + size > SEARCH_BYTES:
            return scope.page(path, offset, base, matches=matches)
        scanned += 1
        total += size
        try:
            raw = read_file(repo / name, (repo,), limit=size, single_link=True, reject_nested=True)
            if b"\0" in raw:
                scope.skipped["binary"] += 1
                continue
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            scope.skipped["binary"] += 1
            continue
        except (OSError, ValueError):
            scope.skipped["unavailable"] += 1
            continue
        for pos, match in _matches(text, query, max(0, offset - base)):
            match["path"] = name
            budget -= len(json.dumps(match)) + 2
            if len(matches) == limit or budget < 0:
                return scope.page(path, offset, base + pos, matches=matches)
            matches.append(match)
    return scope.page(path, offset, matches=matches)


def expand_inputs(repo, paths, *, skipped=None):
    """Freeze a reader's exact scope before launch. A budget never silently clips it."""
    require(isinstance(paths, list) and len(paths) <= READ_FILES, f"Supply up to {READ_FILES} input paths")
    names = [_path(path) for path in paths]
    require(not ignored_paths(repo, names), "Ignored files cannot be used as evidence. Use delegate_read_artifact.")
    scope = _Scope(repo)
    files = {}
    total = 0
    for path, name in zip(paths, names, strict=True):
        if name in files and not path.endswith("/"):
            continue
        size = _inspect(repo, name, allow_missing=not path.endswith("/"))
        require(size is None or not path.endswith("/"), "Expected an input directory")
        items = scope.walk(name, True) if size is None else [(name, size)]
        found = size is None and any(p.startswith(name + "/") for p in files)
        for candidate, length in items:
            found = True
            if candidate in files:
                continue
            files[candidate] = length
            total += length
            require(len(files) <= READ_FILES and total <= READ_BYTES,
                    f"Captured inputs exceed {READ_FILES} files or {READ_BYTES // 2**20} MiB. "
                    "Narrow paths with delegate_list or delegate_search before retrying.")
        require(not scope.truncated, "Too many directory entries. Narrow inputs with delegate_list.")
        require(found, "No eligible input files in directory. Check delegate_list for excluded entries.")
    if skipped is not None:
        skipped.update(scope.skipped)
    return validate_paths(list(files), max_files=READ_FILES)
