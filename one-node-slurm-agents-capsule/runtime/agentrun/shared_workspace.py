"""Bounded evidence for live work. Never enumerate the tree, revert or apply."""
from subprocess import CalledProcessError

from review_snapshot import digest, git, private, read_file, safe_file
from routing import require

MAX_BYTES = 2 * 1024 * 1024


def validate_paths(paths):
    require(isinstance(paths, list) and len(paths) <= 64, "Supply up to 64 exact relative file names")
    for name in paths:
        require(isinstance(name, str) and 0 < len(name.encode()) <= 512 and name.isprintable()
                and not name.startswith("/") and not set(name.split("/")) & {"", "..", "."}
                and not private(name), "Unsafe or private evidence path")
    require(len(set(paths)) == len(paths), "Duplicate path")
    return paths


def evidence(repo, paths):
    """Only the named files. Missing files (including planned additions) have a null digest."""
    paths = validate_paths(paths)
    try:
        head = git(repo, "rev-parse", "--verify", "HEAD")
    except CalledProcessError:
        head = None  # new repository
    files, hashes, remaining = {}, {}, MAX_BYTES
    for name in paths:
        path = safe_file(repo / name, (repo,))
        try:
            data = read_file(path, (repo,), limit=remaining)
        except FileNotFoundError:
            hashes[name] = None
        else:
            remaining -= len(data)
            hashes[name] = digest(data)
            files[name] = data
    status = ""
    if paths:
        try:
            ignored = git(repo, "check-ignore", "--", *paths)
        except CalledProcessError as exc:
            if exc.returncode != 1:
                raise
        else:
            require(not ignored, "Ignored files cannot be used as evidence. The parent can inspect "
                    "an explicit experiment log privately with delegate_read_artifact.")
        status = git(repo, "--no-optional-locks", "--literal-pathspecs", "status", "--porcelain=v1",
                     "--no-renames", "-z", "--untracked-files=normal", "--", *paths, binary=True)
        status = status.decode("utf-8", "backslashreplace")
    return {"head": head, "hashes": hashes, "status": status}, files


def project_instructions(repo):
    parts = []
    for name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
        try:
            content = read_file(repo / name, (repo,), limit=65536)
        except FileNotFoundError:
            continue
        parts.append(name + "\n" + content.decode("utf-8"))
    return "\n".join(parts)
