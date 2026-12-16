"""Bounded evidence for live work. Never enumerate the tree, revert or apply."""
import os
from subprocess import CalledProcessError, TimeoutExpired, run

from review_snapshot import (
    GIT,
    InputTooLarge,
    NotRegularFile,
    digest,
    git,
    private,
    read_file,
)
from routing import require

MAX_BYTES = 2 * 1024 * 1024
READ_FILES = 256
READ_BYTES = 16 * 1024 * 1024


def validate_paths(paths, *, max_files=64):
    require(isinstance(paths, list) and len(paths) <= max_files,
            f"Supply up to {max_files} relative paths")
    for name in paths:
        require(isinstance(name, str) and 0 < len(name.encode()) <= 512 and name.isprintable()
                and not name.startswith("/") and not set(name.split("/")) & {"", "..", "."}
                and not private(name) and not private(name.casefold())
                and not set(name.casefold().split("/")) & {".bashrc", ".workspace_rc", ".mcp.json"},
                "Unsafe or private evidence path")
    require(len(set(paths)) == len(paths), "Duplicate path")
    return paths


def ignored_paths(repo, names):
    """The ./ prefix keeps a leading colon literal. check-ignore rejects --literal-pathspecs."""
    if not names:
        return set()
    raw = b"".join(b"./" + name.encode() + b"\0" for name in names)
    # In a parent shell, a surrounding Git command may have selected a different worktree or index.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    result = run([*GIT, "-C", str(repo), "--no-optional-locks", "check-ignore", "-z", "--stdin"],
                 input=raw, capture_output=True, timeout=15, check=False, env=env)
    require(result.returncode in (0, 1), "Cannot verify Git ignore rules for these paths")
    return {name.decode().removeprefix("./") for name in result.stdout.split(b"\0") if name}


def check_ignored(repo, paths):
    require(not ignored_paths(repo, paths), "Ignored files cannot be used as evidence. The parent can inspect "
            "an explicit experiment log privately with delegate_read_artifact.")


def evidence(repo, paths, *, reading=False, contents=True):
    """Only the named files. Missing files (including planned additions) have a null digest."""
    paths = validate_paths(paths, max_files=READ_FILES if reading else 64)
    check_ignored(repo, paths)
    total = READ_BYTES if reading else MAX_BYTES
    files, hashes, remaining = {}, {}, total
    for name in paths:
        try:
            data = read_file(repo / name, (repo,), limit=remaining, single_link=True, reject_nested=True)
        except FileNotFoundError:
            hashes[name] = None
        except NotRegularFile as exc:
            raise ValueError("Expected an exact regular file. Use delegate_list to select files. "
                             "Only read-only tasks accept directories.") from exc
        except InputTooLarge as exc:
            raise ValueError(f"Selected inputs exceed {total // 2**20} MiB. "
                             "Use delegate_list to narrow the scope.") from exc
        else:
            remaining -= len(data)
            hashes[name] = digest(data)
            if contents:
                files[name] = data
    try:
        head = git(repo, "rev-parse", "--verify", "HEAD")
    except CalledProcessError:
        head = None  # new repository
    if reading:
        # These providers see only the supplied bytes. Unrelated commits and
        # changes in index state cannot change their input.
        return {"head": head, "hashes": hashes, "captured": True}, files
    status = ""
    if paths:
        status = git(repo, "--no-optional-locks", "--literal-pathspecs", "status", "--porcelain=v1",
                     "--no-renames", "-z", "--untracked-files=normal", "--", *paths, binary=True)
        status = status.decode("utf-8", "backslashreplace")
    return {"head": head, "hashes": hashes, "status": status}, files


def matches(repo, paths, expected):
    """A deleted, replaced, newly private or oversized input cannot be accepted."""
    captured = expected.get("captured", False)
    try:
        actual, _ = evidence(repo, paths, reading=captured, contents=False)
    except (ValueError, OSError, CalledProcessError, TimeoutExpired):
        return False
    return actual["hashes"] == expected["hashes"] if captured else actual == expected


def project_instructions(repo):
    parts = []
    for name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
        try:
            content = read_file(repo / name, (repo,), limit=65536, single_link=True)
        except FileNotFoundError:
            continue
        parts.append(name + "\n" + content.decode("utf-8"))
    return "\n".join(parts)
