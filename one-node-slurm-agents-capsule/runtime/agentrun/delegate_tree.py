"""Git and file helpers for delegations: snapshot, private work copy, diff, apply and collect.

Nothing here writes to the parent repository's `.git` (no objects, no index, no refs): a snapshot
stores its objects in a separate object directory that borrows the parent's objects through
GIT_ALTERNATE_OBJECT_DIRECTORIES, and every index is a temporary file. A snapshot without a parent
commit (HEAD tracks a private path, or HEAD is unborn) copies every object it needs into that
directory, and its work copy does not borrow the parent's objects at all (see snapshot()).

Patches carry raw bytes. snapshot() and diff() hash file contents with `--no-filters`; the work
copy and the temporary Git directory apply() runs `git apply` with both have an info/attributes
that turns off every filter, end-of-line and encoding conversion. So snapshot, checkout, diff and
apply never run a clean or smudge filter configured by the repository, and files hold exactly the
snapshot's bytes. (fingerprint() runs `git status` in the parent, which may run the parent's own
clean filter on files whose stat data changed, as any `git status` there does.)

Paths that cross-review's snapshot never copies (credentials, agent state, caches:
review_snapshot.private) never enter the work copy, never enter a patch, and are refused by apply().
"""

import errno
import fnmatch
import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path, PurePosixPath

import review_snapshot

# Never copied into the work copy, never part of a patch (agentrun's own files in the workspace).
EXCLUDED = (".agentrun.lock", ".agent-runs")

KINDS = ("not_git", "snapshot_failed", "diff_failed", "unsafe_patch", "conflict", "apply_failed")

# Git without the repository's fsmonitor and hooks: no repository code runs here.
GIT = ("git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null")

IDENTITY = {
    "GIT_AUTHOR_NAME": "agentrun-delegate",
    "GIT_AUTHOR_EMAIL": "agentrun-delegate@invalid",
    "GIT_COMMITTER_NAME": "agentrun-delegate",
    "GIT_COMMITTER_EMAIL": "agentrun-delegate@invalid",
}

# Variables that point Git at another repository, index or object store (`git rev-parse
# --local-env-vars`); inherited values must not redirect these commands.
LOCAL_GIT_ENV = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
    "GIT_OBJECT_DIRECTORY", "GIT_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE", "GIT_GRAFT_FILE",
    "GIT_INDEX_FILE", "GIT_NO_REPLACE_OBJECTS", "GIT_REPLACE_REF_BASE", "GIT_PREFIX",
    "GIT_SHALLOW_FILE", "GIT_COMMON_DIR", "GIT_NAMESPACE",
)

# Attributes written to the work copy's $GIT_DIR/info/attributes (which overrides .gitattributes):
# no filter, end-of-line or encoding conversion, so checked-out files equal the snapshot blobs.
NEUTRAL_ATTRIBUTES = "* -text -filter -ident -working-tree-encoding\n"

# Read size for streamed copies and hashes (collect(), diff(patch_file=...)).
COPY_CHUNK = 1024 * 1024

MODE_SYMLINK = "120000"
MODE_GITLINK = "160000"

STATUS = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed", "T": "type_changed"}

# Extended header lines of a Git patch that carry a file mode. Hunk lines start with ' ', '+', '-'
# or '\\' and binary data lines contain no space, so these can only be headers (or preamble text,
# which is refused conservatively).
MODE_HEADER = re.compile(
    rb"^(?:old mode|new mode|deleted file mode|new file mode) ([0-7]+)$"
    rb"|^index [0-9a-f]+\.\.[0-9a-f]+ ([0-7]+)$"
)
SOURCE_HEADER = re.compile(rb"^(?:rename|copy) (?:from|to) (.+)$")
SUBPROJECT_LINE = re.compile(rb"^[ +-]Subproject commit ")


class TreeError(ValueError):
    """A delegation tree operation failed; `kind` is one of KINDS."""

    def __init__(self, kind, message):
        if kind not in KINDS:
            raise ValueError("Unknown TreeError kind: " + repr(kind))
        super().__init__(message)
        self.kind = kind


def _environment(**extra):
    env = {key: value for key, value in os.environ.items()
           if key not in LOCAL_GIT_ENV and not key.startswith("GIT_CONFIG_KEY_")
           and not key.startswith("GIT_CONFIG_VALUE_")}
    env.update(IDENTITY)
    # Replace refs could make HEAD name another commit; optional locks would let `git status`
    # rewrite the parent's index.
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0",
               LC_ALL="C")
    env.update(extra)
    return env


def _text(value):
    return value.decode("utf-8", "backslashreplace")


def _command_name(args):
    """The Git subcommand in args, skipping `-c name=value` options."""
    index = 0
    while index < len(args) and args[index] == "-c":
        index += 2
    return args[index] if index < len(args) else "git"


def _commit_id(value, kind):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
        raise TreeError(kind, f"Not a full commit id: {value!r}")
    return value


def _git(cwd, args, kind, env=None, input=None, check=True, stdout=subprocess.PIPE):
    """Run git in cwd; `stdout` may be an open file, so large output is never held in memory."""
    result = subprocess.run(
        [*GIT, "-C", str(cwd), *args],
        input=input if input is not None else b"",
        stdout=stdout,
        stderr=subprocess.PIPE,
        env=env if env is not None else _environment(),
        check=False,
    )
    if check and result.returncode:
        name = _command_name(args)
        raise TreeError(kind, "git {} failed in {}: {}".format(
            name, cwd, _text(result.stderr).strip() or f"exit code {result.returncode}"))
    return result


def _toplevel(repo):
    """The repository's top-level folder (resolved); `repo` must be that folder itself."""
    repo = Path(repo)
    if not repo.is_dir():
        raise TreeError("not_git", f"Not a directory: {repo}")
    result = _git(repo, ["rev-parse", "--show-toplevel"], "not_git", check=False)
    if result.returncode:
        raise TreeError("not_git", f"Not a Git working tree: {repo}: {_text(result.stderr).strip()}")
    top = Path(os.fsdecode(result.stdout.rstrip(b"\n")))
    if top.resolve() != repo.resolve():
        raise TreeError("not_git", f"{repo} is inside the Git working tree {top}, not its top")
    return repo.resolve()


def _object_directory(repo):
    result = _git(repo, ["rev-parse", "--path-format=absolute", "--git-path", "objects"], "not_git")
    path = Path(os.fsdecode(result.stdout.rstrip(b"\n")))
    if not path.is_dir():
        raise TreeError("not_git", f"Git object directory not found: {path}")
    return path


def _git_directory(repo):
    result = _git(repo, ["rev-parse", "--path-format=absolute", "--git-common-dir"], "not_git")
    return Path(os.fsdecode(result.stdout.rstrip(b"\n"))).resolve()


def _head(repo, kind):
    """HEAD's commit, or None for an unborn branch. Any other unresolvable HEAD is an error."""
    result = _git(repo, ["rev-parse", "--verify", "-q", "HEAD^{commit}"], kind, check=False)
    if not result.returncode:
        return result.stdout.decode().strip()
    branch = _git(repo, ["symbolic-ref", "-q", "HEAD"], kind, check=False)
    if branch.returncode:
        raise TreeError(kind, f"HEAD of {repo} is detached but does not name a commit")
    ref = branch.stdout.decode().strip()
    if not _git(repo, ["show-ref", "--verify", "-q", ref], kind, check=False).returncode:
        raise TreeError(kind, f"{ref} in {repo} does not name a commit")
    return None


def _unescape_mountinfo(field):
    return re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m.group(1), 8)]), field)


def mount_points(repo, mountinfo=None):
    """Relative paths of the mount points strictly inside `repo`, from /proc/self/mountinfo
    (or the given text, for tests)."""
    if mountinfo is None:
        with open("/proc/self/mountinfo", "rb") as stream:
            mountinfo = stream.read()
    elif isinstance(mountinfo, str):
        mountinfo = os.fsencode(mountinfo)
    root = os.fsencode(os.path.realpath(repo)).rstrip(b"/") + b"/"
    found = set()
    for number, line in enumerate(mountinfo.splitlines(), 1):
        if not line.strip():
            continue
        fields = line.split(b" ")
        # mount ID, parent ID, major:minor, root, mount point, options, ... - fstype source options
        if len(fields) < 10 or b"-" not in fields[6:]:
            raise TreeError("snapshot_failed", f"Unexpected line {number} in mountinfo: {_text(line)}")
        point = os.path.normpath(_unescape_mountinfo(fields[4]))
        if (point + b"/").startswith(root) and point + b"/" != root:
            found.add(os.fsdecode(point[len(root):]))
    return sorted(found)


def _excluded_prefixes(extra=()):
    return [os.fsencode(p) for p in (*EXCLUDED, *extra)]


def _is_excluded(path, prefixes):
    return any(path == p or path.startswith(p + b"/") for p in prefixes)


def _private(path):
    """The leading part of `path` (bytes) that cross-review's snapshot never copies because it
    names credentials, agent state or a cache (review_snapshot.private), or None. The work copy is
    another provider's working directory, so the same paths are never copied into it."""
    parts = os.fsdecode(path).split("/")
    for index, part in enumerate(parts):
        if review_snapshot.private(part):
            return "/".join(parts[:index + 1])
    return None


def _pathspec(prefixes):
    return ["--", *[b":(exclude,literal)" + p for p in prefixes]]


def _cquote(path):
    """C-style quoting understood by `git hash-object --stdin-paths`."""
    out = bytearray(b'"')
    for byte in path:
        if byte in (0x22, 0x5C):
            out += b"\\" + bytes([byte])
        elif byte < 0x20 or byte == 0x7F:
            out += b"\\%03o" % byte
        else:
            out.append(byte)
    out += b'"'
    return bytes(out)


def _cunquote(value):
    """Undo Git's C-style quoting of a path in a patch header (unquoted paths pass through)."""
    if not value.startswith(b'"'):
        return value
    if len(value) < 2 or not value.endswith(b'"'):
        raise TreeError("unsafe_patch", f"Badly quoted path in patch: {_text(value)}")
    simple = {b"a": 7, b"b": 8, b"f": 12, b"n": 10, b"r": 13, b"t": 9, b"v": 11, b'"': 34, b"\\": 92}
    body, out, index = value[1:-1], bytearray(), 0
    while index < len(body):
        char = body[index:index + 1]
        if char != b"\\":
            out += char
            index += 1
            continue
        code = body[index + 1:index + 2]
        if code in simple:
            out.append(simple[code])
            index += 2
        elif re.fullmatch(rb"[0-3][0-7]{2}", body[index + 1:index + 4]):
            out.append(int(body[index + 1:index + 4], 8))
            index += 4
        else:
            raise TreeError("unsafe_patch", f"Badly quoted path in patch: {_text(value)}")
    return bytes(out)


def _stage(top, env, prefixes, kind):
    """Make the temporary index (GIT_INDEX_FILE in env, already holding the base tree) match the
    working tree: tracked and untracked non-ignored files, minus the excluded prefixes and the
    private paths (_private). Writes the blobs to the object directory in env. Submodules keep
    their recorded commit. Returns (private, tracked): the private paths left out, and those of
    them that the base tree (the index's starting content) holds, each as its leading private part
    (_private), so a whole folder is listed once."""
    cached = {}
    listing = _git(top, ["ls-files", "--stage", "-z"], kind, env=env).stdout
    for record in filter(None, listing.split(b"\0")):
        info, path = record.split(b"\t", 1)
        cached[path] = info.split(b" ")[0].decode()
    untracked = _git(top, ["ls-files", "--others", "--exclude-standard", "-z", *_pathspec(prefixes)],
                     kind, env=env).stdout
    paths = set(cached)
    # A trailing slash marks a nested repository, which is not part of the snapshot.
    paths.update(p for p in untracked.split(b"\0") if p and not p.endswith(b"/"))

    removed, regular, links, private, tracked = [], [], [], set(), set()
    for path in sorted(paths):
        hidden = _private(path)
        if hidden is not None:
            private.add(hidden)
            if path in cached:
                tracked.add(hidden)
        if hidden is not None or _is_excluded(path, prefixes):
            if path in cached:
                removed.append(path)
            continue
        try:
            info = os.lstat(os.path.join(os.fsencode(top), path))
        except (FileNotFoundError, NotADirectoryError):
            if path in cached:
                removed.append(path)
            continue
        if stat.S_ISREG(info.st_mode):
            regular.append((path, "100755" if info.st_mode & 0o100 else "100644"))
        elif stat.S_ISLNK(info.st_mode):
            links.append(path)
        elif stat.S_ISDIR(info.st_mode) and cached.get(path) == MODE_GITLINK:
            continue
        elif path in cached:
            # A tracked file replaced by a directory or a special file.
            removed.append(path)

    if removed:
        _git(top, ["update-index", "-z", "--force-remove", "--stdin"], kind, env=env,
             input=b"".join(path + b"\0" for path in removed))
    entries = []
    if regular:
        result = _git(top, ["hash-object", "-w", "--no-filters", "--stdin-paths"], kind, env=env,
                      input=b"".join(_cquote(p) + b"\n" for p, _ in regular))
        hashes = result.stdout.split()
        if len(hashes) != len(regular):
            raise TreeError(kind, f"git hash-object returned {len(hashes)} hashes for {len(regular)} files")
        entries += [mode.encode() + b" " + sha + b"\t" + path
                    for (path, mode), sha in zip(regular, hashes)]
    for path in links:
        target = os.readlink(os.path.join(os.fsencode(top), path))
        sha = _git(top, ["hash-object", "-w", "--stdin"], kind, env=env, input=target).stdout.strip()
        entries.append(MODE_SYMLINK.encode() + b" " + sha + b"\t" + path)
    if entries:
        _git(top, ["update-index", "-z", "--replace", "--index-info"], kind, env=env,
             input=b"".join(e + b"\0" for e in entries))
    return sorted(private), sorted(tracked)


def snapshot(repo, objects, excluded=None):
    """Commit (sha) of HEAD's tree plus the current working tree, including untracked files that
    are not ignored, minus EXCLUDED, private paths (credentials, agent state and caches, as in
    cross-review's snapshot; tracked ones too) and every mount point inside `repo`. Objects are
    written to `objects` only; the parent's objects are read as alternates. Works with an unborn HEAD.

    The commit's parent is HEAD, so the delegate sees the history, unless HEAD's tree holds a
    private path or HEAD is unborn. Then the commit has no parent, and every object reachable from
    it is copied into `objects` (one pack) so that checkout() does not borrow the parent's object
    store: the work copy holds no other object of the parent, so neither an older commit (`git
    show <sha>`, `git diff <sha>`) nor a dump of every object (`git fsck --unreachable`, `git
    cat-file --batch-all-objects`) reaches the private files. When HEAD holds no private path (the
    fast path) the work copy borrows the parent's whole store, so the repository's full history is
    visible to the delegate, including a private file committed once and deleted since, as it is to
    anyone with the repository.

    With `excluded` (a list), the leading private paths (_private) of the files in HEAD's tree that
    the snapshot left out are appended to it, sorted and once each."""
    if excluded is not None and not isinstance(excluded, list):
        raise TypeError("excluded must be a list or None")
    repo = _toplevel(repo)
    parent_objects = _object_directory(repo)
    git_dir = _git_directory(repo)
    objects = Path(os.path.abspath(objects))
    if objects.resolve().is_relative_to(git_dir) or objects.resolve().is_relative_to(repo):
        raise TreeError("snapshot_failed",
                        f"The snapshot object directory must be outside the repository: {objects}")
    objects.mkdir(parents=True, exist_ok=True)
    head = _head(repo, "snapshot_failed")
    prefixes = _excluded_prefixes(mount_points(repo))
    with tempfile.TemporaryDirectory(prefix=".snapshot-index-", dir=objects.parent) as temporary:
        env = _environment(
            GIT_INDEX_FILE=str(Path(temporary) / "index"),
            GIT_OBJECT_DIRECTORY=str(objects),
            # The variable is colon-separated; a quoted entry may contain any character.
            GIT_ALTERNATE_OBJECT_DIRECTORIES=os.fsdecode(_cquote(os.fsencode(parent_objects))),
        )
        _git(repo, ["read-tree", head] if head else ["read-tree", "--empty"], "snapshot_failed", env=env)
        _, tracked = _stage(repo, env, prefixes, "snapshot_failed")
        tree = _git(repo, ["write-tree"], "snapshot_failed", env=env).stdout.decode().strip()
        parents = ["-p", head] if head and not tracked else []
        commit = _git(repo, ["commit-tree", "--no-gpg-sign", *parents,
                             "-m", "agentrun delegation snapshot", tree],
                      "snapshot_failed", env=env).stdout.decode().strip()
        if not parents:
            _self_contained(repo, env, objects, commit)
    if excluded is not None:
        excluded.extend(tracked)
    return commit


def _self_contained(repo, env, objects, commit):
    """Copy every object reachable from `commit` (read through env's object directory and the
    parent's store, its alternate) into one pack in `objects`, so that a work copy of the snapshot
    needs no other object store. Only these objects are packed, never the rest of the parent's."""
    pack = objects / "pack"
    pack.mkdir(exist_ok=True)
    _git(repo, ["pack-objects", "--revs", "-q", str(pack / "pack")], "snapshot_failed", env=env,
         input=commit.encode() + b"\n")


def _has_parent(work, commit, env):
    """Whether `commit`'s header names a parent commit."""
    raw = _git(work, ["cat-file", "commit", commit], "snapshot_failed", env=env).stdout
    header = raw.split(b"\n\n", 1)[0]
    return any(line.startswith(b"parent ") for line in header.split(b"\n"))


def _write_alternates(work_git, directories):
    (work_git / "objects/info/alternates").write_bytes(
        b"".join(_cquote(os.fsencode(p)) + b"\n" for p in directories))


def _neutral_repository(path, object_format, kind):
    """`git init` a repository at `path` (no hook templates) whose $GIT_DIR/info/attributes turns
    off every filter, end-of-line and encoding conversion; returns its Git directory."""
    result = subprocess.run(
        [*GIT, "init", "-q", "--template=", "--object-format=" + object_format, str(path)],
        capture_output=True, env=_environment(), input=b"", check=False,
    )
    if result.returncode:
        raise TreeError(kind, "git init failed: " + _text(result.stderr).strip())
    git_dir = Path(path) / ".git"
    (git_dir / "info").mkdir(exist_ok=True)
    (git_dir / "info/attributes").write_text(NEUTRAL_ATTRIBUTES)
    return git_dir


def checkout(repo, objects, base, work):
    """Create `work` (which must not exist) as its own Git repository that reads objects from
    `objects`, with a detached HEAD at `base` and its files checked out. When `base` has a parent
    (the fast path of snapshot()), the parent's object directory is read too, for the history; a
    parentless `base` is read from `objects` alone, which holds all of it. Submodules are not
    populated."""
    repo = _toplevel(repo)
    base = _commit_id(base, "snapshot_failed")
    work = Path(os.path.abspath(work))
    objects = Path(os.path.abspath(objects))
    if os.path.lexists(work):
        raise TreeError("snapshot_failed", f"The work copy already exists: {work}")
    if not objects.is_dir():
        raise TreeError("snapshot_failed", f"Snapshot object directory not found: {objects}")
    parent_objects = _object_directory(repo)
    git_dir = _git_directory(repo)
    object_format = _git(repo, ["rev-parse", "--show-object-format"], "snapshot_failed").stdout.decode().strip()
    work.parent.mkdir(parents=True, exist_ok=True)
    work_git = _neutral_repository(work, object_format, "snapshot_failed")
    (work_git / "objects/info").mkdir(parents=True, exist_ok=True)
    _write_alternates(work_git, [objects])
    exclude = git_dir / "info/exclude"
    if exclude.is_file() and not exclude.is_symlink():
        # Files ignored only by the parent's info/exclude stay ignored in the work copy.
        shutil.copyfile(exclude, work_git / "info/exclude")
    env = _environment(GIT_LFS_SKIP_SMUDGE="1")
    if _git(work, ["rev-parse", "--verify", "-q", base + "^{commit}"], "snapshot_failed", env=env,
            check=False).returncode:
        raise TreeError("snapshot_failed", f"The snapshot commit {base} is not in {objects}")
    if _has_parent(work, base, env):
        _write_alternates(work_git, [objects, parent_objects])
    _git(work, ["-c", "advice.detachedHead=false", "-c", "submodule.recurse=false",
                "checkout", "-q", "--detach", base], "snapshot_failed", env=env)


def diff(work, base, patch_file=None):
    """Changes in `work` relative to `base`: untracked non-ignored files included, EXCLUDED
    excluded. Private paths the delegate created are left out of the patch and listed under
    "excluded" (apply() refuses them; the base never holds one). Uses a temporary index; work's
    own index is not touched.

    The patch holds every new binary file base85-encoded, so Git writes it to a file, never to a
    pipe read into memory. With `patch_file`, the patch is written there (through a ".tmp" file
    beside it, then renamed) and the result has "patch_file", "patch_sha256" and "patch_size"
    instead of "patch", so the caller never holds it in memory; without it, the file is read back
    once and returned as "patch" (bytes)."""
    work = _toplevel(work)
    base = _commit_id(base, "diff_failed")
    base = _git(work, ["rev-parse", "--verify", base + "^{commit}"], "diff_failed").stdout.decode().strip()
    git_dir = _git_directory(work)
    common = ["diff-tree", "-r", "-M", "--no-ext-diff", "--no-textconv", "--no-color"]
    with tempfile.TemporaryDirectory(prefix="agentrun-diff-", dir=git_dir) as temporary:
        env = _environment(GIT_INDEX_FILE=str(Path(temporary) / "index"))
        _git(work, ["read-tree", base], "diff_failed", env=env)
        excluded, _ = _stage(work, env, _excluded_prefixes(), "diff_failed")
        tree = _git(work, ["write-tree"], "diff_failed", env=env).stdout.decode().strip()
        patch_args = [*common, "-p", "--binary", "--full-index", "--src-prefix=a/", "--dst-prefix=b/",
                      base, tree]
        if patch_file is None:
            output = Path(temporary) / "patch"
            with open(output, "wb") as stream:
                _git(work, patch_args, "diff_failed", stdout=stream)
            patch = {"patch": output.read_bytes()}
        else:
            patch = _write_patch(work, patch_args, Path(patch_file))
    raw = _git(work, [*common, "-z", "--raw", base, tree], "diff_failed").stdout
    numstat = _git(work, [*common, "-z", "--numstat", base, tree], "diff_failed").stdout
    return {**patch, "files": _changed_files(raw, numstat), "tree": tree, "excluded": excluded}


def _write_patch(work, args, target):
    """Write the output of `git diff-tree` args to target (through target.tmp); its sha256 and size."""
    temporary = target.with_name(target.name + ".tmp")
    try:
        with open(temporary, "wb") as stream:
            _git(work, args, "diff_failed", stdout=stream)
        digest, size = hashlib.sha256(), 0
        with open(temporary, "rb") as stream:
            for chunk in iter(lambda: stream.read(COPY_CHUNK), b""):
                digest.update(chunk)
                size += len(chunk)
        temporary.replace(target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return {"patch_file": str(target), "patch_sha256": digest.hexdigest(), "patch_size": size}


def _changed_files(raw, numstat):
    binary = set()
    fields = numstat.split(b"\0")
    index = 0
    while index < len(fields) and fields[index]:
        added, deleted, path = fields[index].split(b"\t", 2)
        if not path:  # a rename: the old and the new path follow
            path = fields[index + 2]
            index += 3
        else:
            index += 1
        if added == b"-" and deleted == b"-":
            binary.add(path)
    files = []
    fields = raw.split(b"\0")
    index = 0
    while index < len(fields) and fields[index]:
        old_mode, new_mode, _, _, code = fields[index].lstrip(b":").split(b" ")
        letter = code[:1].decode()
        if letter not in STATUS:
            raise TreeError("diff_failed", "Unexpected diff status: " + _text(code))
        if letter == "R":
            old_path, path = fields[index + 1], fields[index + 2]
            index += 3
        else:
            old_path, path = None, fields[index + 1]
            index += 2
        files.append({
            "path": _text(path),
            "status": STATUS[letter],
            "old_path": _text(old_path) if old_path is not None else None,
            "binary": path in binary,
            "symlink": MODE_SYMLINK.encode() in (old_mode, new_mode),
        })
    return files


def fingerprint(repo):
    """sha256 over HEAD, `git status` (untracked and ignored files listed one by one) and the size
    and mtime of every listed path; .git, EXCLUDED and mount points are left out. Does not write
    the index. Takes about 1 s with 200,000 ignored files and a warm cache (git status lists them,
    then each is lstat'ed).

    Not noticed: a rewrite that keeps a file's size and mtime (mtime can be set back), a change of
    mode alone outside tracked files, empty folders (Git lists no folders), anything inside .git,
    EXCLUDED or a mount point, and anything inside a nested repository other than its folder's own
    size and mtime (Git lists the nested repository as one folder)."""
    repo = _toplevel(repo)
    head = _git(repo, ["rev-parse", "--verify", "-q", "HEAD"], "not_git", check=False)
    prefixes = _excluded_prefixes(mount_points(repo))
    # --ignored=traditional with --untracked-files=all lists every ignored file, also inside an
    # ignored folder, so a script that writes ignored outputs or data changes the fingerprint.
    status = _git(repo, ["status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=traditional",
                         "--no-renames", *_pathspec(prefixes)], "not_git").stdout
    digest = hashlib.sha256()
    digest.update((head.stdout.strip() if not head.returncode else b"unborn") + b"\0")
    # The pathspec does not drop a nested repository's folder (`?? sub/` or `!! sub/`), so a mount
    # point holding a repository is left out here.
    records = [r for r in status.split(b"\0") if r and not _is_excluded(r[3:].rstrip(b"/"), prefixes)]
    for record in records:
        try:
            info = os.lstat(os.path.join(os.fsencode(repo), record[3:]))
            state = f"{info.st_size}:{info.st_mtime_ns}".encode()
        except (FileNotFoundError, NotADirectoryError):
            state = b"missing"
        digest.update(record + b"\0" + state + b"\0")
    return digest.hexdigest()


def _unsafe_path(path, points):
    """Why `path` (bytes, as Git will write it) must not be applied, or None."""
    if not path:
        return "empty path"
    if path.startswith(b"/"):
        return "absolute path"
    parts = path.split(b"/")
    if b".." in parts:
        return "'..' in path"
    if any(part.lower() == b".git" for part in parts):
        return "path inside .git"
    if _is_excluded(path, _excluded_prefixes()):
        return "agentrun's own files"
    if _private(path) is not None:
        return "a private path (credentials, agent state or a cache; never copied to a delegate)"
    if _is_excluded(path, points):
        return "path under a mount point"
    return None


def _patch_paths(repo, patch):
    result = _git(repo, ["apply", "--numstat", "-z", "-"], "apply_failed", input=patch, check=False)
    if result.returncode:
        raise TreeError("apply_failed", "The patch cannot be parsed: " + _text(result.stderr).strip())
    paths = []
    fields = result.stdout.split(b"\0")
    for field in fields:
        if not field:
            continue
        parts = field.split(b"\t", 2)
        if len(parts) != 3:
            raise TreeError("apply_failed", "Unexpected git apply --numstat output: " + _text(field))
        paths.append(parts[2])
    return paths


def apply(repo, patch):
    """Apply `patch` to repo's working tree, all or nothing (no index, no commit). Patches that
    touch .git, EXCLUDED, a private path (see _private), a mount point, a symlink or a submodule,
    or an absolute or '..' path, are refused (unsafe_patch)."""
    if not isinstance(patch, bytes):
        raise TypeError("patch must be bytes")
    repo = _toplevel(repo)
    if not patch.strip():
        raise TreeError("apply_failed", "The patch is empty; there is nothing to apply")
    for line in patch.splitlines():
        mode = MODE_HEADER.match(line)
        if mode and (mode.group(1) or mode.group(2)).decode() in (MODE_SYMLINK, MODE_GITLINK):
            raise TreeError("unsafe_patch", "The patch changes a symlink or a submodule: " + _text(line))
        if SUBPROJECT_LINE.match(line):
            raise TreeError("unsafe_patch", "The patch changes a submodule: " + _text(line))
    named = [_cunquote(m.group(1)) for m in map(SOURCE_HEADER.match, patch.splitlines()) if m]
    paths = _patch_paths(repo, patch)
    points = [os.fsencode(p) for p in mount_points(repo)]
    for path in [*named, *paths]:
        reason = _unsafe_path(path, points)
        if reason:
            raise TreeError("unsafe_patch", f"The patch touches {reason}: {_text(path)}")
    object_format = _git(repo, ["rev-parse", "--show-object-format"], "apply_failed").stdout.decode().strip()
    options = ["apply", "--binary", "--whitespace=nowarn"]
    with tempfile.TemporaryDirectory(prefix="agentrun-apply-") as temporary:
        # The patch holds the raw bytes that snapshot() and diff() hash with --no-filters. A plain
        # `git apply` would pass the files it reads through the repository's clean filter and eol
        # conversion (and the result through the smudge filter), so it runs in repo's working tree
        # with an empty, temporary Git directory whose info/attributes turns every conversion off;
        # info/attributes overrides .gitattributes, and the parent's config (filter commands) is
        # not read. Nothing is written to the parent's .git.
        neutral = _neutral_repository(Path(temporary) / "neutral", object_format, "apply_failed")
        env = _environment(GIT_DIR=str(neutral), GIT_WORK_TREE=str(repo))
        check = _git(repo, [*options, "--check", "-"], "conflict", env=env, input=patch, check=False)
        if check.returncode:
            raise TreeError("conflict", _text(check.stderr).strip() or "git apply --check failed")
        _git(repo, [*options, "-"], "apply_failed", env=env, input=patch)
    files = []
    for path in [*named, *paths]:
        if _text(path) not in files:
            files.append(_text(path))
    return {"applied": True, "files": files}


def _pattern_parts(pattern):
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError(f"A collect pattern must be a non-empty string: {pattern!r}")
    if "\0" in pattern:
        raise ValueError(f"A collect pattern must not contain NUL: {pattern!r}")
    path = PurePosixPath(pattern)
    if path.is_absolute():
        raise ValueError("A collect pattern must be relative: " + pattern)
    if ".." in path.parts:
        raise ValueError("A collect pattern must not contain '..': " + pattern)
    if not path.parts or path.parts == (".",):
        raise ValueError("A collect pattern must name files: " + pattern)
    return path.parts


def _matches(parts, pattern):
    """pathlib-style glob match of a relative file path: '*' stays within one component and
    '**' matches zero or more components (also at the end, as in Python 3.13)."""
    if not pattern:
        return not parts
    if pattern[0] == "**":
        return any(_matches(parts[skip:], pattern[1:]) for skip in range(len(parts) + 1))
    return bool(parts) and fnmatch.fnmatchcase(parts[0], pattern[0]) and _matches(parts[1:], pattern[1:])


def _open_nofollow(root, parts):
    """root/parts... opened for binary reading, every component opened without following
    symlinks; None when it is not a regular file."""
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    stream = os.fdopen(fd, "rb")
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        stream.close()
        return None
    return stream


def collect(work, patterns, dest):
    """Copy the regular files in `work` that match any relative glob pattern into `dest`, keeping
    their relative paths. Symlinks are skipped and never followed; .git and EXCLUDED are never
    collected. Each file is streamed from the descriptor opened without following symlinks, never
    read whole into memory. Returns the relative paths copied."""
    if isinstance(patterns, str) or not isinstance(patterns, (list, tuple)):
        raise ValueError("collect patterns must be a list of strings")  # noqa: TRY004 -- caller input, as for a bad pattern
    compiled = [_pattern_parts(p) for p in patterns]
    work = Path(os.path.abspath(work))
    dest = Path(os.path.abspath(dest))
    if not work.is_dir() or work.is_symlink():
        raise ValueError(f"The work copy is not a directory: {work}")
    if dest.is_relative_to(work):
        raise ValueError(f"The collect destination must be outside the work copy: {dest}")
    copied = []
    if not compiled:
        return copied
    for current, directories, names in os.walk(work, followlinks=False):
        relative = Path(current).relative_to(work).parts
        # os.walk does not descend into symlinked directories; prune Git's and agentrun's folders.
        directories[:] = sorted(
            d for d in directories
            if d != ".git" and not (not relative and d in EXCLUDED)
        )
        for name in sorted(names):
            parts = (*relative, name)
            if not relative and name in EXCLUDED:
                continue
            if not any(_matches(parts, p) for p in compiled):
                continue
            try:
                source = _open_nofollow(work, parts)
            except OSError as error:
                if error.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENOENT):
                    continue  # a symlink (or a path that changed into one) is not collected
                raise
            if source is None:
                continue  # not a regular file
            with source:
                target = dest.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                temporary = target.with_name(target.name + ".collect-tmp")
                try:
                    with open(temporary, "wb") as output:
                        shutil.copyfileobj(source, output, COPY_CHUNK)
                    temporary.replace(target)
                except BaseException:
                    temporary.unlink(missing_ok=True)
                    raise
            copied.append("/".join(parts))
    return copied
