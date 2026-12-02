"""Bounded, explicit review inputs. No repository code is executed here."""

import errno
import fnmatch
import hashlib
import json
import os
import signal
import stat
import subprocess
import tempfile
import time
from pathlib import Path

MAX_FILE = 64 * 1024 * 1024
MAX_TOTAL = 512 * 1024 * 1024
MAX_FILES = 10000
# manifest.json lists at most this many excluded paths; the rest are counted per reason.
MAX_EXCLUDED = 1000
# A recheck diffs a changed text file only up to this size and line count (each side); larger
# changes are listed in prior/changes.json without a line diff (see line_diff).
DIFF_FILE_BYTES = 4 * 1024 * 1024
DIFF_LINES = 20000
DIFF_SECONDS = 120
PRIVATE = {
    ".git",
    ".agent-runs",
    ".agentrun",
    ".ssh",
    ".aws",
    ".gnupg",
    ".codex",
    ".claude",
    ".gemini",
    ".antigravity",
    ".reviewer",
    "node_modules",
    ".venv",
    "__pycache__",
    # Folders that conventionally hold credentials under ordinary file names
    # (secrets/db_password.txt, .kube/config, .docker/config.json).
    "secrets",
    ".secrets",
    ".kube",
    ".docker",
}
SPECIAL = {"AGENTS.md", "CLAUDE.md", "GEMINI.md", ".mcp.json"}
# Credentials commonly left in a repository. The snapshot goes to another provider, so these are
# never copied, even when they are not ignored by Git.
SECRET_NAMES = {
    "auth.json", ".credentials.json", "antigravity-oauth-token", ".netrc", "_netrc",
    ".git-credentials", ".npmrc", ".pypirc", ".pgpass", ".envrc", ".htpasswd", ".s3cfg",
    ".boto", ".dockercfg", "credentials.json", "id_rsa", "id_dsa", "id_ecdsa",
    "id_ed25519", "id_ecdsa_sk", "id_ed25519_sk", "secrets.yaml", "secrets.yml", "secrets.json",
    "secrets.toml", "secrets.env", ".secrets", "kubeconfig",
}
SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx", ".env")
SECRET_PATTERNS = ("*credentials*.json", "client_secret*.json", "service-account*.json",
                   "service_account*.json", "*.tfstate", "*.tfstate.backup")


class InputTooLarge(ValueError):
    def __init__(self, path, size):
        self.size = size
        super().__init__(
            f"Input exceeds the {MAX_FILE / 1024 / 1024:g} MiB file size limit "
            f"({size} bytes): {path}"
        )


class SymlinkInput(ValueError):
    pass


def digest(value):
    return hashlib.sha256(value).hexdigest()


def canonical(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def text(value):
    """Git output as text; a file name that is not UTF-8 stays visible instead of failing."""
    return value.decode("utf-8", "backslashreplace")


def git(repo, *args, binary=False):
    # --no-optional-locks: the status checks here must never take index.lock from the worker's git.
    result = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
            str(repo),
            *args,
        ],
        capture_output=True,
        timeout=30,
        check=True,
    )
    return result.stdout if binary else result.stdout.decode("utf-8").strip()


def private(path):
    return any(
        part in PRIVATE
        or part in SECRET_NAMES
        or part.startswith(".env.")
        or part.endswith(SECRET_SUFFIXES)
        or any(fnmatch.fnmatchcase(part.lower(), pattern) for pattern in SECRET_PATTERNS)
        for part in Path(path).parts
    )


class NotRegularFile(ValueError):
    pass


def safe_file(path, roots):
    """Reject symlinks in every component, including links back inside a root."""
    path = Path(os.path.abspath(path))
    root = next((r for r in roots if path.is_relative_to(r)), None)
    if root is None or private(path.relative_to(root)):
        raise ValueError(
            "Input is outside allowed roots or contains private/cache data: "
            + str(path)
        )
    current = root
    for part in path.relative_to(root).parts:
        current = current / part
        if current.is_symlink():
            raise SymlinkInput("Symlink inputs are not supported: " + str(path))
    return path


def read_file(path, roots):
    path = safe_file(path, roots)
    root = next(r for r in roots if path.is_relative_to(r))
    parts = path.relative_to(root).parts
    if not parts:
        raise ValueError("Input must be a regular file")
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # Resolve every component relative to an open directory descriptor, so
        # replacing a parent directory with a symlink cannot escape the roots.
        for part in parts[:-1]:
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
            )
            os.close(directory)
            directory = child
        fd = os.open(
            parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    finally:
        os.close(directory)
    # A directory (a submodule, a nested repository) opens too; refuse it before reading.
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise NotRegularFile("Input is not a regular file: " + str(path))
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if before.st_size > MAX_FILE:
            raise InputTooLarge(path, before.st_size)
        content = stream.read(MAX_FILE + 1)
        after = os.fstat(stream.fileno())
        if len(content) > MAX_FILE:
            raise InputTooLarge(path, len(content))
        if (
            before.st_size,
            before.st_mtime_ns,
            before.st_ino,
        ) != (after.st_size, after.st_mtime_ns, after.st_ino):
            raise ValueError("Input changed while being read: " + str(path))
    return content


def check_include(name, repo, run):
    """Reject an explicit input before a reviewer starts; capture applies the same rules."""
    repo, run = Path(repo).resolve(), Path(run).resolve()
    path = Path(os.path.abspath(name if Path(name).is_absolute() else repo / name))
    if path.is_relative_to(repo) and private(path.relative_to(repo)):
        raise ValueError("Private/cache input cannot be included: " + str(path))
    safe_file(path, (repo, run / "artifacts", run / "reviews"))
    if not path.is_file():
        raise ValueError("Included input is not an existing regular file: " + str(path))
    if path.stat().st_size > MAX_FILE:
        raise ValueError(
            str(InputTooLarge(path, path.stat().st_size))
            + "; include its source (for example LaTeX or CSV) or a smaller excerpt instead"
        )


def brief_file(value, repo, run):
    """Validate the file-path contract before scheduling or installing a reviewer."""
    if not isinstance(value, str) or not value or "\n" in value or "\0" in value:
        raise ValueError(
            "brief must be an existing UTF-8 file path, not the brief text"
        )
    path = Path(value) if Path(value).is_absolute() else Path(repo) / value
    try:
        content = read_file(
            path, (Path(repo), Path(run) / "artifacts", Path(run) / "reviews")
        )
    except (FileNotFoundError, NotADirectoryError) as error:
        raise ValueError(
            "brief must name an existing file; write the brief under /runs/artifacts first"
        ) from error
    except OSError as error:
        if error.errno == errno.ENAMETOOLONG:
            raise ValueError(
                "brief is a file path, not inline text (path is too long)"
            ) from error
        raise
    if not content.strip():
        raise ValueError("Review brief file is empty")
    try:
        content.decode("utf-8")
    except UnicodeError as error:
        raise ValueError("Review brief must be a UTF-8 text file") from error
    return path


def bounded_patch(repo, selected, limit):
    """Bound Git's patch output as well as the copied working-tree files."""
    if not selected:
        return b""
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(
            [
                "git",
                "--no-optional-locks",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=/dev/null",
                "-C",
                str(repo),
                "--literal-pathspecs",
                "diff",
                "-p",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                *selected,
            ],
            stdout=output,
            stderr=errors,
            start_new_session=True,
        )
        deadline = time.monotonic() + 30
        try:
            while process.poll() is None:
                if os.fstat(output.fileno()).st_size > limit:
                    return None
                if time.monotonic() >= deadline:
                    raise TimeoutError("Review patch acquisition deadline exceeded")
                time.sleep(0.02)
            if process.returncode:
                errors.seek(0)
                raise ValueError(
                    "Could not capture review patch: "
                    + errors.read(4096).decode(errors="replace")
                )
            output.seek(0)
            patch = output.read(limit + 1)
            return patch if len(patch) <= limit else None
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=2)


def capture(
    repo, run, destination, base, includes, brief, baseline, excludes=(), cancelled=None
):
    deadline = time.monotonic() + 120
    repo, run, destination = (
        Path(repo).resolve(),
        Path(run).resolve(),
        Path(destination),
    )
    roots = (repo, run / "artifacts", run / "reviews")
    # Without Git (base None) only the brief and the included files are captured, with no patch.
    head = status = index_hash = None
    names, changed = set(), set()
    entries, omitted, excluded, total = [], [], [], 0
    unlisted = {}

    def exclude(path, reason):
        # A repository full of caches must not turn manifest.json into a list of them.
        if len(excluded) < MAX_EXCLUDED:
            excluded.append({"path": str(path), "reason": reason})
        else:
            unlisted[reason] = unlisted.get(reason, 0) + 1

    undecodable = set()

    def listed(output):
        """Paths from `git ... -z`; a name that is not UTF-8 cannot be recorded, so it is excluded."""
        result = set()
        for raw in output.split(b"\0"):
            if not raw:
                continue
            try:
                result.add(raw.decode("utf-8"))
            except UnicodeDecodeError:
                if raw not in undecodable:
                    undecodable.add(raw)
                    exclude(repo / text(raw), "file name is not UTF-8")
        return result

    if base is not None:
        base = git(repo, "rev-parse", "--verify", base + "^{commit}")
        head = git(repo, "rev-parse", "HEAD")
        status = git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=no", binary=True)
        index_hash = digest(git(repo, "ls-files", "--stage", "-z", binary=True))
        names = listed(git(repo, "ls-files", "-z", binary=True))
        changed = listed(git(repo, "diff", "--name-only", "-z", "--no-renames", base, binary=True))
        # New files the worker has not added yet are part of the work; .gitignore marks what is not.
        # Untracked caches and virtual environments (PRIVATE folders) are not even listed.
        changed.update(listed(git(
            repo, "ls-files", "-z", "--others", "--exclude-standard", "--", ".",
            *(":(exclude,glob)**/" + name + "/**" for name in sorted(PRIVATE - {".git"})),
            binary=True,
        )))
        names.update(changed)
    # Leave room for the manifest, patch, and subsequent round context.
    payload_limit = MAX_TOTAL - min(MAX_FILE, MAX_TOTAL // 4)

    def add(path, category, explicit=False):
        nonlocal total
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError("Review cancelled during snapshot acquisition")
        if time.monotonic() >= deadline:
            raise TimeoutError("Review snapshot acquisition deadline exceeded")
        path = Path(os.path.abspath(path))
        is_private = (
            private(path.relative_to(repo))
            if path.is_relative_to(repo)
            else private(path.name)
        )
        if is_private:
            if explicit:
                raise ValueError("Private/cache input cannot be included: " + str(path))
            exclude(path, "private/cache")
            return
        if len(entries) >= MAX_FILES:
            raise ValueError("Too many review files; exclude irrelevant paths")
        if not path.exists() and not path.is_symlink():
            entries.append(
                {"original": str(path), "path": None, "sha256": None, "deleted": True}
            )
            return
        try:
            content = read_file(path, roots)
        except SymlinkInput:
            if explicit:
                raise
            # A tracked link is not followed; its target is reviewed only where it is tracked itself.
            exclude(path, "symlink (not followed)")
            return
        except NotRegularFile:
            if explicit:
                raise
            # A submodule (gitlink) or an untracked nested repository is listed as a folder.
            exclude(path, "not a regular file (submodule, nested repository or special file)")
            return
        except InputTooLarge as error:
            if explicit:
                raise
            omitted.append(
                {
                    "path": str(path),
                    "reason": str(error),
                    "size": error.size,
                    "limit_bytes": MAX_FILE,
                }
            )
            return
        if total + len(content) > payload_limit:
            if explicit:
                raise ValueError(
                    "Explicit review inputs exceed the snapshot payload limit; select a smaller scope"
                )
            omitted.append(
                {
                    "path": str(path),
                    "reason": "snapshot payload size limit",
                    "size": len(content),
                    "limit_bytes": payload_limit,
                }
            )
            return
        total += len(content)
        if category == "source":
            relative = path.relative_to(repo)
        else:
            relative = Path(digest(str(path).encode())[:12]) / path.name
        # Instructions/configurations are data, never discovered configuration.
        if relative.name in SPECIAL or any(p.startswith(".") for p in relative.parts):
            relative = Path("configuration-data") / (
                digest(str(path).encode())[:12] + ".txt"
            )
        target = Path(category) / relative
        output = destination / target
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(content)
        output.chmod(0o444)
        try:
            content.decode("utf-8")
            textual = True
        except UnicodeError:
            # Captured binaries stay readable for image/PDF-capable reviewers, who judge coverage.
            textual = False
        entries.append(
            {
                "original": str(path),
                "path": target.as_posix(),
                "sha256": digest(content),
                "size": len(content),
                "text": textual,
                "mode": stat.S_IMODE(path.stat().st_mode),
            }
        )

    # Required brief and explicit evidence cannot be crowded out by large repositories.
    add(brief_file(brief, repo, run), "brief", True)
    for name in sorted(set(includes)):
        add(Path(name) if Path(name).is_absolute() else repo / name, "artifacts", True)
    for name in sorted(names - {""}, key=lambda name: (name not in changed, name)):
        if any(fnmatch.fnmatchcase(name, pattern) for pattern in excludes):
            exclude(name, "explicit scope exclusion")
            continue
        add(repo / name, "source")
    # Generate a patch only for selected, non-private source paths.
    selected = [
        str(Path(e["original"]).relative_to(repo))
        for e in entries
        if Path(e["original"]).is_relative_to(repo)
        and not private(Path(e["original"]).relative_to(repo))
    ]
    destination.mkdir(parents=True, exist_ok=True)
    if base is not None and (head != git(repo, "rev-parse", "HEAD") or status != git(
        repo, "status", "--porcelain=v1", "-z", "--untracked-files=no", binary=True
    )):
        raise ValueError("Repository changed during snapshot capture")
    result = {
        "version": 1,
        "repo": str(repo),
        "base": base,
        "head": head,
        "status": text(status) if status is not None else None,
        "index_sha256": index_hash,
        "worker_start": baseline,
        "files": entries,
        "omitted": omitted,
        "excluded": excluded,
        "limits": {
            "file_bytes": MAX_FILE,
            "total_bytes": MAX_TOTAL,
            "payload_bytes": payload_limit,
            "files": MAX_FILES,
        },
        "patch_sha256": "0" * 64,
    }
    if unlisted:
        result["excluded_unlisted"] = unlisted
    # Account for metadata before allocating the remaining patch budget. The
    # small reserve also covers the target ID and a possible patch omission.
    metadata_bytes = (
        len(json.dumps(result, ensure_ascii=False, indent=2).encode()) + 512
    )
    patch_limit = min(MAX_FILE, MAX_TOTAL - total - metadata_bytes)
    if patch_limit < 0:
        raise ValueError(
            "Review metadata and explicit context exceed the total input limit; exclude irrelevant paths"
        )
    patch = bounded_patch(
        repo, [base, "--", *selected] if selected else [], patch_limit
    ) if base is not None else b""
    if patch is None:
        patch = b""
        omitted.append(
            {
                "path": "diff.patch",
                "reason": "patch size limit; review captured source and provide a smaller explicit patch",
                "limit_bytes": patch_limit,
            }
        )
    (destination / "diff.patch").write_bytes(patch)
    result["patch_sha256"] = digest(patch)
    result["target_id"] = digest(canonical(result))
    atomic_json(destination / "manifest.json", result)
    if not current(result, roots):
        raise ValueError("Files changed during snapshot capture")
    return result


def file_digest(path, roots=None, cache=None):
    """sha256 of a file (read through read_file when roots are given).

    With a cache (a dict shared by later calls), a file whose size, times, inode and device are
    unchanged since it was last hashed is not read again. The change time cannot be set back
    without changing the clock, and a file changed in the same clock tick as its last hash is
    never cached (as Git handles "racy" index entries). The tick is that of the file system, whose
    clock may differ from ours (a network file system), so a file whose times are whole seconds
    (a file system with coarse timestamps, where a same-size rewrite can keep every time) is
    never cached either: its hash is always read again.
    """
    path = Path(path)
    if roots is not None:
        safe_file(path, roots)
    before = os.lstat(path)
    signature = (before.st_size, before.st_mtime_ns, before.st_ctime_ns, before.st_ino, before.st_dev,
                 before.st_mode)
    key = str(path)
    if cache is not None:
        hit = cache.get(key)
        if hit is not None and hit[0] == signature:
            return hit[1]
    value = digest(read_file(path, roots) if roots is not None else path.read_bytes())
    if (cache is not None and time.time_ns() - before.st_ctime_ns > 2_000_000_000
            and before.st_ctime_ns % 1_000_000_000 and before.st_mtime_ns % 1_000_000_000):
        after = os.lstat(path)
        if signature == (after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_ino, after.st_dev,
                         after.st_mode):
            cache[key] = (signature, value)
    return value


def current(manifest, roots, cache=None):
    if manifest.get("repo") and manifest.get("head") is not None:
        try:
            if (
                git(manifest["repo"], "rev-parse", "HEAD") != manifest["head"]
                or text(git(
                    manifest["repo"],
                    "status",
                    "--porcelain=v1",
                    "-z",
                    "--untracked-files=no",
                    binary=True,
                ))
                != manifest["status"]
            ):
                return False
            if (
                digest(git(manifest["repo"], "ls-files", "--stage", "-z", binary=True))
                != manifest["index_sha256"]
            ):
                return False
        except (OSError, subprocess.SubprocessError):
            return False
    for entry in manifest["files"]:
        path = Path(entry["original"])
        try:
            if entry.get("deleted"):
                if path.exists() or path.is_symlink():
                    return False
            elif (
                file_digest(path, roots, cache) != entry["sha256"]
                or "mode" in entry
                and stat.S_IMODE(path.stat().st_mode) != entry["mode"]
            ):
                return False
        except (OSError, ValueError):
            return False
    return True


def plan_supplement(paths, repo, run, destination):
    """Read the files a reply includes and check them, writing nothing: [(entry, content)].

    A rejected reply must leave no copies behind, so the caller writes them (write_supplement)
    only after every other check has passed.
    """
    planned = []
    roots = (repo, run / "artifacts", run / "reviews")
    for name in paths:
        path = Path(name) if Path(name).is_absolute() else repo / name
        if path.is_dir():
            raise ValueError(f"include takes files, not folders: {name}; name the files inside it")
        content = read_file(path, roots)
        if sum(e["size"] for e, _ in planned) + len(content) > MAX_TOTAL:
            raise ValueError("Additional evidence exceeds size limit")
        target = "supplements/" + digest(str(path).encode())[:12] + "-" + path.name
        output = destination / target
        if output.exists() and digest(output.read_bytes()) != digest(content):
            raise ValueError("Additional evidence changed; start another round")
        planned.append(({"original": str(path), "path": target, "size": len(content),
                         "sha256": digest(content)}, content))
    return planned


def write_supplement(planned, destination):
    """Write planned copies read-only; a copy already there with the same bytes is kept."""
    for entry, content in planned:
        output = destination / entry["path"]
        if output.exists() and digest(output.read_bytes()) == entry["sha256"]:
            continue
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(content)
        output.chmod(0o444)
    return [entry for entry, _ in planned]


def supplement(paths, repo, run, destination):
    return write_supplement(plan_supplement(paths, repo, run, destination), destination)


class DiffUnavailable(Exception):
    """The line diff of one file could not be made; the reason goes to diff_omitted."""


def line_diff(old, new, name, deadline, cancelled=None, limit=None):
    """Unified diff of two captured copies (None for a side that does not exist), as bytes.

    Git's Myers diff runs in its own process group, so a slow file is stopped at the deadline or
    on cancel instead of holding the review (difflib can take minutes on many repeated lines).
    Raises InterruptedError on cancel and DiffUnavailable for a time, size or tool failure.
    """
    command = ["git", "diff", "--no-index", "--no-color", "--no-ext-diff", "--no-textconv", "--text",
               "--diff-algorithm=myers", "--unified=3", "--",
               str(old) if old is not None else os.devnull, str(new) if new is not None else os.devnull]
    # Settings of the user or the system must not change the patch (prefixes, colour, tools).
    environment = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_CEILING_DIRECTORIES=os.path.dirname(str(new if new is not None else old)))
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=errors,
                                       cwd=os.path.dirname(str(new if new is not None else old)),
                                       env=environment, start_new_session=True)
        except OSError as error:
            raise DiffUnavailable(f"line diff tool unavailable ({error.strerror or error}); "
                                  "read after_path in full") from error
        try:
            while True:
                if cancelled is not None and cancelled.is_set():
                    raise InterruptedError("Review cancelled while comparing snapshots")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise DiffUnavailable("time limit for the line diff of this recheck; read after_path in full")
                if limit is not None and os.fstat(output.fileno()).st_size > limit:
                    raise DiffUnavailable("line diff size limit; read after_path in full")
                try:
                    process.wait(timeout=min(0.05, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
            if process.returncode not in (0, 1):
                errors.seek(0)
                raise DiffUnavailable("line diff failed: "
                                      + errors.read(2048).decode("utf-8", "replace").strip()[:500])
            if limit is not None and os.fstat(output.fileno()).st_size > limit:
                raise DiffUnavailable("line diff size limit; read after_path in full")
            output.seek(0)
            patch = output.read()
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            process.wait()
    # Git names the captured copies; name the original instead, as before/<name> and after/<name>.
    hunk = patch.find(b"\n@@")
    if not patch.startswith(b"@@"):
        if hunk < 0:
            return b""
        patch = patch[hunk + 1:]
    return ("--- before/" + name + "\n+++ after/" + name + "\n").encode("utf-8", "backslashreplace") + patch


def compare_snapshots(previous, current_manifest, old_input, new_input, cancelled=None,
                      seconds=DIFF_SECONDS):
    """Compare captured bytes, never mutable original files, for a recheck.

    Line diffs are bounded: a file over DIFF_FILE_BYTES or DIFF_LINES, a diff that would not fit
    the input limit, a diff still running when the time is up and files left after it are listed
    with diff_omitted instead. A cancel stops the diff that is running.
    """
    deadline = time.monotonic() + seconds
    budget = MAX_TOTAL - sum(e.get("size", 0) for e in current_manifest["files"])
    before = {e["original"]: e for e in previous["files"]}
    after = {e["original"]: e for e in current_manifest["files"]}
    changes, patches, size = [], [], 0

    def copy(directory, entry):
        """The captured copy to diff, or None for a side without one; checks the diff limits."""
        if not entry.get("path"):
            return None
        path = directory / entry["path"]
        content = path.read_bytes()
        if len(content) > DIFF_FILE_BYTES:
            raise InputTooLarge(path, len(content))
        if len(content.decode("utf-8").splitlines()) > DIFF_LINES:
            raise InputTooLarge(path, len(content))
        return path

    for name in sorted(before.keys() | after.keys()):
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError("Review cancelled while comparing snapshots")
        old, new = before.get(name, {}), after.get(name, {})
        if old.get("sha256") == new.get("sha256"):
            continue
        change = {
            "original": name,
            "before_sha256": old.get("sha256"),
            "after_sha256": new.get("sha256"),
            "before_path": old.get("path"),
            "after_path": new.get("path"),
        }
        changes.append(change)
        if not all(not e.get("path") or e.get("text") for e in (old, new)):
            continue
        if time.monotonic() >= deadline:
            change["diff_omitted"] = "time limit for the line diff of this recheck; read after_path in full"
            continue
        try:
            a, b = copy(old_input, old), copy(new_input, new)
        except InputTooLarge:
            change["diff_omitted"] = (f"file over the line diff limit ({DIFF_FILE_BYTES // 1024 // 1024} MiB "
                                      f"or {DIFF_LINES} lines); read after_path in full")
            continue
        except (OSError, UnicodeError):
            change["diff_omitted"] = "captured copy unavailable"
            continue
        if a is None and b is None:
            continue
        try:
            diff = line_diff(a, b, name, deadline, cancelled, budget - size)
        except DiffUnavailable as error:
            change["diff_omitted"] = str(error)
            continue
        if size + len(diff) > budget:
            change["diff_omitted"] = "line diff size limit; read after_path in full"
            continue
        patches.append(diff)
        size += len(diff)
    patch = b"".join(patches)
    if len(patch) > budget:
        raise ValueError("Recheck input and prior diff exceed size limit")
    atomic_json(new_input / "prior/changes.json", changes)
    (new_input / "prior/changes.patch").write_bytes(patch)
