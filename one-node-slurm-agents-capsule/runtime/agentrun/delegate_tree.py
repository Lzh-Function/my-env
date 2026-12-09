"""Git and file helpers for delegations: snapshot, private work copy, ignored files, diff, apply and collect.

Nothing here writes to the parent repository's `.git` (no objects, no index, no refs): a snapshot
stores its objects in a separate object directory that borrows the parent's objects through
GIT_ALTERNATE_OBJECT_DIRECTORIES, and every index is a temporary file. A snapshot without a parent
commit (HEAD tracks a private path, or HEAD is unborn) copies every object it needs into that
directory, and its work copy does not borrow the parent's objects at all (see snapshot()).

Patches carry raw bytes. snapshot() and diff() hash file contents with `--no-filters`; the work
copy and the temporary Git directory in which apply() applies the patch to the base both have an
info/attributes that turns off every filter, end-of-line and encoding conversion, and apply() writes
the files itself (three-way, see apply()). So snapshot, checkout, diff and apply never run a clean
or smudge filter configured by the repository, and files hold exactly the snapshot's bytes.
(fingerprint() runs `git status` in the parent, which may run the parent's own clean filter on files
whose stat data changed, as any `git status` there does.)

Paths that cross-review's snapshot never copies (credentials, agent state, caches:
review_snapshot.private) never enter the work copy, never enter a patch, and are refused by apply().
"""

import contextlib
import errno
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path, PurePosixPath

import delegate_config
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

# apply(): the modes of the files it writes, the prefix of the temporary files and backups it keeps beside
# them while it runs, the bytes Git searches for NUL to call a file binary (buffer_is_binary), and how many
# conflicting paths its message names (TreeError.paths has them all).
REGULAR_MODES = ("100644", "100755")
APPLY_TEMPORARY = ".agentrun-apply-"
BINARY_PROBE = 8000
CONFLICTS_LISTED = 50
# What is in the working tree where apply() expects a file (or nothing), and in the path of a file.
OURS_KINDS = {"missing": "missing", "file": "a different file", "link": "a symbolic link", "folder": "a folder",
              "special": "a special file"}
BLOCKERS = {"file": "a file", "link": "a symbolic link", "special": "a special file"}
UNSTABLE = "it changed while the runtime read it, or cannot be read"
# The names apply() gives its temporary files, the backups of the files it replaces and the folders it sets
# aside (_place, _set_aside). One left in a working tree is what an apply interrupted by a crash left behind:
# never part of a snapshot, a work copy, a patch or a fingerprint, and apply() refuses to run beside one.
LEFTOVER = re.compile(re.escape(APPLY_TEMPORARY).encode() + rb"[0-9a-f]{12}\.(?:tmp|orig|dir)")


class TreeError(ValueError):
    """A delegation tree operation failed; `kind` is one of KINDS. `paths` lists the conflicting paths of a
    conflict (apply())."""

    def __init__(self, kind, message, paths=None):
        if kind not in KINDS:
            raise ValueError("Unknown TreeError kind: " + repr(kind))
        super().__init__(message)
        self.kind = kind
        self.paths = paths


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


def _leftover(path):
    """Whether a part of `path` (bytes) is the name of an apply leftover (LEFTOVER)."""
    return any(LEFTOVER.fullmatch(part) for part in path.split(b"/"))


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


def _stage(top, env, prefixes, kind, ignored=frozenset()):
    """Make the temporary index (GIT_INDEX_FILE in env, already holding the base tree) match the
    working tree: tracked and untracked non-ignored files, minus the excluded prefixes, the
    private paths (_private) and the untracked paths in `ignored` (bytes). Writes the blobs to the object directory in env. Submodules keep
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
        if hidden is not None or _is_excluded(path, prefixes) or _leftover(path) \
                or (path not in cached and path in ignored):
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


def snapshot(repo, objects, excluded=None, private=None):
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
    the snapshot left out are appended to it, sorted and once each. With `private` (a list), so are
    those of every file it left out, untracked ones included (what diff() of the working tree itself
    would list as "excluded" right now)."""
    for value, label in ((excluded, "excluded"), (private, "private")):
        if value is not None and not isinstance(value, list):
            raise TypeError(label + " must be a list or None")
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
        left_out, tracked = _stage(repo, env, prefixes, "snapshot_failed")
        tree = _git(repo, ["write-tree"], "snapshot_failed", env=env).stdout.decode().strip()
        parents = ["-p", head] if head and not tracked else []
        commit = _git(repo, ["commit-tree", "--no-gpg-sign", *parents,
                             "-m", "agentrun delegation snapshot", tree],
                      "snapshot_failed", env=env).stdout.decode().strip()
        if not parents:
            _self_contained(repo, env, objects, commit)
    if excluded is not None:
        excluded.extend(tracked)
    if private is not None:
        private.extend(left_out)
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


def diff(work, base, patch_file=None, objects=None, unless=None, ignored=frozenset()):
    """Changes in `work` relative to `base`: untracked non-ignored files included, EXCLUDED
    excluded, and so are the untracked paths in `ignored` (bytes: those copy_ignored() copied into
    the work copy, which a changed .gitignore there would otherwise make look added). Private paths the delegate created are left out of the patch and listed under
    "excluded" (apply() refuses them; the base never holds one). Uses a temporary index; work's
    own index is not touched.

    With `objects` (the snapshot's object directory), `work` is the repository the snapshot was
    taken of (an in_place delegation): the base is read from `objects`, the blobs of the working
    tree are written there, the temporary index lives beside it, and mount points are left out as
    snapshot() leaves them out, so nothing is written to that repository's `.git`.

    The patch holds every new binary file base85-encoded, so Git writes it to a file, never to a
    pipe read into memory. With `patch_file`, the patch is written there (through a ".tmp" file
    beside it, then renamed) and the result has "patch_file", "patch_sha256" and "patch_size"
    instead of "patch", so the caller never holds it in memory; without it, the file is read back
    once and returned as "patch" (bytes).

    With `unless` (a tree ID, or "base" for the tree of base), nothing is written when the working
    tree, staged as above, is that tree: the result is then only {"tree": tree, "unchanged": True}
    (the periodic partial patch of a running turn is written only when the tree changed). Its blobs
    and tree go to a temporary object directory, removed afterwards (the object stores above are
    read as alternates): each version of a growing file would otherwise stay there for good, and the
    tree ID is only ever compared with the next one."""
    work = _toplevel(work)
    base = _commit_id(base, "diff_failed")
    if objects is None:
        stores, prefixes, scratch = {}, _excluded_prefixes(), _git_directory(work)
    else:
        objects = Path(os.path.abspath(objects))
        if not objects.is_dir():
            raise TreeError("diff_failed", f"Snapshot object directory not found: {objects}")
        stores = {"GIT_OBJECT_DIRECTORY": str(objects),
                  "GIT_ALTERNATE_OBJECT_DIRECTORIES": os.fsdecode(_cquote(os.fsencode(_object_directory(work))))}
        prefixes, scratch = _excluded_prefixes(mount_points(work)), objects.parent
    base = _git(work, ["rev-parse", "--verify", base + "^{commit}"], "diff_failed",
                env=_environment(**stores)).stdout.decode().strip()
    common = ["diff-tree", "-r", "-M", "--no-ext-diff", "--no-textconv", "--no-color"]
    with tempfile.TemporaryDirectory(prefix="agentrun-diff-", dir=scratch) as temporary:
        if unless is not None:
            readable = ([objects] if objects is not None else []) + [_object_directory(work)]
            stores = {"GIT_OBJECT_DIRECTORY": str(Path(temporary) / "objects"),
                      "GIT_ALTERNATE_OBJECT_DIRECTORIES": os.fsdecode(b":".join(_cquote(os.fsencode(path))
                                                                               for path in readable))}
            os.mkdir(stores["GIT_OBJECT_DIRECTORY"])
        env = _environment(GIT_INDEX_FILE=str(Path(temporary) / "index"), **stores)
        _git(work, ["read-tree", base], "diff_failed", env=env)
        excluded, _ = _stage(work, env, prefixes, "diff_failed", ignored)
        tree = _git(work, ["write-tree"], "diff_failed", env=env).stdout.decode().strip()
        if unless is not None:
            if unless == "base":
                unless = _git(work, ["rev-parse", "--verify", base + "^{tree}"], "diff_failed",
                              env=env).stdout.decode().strip()
            if tree == unless:
                return {"tree": tree, "unchanged": True}
        patch_args = [*common, "-p", "--binary", "--full-index", "--src-prefix=a/", "--dst-prefix=b/",
                      base, tree]
        if patch_file is None:
            output = Path(temporary) / "patch"
            with open(output, "wb") as stream:
                _git(work, patch_args, "diff_failed", env=env, stdout=stream)
            patch = {"patch": output.read_bytes()}
        else:
            patch = _write_patch(work, patch_args, Path(patch_file), env)
        env = _environment(**stores)
        raw = _git(work, [*common, "-z", "--raw", base, tree], "diff_failed", env=env).stdout
        numstat = _git(work, [*common, "-z", "--numstat", base, tree], "diff_failed", env=env).stdout
    return {**patch, "files": _changed_files(raw, numstat), "tree": tree, "excluded": excluded}


def _write_patch(work, args, target, env):
    """Write the output of `git diff-tree` args to target (through target.tmp); its sha256 and size."""
    temporary = target.with_name(target.name + ".tmp")
    try:
        with open(temporary, "wb") as stream:
            _git(work, args, "diff_failed", env=env, stdout=stream)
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


# The repository's own instruction files passed to a delegate (project_rules), never the user's global ones.
PROJECT_RULES = ("CLAUDE.md", "AGENTS.md", "GEMINI.md")
PROJECT_RULES_LIMIT = 32 * 1024  # bytes of each passed on
LINK_HOPS = 8  # symbolic links followed (inside the snapshot's tree) to reach one


def _tree_entry(repo, env, base, path):
    """(mode, blob id) of path in the tree of base, or None when the tree has no such entry (no link on the
    way is followed: a path below a symbolic link is not in the tree)."""
    listing = _git(repo, ["ls-tree", "-z", "--full-tree", base, "--", path], "snapshot_failed", env=env).stdout
    for record in filter(None, listing.split(b"\0")):
        info, name = record.split(b"\t", 1)
        if name == os.fsencode(path):
            mode, _, sha = info.decode().split(" ")
            return mode, sha
    return None


def _blob_head(repo, env, sha, limit):
    """(the first limit bytes of blob sha, its size in bytes), never holding more than that in memory."""
    size = int(_git(repo, ["cat-file", "-s", sha], "snapshot_failed", env=env).stdout)
    with subprocess.Popen([*GIT, "-C", str(repo), "cat-file", "blob", sha], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env) as process:
        head = process.stdout.read(limit)
        process.stdout.close()
        code = process.wait()
    if len(head) != min(size, limit) or (size <= limit and code):
        raise TreeError("snapshot_failed", f"git cat-file could not read blob {sha} in {repo}")
    return head, size


def project_rules(repo, objects, base, names=PROJECT_RULES, limit=PROJECT_RULES_LIMIT):
    """The instruction files `names` (paths in the repository) as the snapshot `base` holds them: read from its
    tree in `objects` (and the parent's object store, its alternate), never from a working tree, so a private
    path the snapshot left out is never among them. A list, in the order of names, of {"path", "source" (the
    path read: path itself, or where its symbolic links lead), "size" (bytes), "text" (at most limit bytes,
    UTF-8 with replacement characters), "truncated", "same_as" (the earlier path with the same content, whose
    text is then None)}.

    A symbolic link is followed only inside the tree: a relative target that stays in the repository, at most
    LINK_HOPS of them. A name that is missing, not a regular file (a folder, a submodule) or a link that leads
    outside the repository, through another link or to nothing is left out."""
    repo = _toplevel(repo)
    base = _commit_id(base, "snapshot_failed")
    objects = Path(os.path.abspath(objects))
    if not objects.is_dir():
        raise TreeError("snapshot_failed", f"Snapshot object directory not found: {objects}")
    env = _environment(GIT_OBJECT_DIRECTORY=str(objects), GIT_LITERAL_PATHSPECS="1",
                       GIT_ALTERNATE_OBJECT_DIRECTORIES=os.fsdecode(_cquote(os.fsencode(_object_directory(repo)))))
    found, first = [], {}
    for name in names:
        source, item = name, _tree_entry(repo, env, base, name)
        for _ in range(LINK_HOPS):
            if item is None or item[0] != MODE_SYMLINK:
                break
            target = os.fsdecode(_blob_head(repo, env, item[1], 4096)[0])
            source = posixpath.normpath(posixpath.join(posixpath.dirname(source), target))
            if target.startswith("/") or source in (".", "..") or source.startswith("../"):
                item = None
                break
            item = _tree_entry(repo, env, base, source)
        if item is None or item[0] not in ("100644", "100755"):
            continue
        sha = item[1]
        entry = {"path": name, "source": source, "size": None, "text": None, "truncated": False,
                 "same_as": first.get(sha)}
        head, entry["size"] = _blob_head(repo, env, sha, limit)
        if entry["same_as"] is None:
            first[sha] = name
            entry["text"] = head.decode("utf-8", "replace")
            entry["truncated"] = entry["size"] > limit
        found.append(entry)
    return found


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
    records = [r for r in status.split(b"\0")
               if r and not _is_excluded(r[3:].rstrip(b"/"), prefixes) and not _leftover(r[3:].rstrip(b"/"))]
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
    if _is_excluded(path, _excluded_prefixes()) or _leftover(path):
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


def apply(repo, patch, base, objects, tree=None):
    """Apply a delegation's `patch` (diff() of its work copy against `base`, the snapshot commit whose
    objects are in `objects`) to repo's working tree, all or nothing, with a three-way decision for
    each file (no index, no commit). Patches that touch .git, EXCLUDED, a private path (see _private),
    a mount point, a symlink or a submodule, or an absolute or '..' path, are refused (unsafe_patch).

    What gets applied is the patch applied to `base` in a temporary index (never the work copy, which
    may have changed since); with `tree`, that result must be the tree diff() recorded for the patch.
    For each changed path, with base = the file in `base`, theirs = the file in that result and ours =
    the file in repo now (read without following symbolic links):
      - ours == theirs: nothing to do; ours == base: theirs is written (or the file is deleted);
      - otherwise a text file that both changed, without a change of mode by the delegate, is merged
        with `git merge-file` (merged); overlapping changes are a conflict;
      - anything else is a conflict: a binary file, a mode change, a deletion or an addition (a
        rename is both) whose path changed in repo, and a symbolic link, a folder or another file in
        the way (a folder the delegate replaced with a file is no conflict when the patch's deletions
        leave nothing in it). A folder (or a file not deleted by the patch) in a path, or a symbolic link
        in it, is a conflict, so nothing is written through a link.
    With any conflict, nothing is written: TreeError("conflict") whose `paths` lists them all.

    Files hold exactly the bytes of theirs or of the merge of the raw bytes: no filter, end-of-line or
    encoding conversion runs (git merge-file does none; nothing reads the repository's config).

    Writing: each new file is first written to a temporary file in its own folder. Right before it
    takes the place of a file, that file is checked again against what was decided on (identity,
    size, modification time and mode, then its bytes); a file that changed, or one that appeared where none was,
    stops the apply (conflict). A replaced or deleted file is kept as a hard link beside it until the
    end, so that on any error everything already done is undone (files restored, folders made
    removed, files added removed) and the error raised; when undoing fails too, apply_failed names
    what could not be restored. Afterwards folders the deletions emptied are removed, as git apply
    does. Modes are kept (permission bits of the replaced file; the delegate's executable bit where
    it changed it; new files get the umask's).

    Windows that remain: a write to a file between its last check and its replacement (microseconds)
    is lost, as is one made through a descriptor opened before the check; a crash of the process
    midway leaves the files written so far applied, with APPLY_TEMPORARY files (temporary files and
    the hard links of the originals, in a folder set aside when one became a file) beside them.

    Returns {"applied": True, "files": every changed path (both of a rename), "merged": those merged}."""
    if not isinstance(patch, bytes):
        raise TypeError("patch must be bytes")
    repo = _toplevel(repo)
    if not patch.strip():
        raise TreeError("apply_failed", "The patch is empty; there is nothing to apply")
    for line in patch.splitlines():
        mode = MODE_HEADER.match(line)
        if mode and (mode.group(1) or mode.group(2)).decode() in (MODE_SYMLINK, MODE_GITLINK):
            raise TreeError("unsafe_patch", "The patch changes a symlink or a submodule: " + _text(line))
    named = [_cunquote(m.group(1)) for m in map(SOURCE_HEADER.match, patch.splitlines()) if m]
    paths = _patch_paths(repo, patch)
    points = [os.fsencode(p) for p in mount_points(repo)]
    for path in [*named, *paths]:
        reason = _unsafe_path(path, points)
        if reason:
            raise TreeError("unsafe_patch", f"The patch touches {reason}: {_text(path)}")
    base = _commit_id(base, "apply_failed")
    if tree is not None and (not isinstance(tree, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tree)):
        raise TreeError("apply_failed", f"Not a full tree id: {tree!r}")
    objects = Path(os.path.abspath(objects))
    if not objects.is_dir():
        raise TreeError("apply_failed", f"Snapshot object directory not found: {objects}")
    object_format = _git(repo, ["rev-parse", "--show-object-format"], "apply_failed").stdout.decode().strip()
    stores = _cquote(os.fsencode(objects)) + b":" + _cquote(os.fsencode(_object_directory(repo)))
    with tempfile.TemporaryDirectory(prefix="agentrun-apply-", dir=objects.parent) as temporary:
        temporary = Path(temporary)
        # An empty repository whose info/attributes turns every conversion off; the snapshot's objects
        # and the parent's are read as alternates, new ones are written to it. Nothing is written to the
        # parent's .git or to the snapshot.
        neutral = _neutral_repository(temporary / "neutral", object_format, "apply_failed")
        env = _environment(GIT_DIR=str(neutral), GIT_INDEX_FILE=str(temporary / "index"),
                           GIT_ALTERNATE_OBJECT_DIRECTORIES=os.fsdecode(stores))
        result = _result_tree(temporary, env, base, patch)
        if tree is not None and result != tree:
            raise TreeError("apply_failed", f"The patch applied to {base} gives the tree {result}, not {tree} "
                                            "that the runtime recorded for it; not applying it")
        changes = _tree_changes(temporary, env, base, result, points)
        leftovers = _leftovers(os.fsencode(repo), changes)
        if leftovers:
            listed = "; ".join(json.dumps(_text(path)) for path in leftovers[:CONFLICTS_LISTED])
            more = len(leftovers) - CONFLICTS_LISTED
            raise TreeError("apply_failed", f"{len(leftovers)} file(s) or folder(s) left by an earlier apply that "
                                            f"was interrupted are beside files the patch changes in {repo}: "
                                            f"{listed}" + (f"; and {more} more" if more > 0 else "") + ". A "
                                            f"{APPLY_TEMPORARY}*.orig file is the original of a file beside it that "
                                            "was replaced or deleted, a .tmp file new content not yet in place, a "
                                            ".dir folder a folder that was replaced with a file. Restore or remove "
                                            "them first; nothing was written")
        plan, merged, conflicts = _plan(repo, changes, env, temporary / "staged", object_format)
        if conflicts:
            listed = "; ".join(json.dumps(_text(path)) + ": " + reason for path, reason in conflicts[:CONFLICTS_LISTED])
            more = len(conflicts) - CONFLICTS_LISTED
            raise TreeError("conflict", f"{len(conflicts)} file(s) changed in {repo} in a way the patch cannot be "
                                        f"applied over; nothing was written: {listed}"
                                        + (f"; and {more} more" if more > 0 else ""),
                            paths=[_text(path) for path, _ in conflicts])
        _write_plan(os.fsencode(repo), plan, object_format)
    return {"applied": True, "files": [_text(path) for path, _, _ in changes],
            "merged": [_text(path) for path in merged]}


def _leftovers(root, changes):
    """The apply leftovers (LEFTOVER) in the folders of the paths in `changes` (_tree_changes) under root
    (bytes), as sorted paths; a folder that is missing or not reachable without a symbolic link has none."""
    folders = {}
    for path, _, _ in changes:
        parts = tuple(path.split(b"/"))
        folders.setdefault(parts[:-1], parts)
    found = []
    for parent, parts in sorted(folders.items()):
        folder, _, _ = _parent(root, parts)
        if folder is None:
            continue
        try:
            names = [os.fsencode(name) for name in os.listdir(folder)]
        finally:
            os.close(folder)
        found += [b"/".join(parent + (name,)) for name in names if LEFTOVER.fullmatch(name)]
    return sorted(found)


def _result_tree(cwd, env, base, patch):
    """The tree of `patch` applied to `base` in env's temporary index (env's repository is neutral)."""
    _git(cwd, ["read-tree", base], "apply_failed", env=env)
    applied = _git(cwd, ["apply", "--cached", "--binary", "--whitespace=nowarn", "-"], "apply_failed", env=env,
                   input=patch, check=False)
    if applied.returncode:
        raise TreeError("apply_failed", f"The patch does not apply to its base snapshot {base}: "
                                        + (_text(applied.stderr).strip() or f"exit code {applied.returncode}"))
    return _git(cwd, ["write-tree"], "apply_failed", env=env).stdout.decode().strip()


def _tree_changes(cwd, env, base, result, points):
    """[(path, base entry, result entry)] of every file that differs between the trees (a rename is a
    deletion and an addition), sorted by path; an entry is (mode, object id) or None where there is
    no file. Only regular files: anything else, and an unsafe path, is refused (unsafe_patch)."""
    raw = _git(cwd, ["diff-tree", "-r", "--no-renames", "--no-abbrev", "-z", "--raw", base, result],
               "apply_failed", env=env).stdout
    fields = raw.split(b"\0")
    changes = []
    for index in range(0, len(fields) - 1, 2):
        old_mode, new_mode, old_id, new_id, code = fields[index].lstrip(b":").decode().split(" ")
        path = fields[index + 1]
        reason = _unsafe_path(path, points)
        if reason:
            raise TreeError("unsafe_patch", f"The patch touches {reason}: {_text(path)}")
        entries = []
        for mode, sha in ((old_mode, old_id), (new_mode, new_id)):
            if mode == "000000":
                entries.append(None)
            elif mode in REGULAR_MODES:
                entries.append((mode, sha))
            else:
                raise TreeError("unsafe_patch", f"The patch makes {_text(path)} a symlink or a submodule")
        if code not in ("A", "D", "M"):
            raise TreeError("unsafe_patch", f"Unexpected change {code} of {_text(path)}")
        changes.append((path, *entries))
    return changes


def _kind(folder, name):
    """What folder/name is, not following a symbolic link: missing, link, folder, file or special."""
    try:
        info = os.stat(name, dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        return "missing"
    if stat.S_ISLNK(info.st_mode):
        return "link"
    if stat.S_ISDIR(info.st_mode):
        return "folder"
    return "file" if stat.S_ISREG(info.st_mode) else "special"


def _parent(root, parts, create=None):
    """A descriptor of the folder of root/parts..., each step opened without following symbolic links;
    or (None, index, kind) when step parts[index] is not a folder (kind: missing, link, file or special).
    With `create` (a list), missing steps are made (mode 0o777 less the umask, as Git makes them) and
    appended to it as tuples of parts."""
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        for index, part in enumerate(parts[:-1]):
            if create is not None and _kind(directory, part) == "missing":
                os.mkdir(part, 0o777, dir_fd=directory)
                create.append(tuple(parts[:index + 1]))
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
            except OSError as error:
                if error.errno not in (errno.ENOENT, errno.ELOOP, errno.ENOTDIR):
                    raise
                kind = _kind(directory, part)
                if kind == "folder":
                    raise
                os.close(directory)
                return None, index, kind
            os.close(directory)
            directory = child
    except BaseException:
        os.close(directory)
        raise
    return directory, None, None


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_mode)


def _blob_id(stream, size, object_format):
    """The Git object id of the `size` bytes left in stream, or None when it holds another number."""
    digest = hashlib.new(object_format)
    digest.update(b"blob %d\0" % size)
    read = 0
    for chunk in iter(lambda: stream.read(COPY_CHUNK), b""):
        digest.update(chunk)
        read += len(chunk)
    return digest.hexdigest() if read == size else None


def _ours(root, parts, object_format):
    """repo's entry at parts (root and parts as bytes), never following a symbolic link:
    {"kind": "missing"}, {"kind": "blocked", "at": index, "by": kind} (parts[index], a step of its
    folder, is a link, a file or special), {"kind": "link" | "folder" | "special" | "unstable"
    (changed while read)}, or {"kind": "file", "mode", "perms", "id" (its Git blob id), "stat"}."""
    folder, index, kind = _parent(root, parts)
    if folder is None:
        return {"kind": "missing"} if kind == "missing" else {"kind": "blocked", "at": index, "by": kind}
    try:
        kind = _kind(folder, parts[-1])
        if kind != "file":
            return {"kind": kind}
        try:
            descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
        except OSError:
            return {"kind": "unstable"}
    finally:
        os.close(folder)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            return {"kind": "unstable"}
        sha = _blob_id(stream, info.st_size, object_format)
        if sha is None or _identity(os.fstat(descriptor)) != _identity(info):
            return {"kind": "unstable"}
    return {"kind": "file", "mode": "100755" if info.st_mode & 0o100 else "100644",
            "perms": stat.S_IMODE(info.st_mode), "id": sha, "stat": _identity(info)}


def _read_ours(root, parts, expected, object_format):
    """The bytes of repo's file at parts, or None when it is no longer the one `expected` describes."""
    folder, _, _ = _parent(root, parts)
    if folder is None:
        return None
    try:
        descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
    except OSError:
        return None
    finally:
        os.close(folder)
    with os.fdopen(descriptor, "rb") as stream:
        if _identity(os.fstat(descriptor)) != expected["stat"]:
            return None
        content = stream.read()
    digest = hashlib.new(object_format)
    digest.update(b"blob %d\0" % len(content) + content)
    return content if digest.hexdigest() == expected["id"] else None


def _same(ours, entry):
    """Whether repo's entry `ours` (_ours) holds what the tree entry (mode, id) or None holds."""
    if entry is None:
        return ours["kind"] == "missing"
    return ours["kind"] == "file" and (ours["mode"], ours["id"]) == entry


def _plan(repo, changes, env, staged, object_format):
    """(plan, merged paths, conflicts [(path, reason)]) for writing `changes` (_tree_changes) to repo; the
    content to write is staged in files under `staged` (outside repo). A step of the plan is {"path",
    "parts", "write": staged file or None to delete, "exec", "perms" (None for a new file), "ours"}; "ours" is
    {"kind": "emptied"} for a folder the delegate replaced with a file once the plan's deletions empty it."""
    root = os.fsencode(repo)
    staged.mkdir()
    deleted = {path for path, _, theirs in changes if theirs is None}
    plan, merged, conflicts, replaced = [], [], [], []
    for number, (path, base, theirs) in enumerate(changes):
        parts = path.split(b"/")
        ours = _ours(root, parts, object_format)
        if ours["kind"] == "blocked" and ours["by"] == "file" and b"/".join(parts[:ours["at"] + 1]) in deleted:
            ours = {"kind": "missing"}  # a file the patch deletes, where it puts a folder
        if _same(ours, theirs):
            continue
        if ours["kind"] == "blocked":
            conflicts.append((path, BLOCKERS[ours["by"]] + " is in its path"))
            continue
        if ours["kind"] == "unstable":
            conflicts.append((path, UNSTABLE))
            continue
        step = {"path": path, "parts": parts, "write": None, "exec": theirs is not None and theirs[0] == "100755",
                "perms": ours.get("perms"), "ours": ours}
        if ours["kind"] == "folder" and base is None and theirs is not None \
                and any(other.startswith(path + b"/") for other in deleted):
            step["write"] = _stage_blob(env, staged, number, theirs[1])
            replaced.append(step)  # decided below, once every deletion is planned
            continue
        if _same(ours, base):
            if theirs is not None:
                step["write"] = _stage_blob(env, staged, number, theirs[1])
                if ours["kind"] == "file" and theirs[0] != base[0]:
                    step["perms"] = _with_exec(ours["perms"], step["exec"])
            plan.append(step)
            continue
        if base is None or theirs is None or ours["kind"] != "file":
            reason = ("the delegate added it, and " + OURS_KINDS[ours["kind"]] + " is here" if base is None
                      else "the delegate deleted it, and it changed here" if theirs is None
                      else "the delegate changed it, and here it is " + OURS_KINDS[ours["kind"]])
            conflicts.append((path, reason))
            continue
        if theirs[0] != base[0]:
            conflicts.append((path, "the delegate changed its mode, and it changed here too"))
            continue
        content = _merge(repo, env, staged, number, path, parts, base, theirs, ours, object_format)
        if isinstance(content, str):
            conflicts.append((path, content))
            continue
        step["write"] = content
        plan.append(step)
        merged.append(path)
    removed = {step["path"] for step in plan if step["write"] is None}
    for step in replaced:
        if _emptied_by(root, step["parts"], removed):
            step["ours"] = {"kind": "emptied"}
            plan.append(step)
        else:
            conflicts.append((step["path"], ("the delegate replaced this folder with a file, and the folder here "
                                             "holds more than the files the patch deletes")))
    conflicts.sort(key=lambda conflict: conflict[0])
    return plan, merged, conflicts


def _holds_only(directory, prefix, paths):
    """Whether the folder open as `directory` (its path prefix + b"/" is `prefix`) holds nothing but regular
    files in `paths` and folders holding the same, never following a symbolic link."""
    with os.scandir(directory) as entries:
        for entry in entries:
            name = os.fsencode(entry.name)
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
                try:
                    if not _holds_only(child, prefix + name + b"/", paths):
                        return False
                finally:
                    os.close(child)
            elif not (stat.S_ISREG(info.st_mode) and prefix + name in paths):
                return False
    return True


def _emptied_by(root, parts, paths):
    """Whether the folder root/parts... holds nothing but the files `paths` and folders (_holds_only)."""
    folder, _, _ = _parent(root, parts)
    if folder is None:
        return False
    try:
        directory = os.open(parts[-1], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=folder)
    except OSError:
        return False
    finally:
        os.close(folder)
    try:
        return _holds_only(directory, b"/".join(parts) + b"/", paths)
    finally:
        os.close(directory)


def _stage_blob(env, staged, number, sha):
    """Write the blob sha to a new file in staged (streamed, never in memory); its path."""
    target = staged / str(number)
    with open(target, "wb") as stream:
        _git(staged, ["cat-file", "blob", sha], "apply_failed", env=env, stdout=stream)
    return target


def _with_exec(perms, executable):
    """perms with the executable bits set where it is readable (as Git sets them), or cleared."""
    return perms | (perms & 0o444) >> 2 if executable else perms & ~0o111


def _merge(repo, env, staged, number, path, parts, base, theirs, ours, object_format):
    """The staged file holding the three-way merge of the text file at path (git merge-file of ours, base and
    theirs), or why it cannot be merged (a str: binary, overlapping changes, or changed while read)."""
    content = _read_ours(os.fsencode(repo), parts, ours, object_format)
    if content is None:
        return UNSTABLE
    sides = {"ours": content}
    for name, entry in (("base", base), ("theirs", theirs)):
        sides[name] = _git(staged, ["cat-file", "blob", entry[1]], "apply_failed", env=env).stdout
    if any(b"\0" in side[:BINARY_PROBE] for side in sides.values()):
        return "a binary file that both the delegate and this workspace changed"
    files = []
    for name in ("ours", "base", "theirs"):
        files.append(staged / (str(number) + "." + name))
        files[-1].write_bytes(sides[name])
    result = _git(staged, ["merge-file", "-p", *map(str, files)], "apply_failed", env=env, check=False)
    if 0 < result.returncode < 128:
        return "the delegate's changes overlap those made here"
    if result.returncode:
        raise TreeError("apply_failed", f"git merge-file failed for {_text(path)}: "
                                        + (_text(result.stderr).strip() or f"exit code {result.returncode}"))
    for file in files:
        file.unlink()
    target = staged / (str(number) + ".merged")
    target.write_bytes(result.stdout)
    return target


def _write_plan(root, plan, object_format):
    """Carry out the plan (_plan) in root (bytes): deletions first, then the files written in path order. On
    any error, what was done is undone (_undo) and the error raised (a conflict as such; another as
    apply_failed). Then the backups are removed and folders the deletions emptied are removed (a folder
    replaced with a file was set aside under an APPLY_TEMPORARY name holding its backups: it is removed)."""
    done = []
    try:
        for step in sorted(plan, key=lambda step: (step["write"] is not None, step["path"])):
            _place(root, step, done, object_format)
    except BaseException as error:
        failures = _undo(root, done)
        if failures:
            raise TreeError("apply_failed", "Applying stopped (" + type(error).__name__ + ": " + str(error) + ") "
                            "and undoing it failed, so the workspace holds part of the patch: "
                            + "; ".join(failures)) from error
        if isinstance(error, (TreeError, KeyboardInterrupt, SystemExit)):
            raise
        raise TreeError("apply_failed", "Applying stopped and nothing was changed: " + type(error).__name__ + ": "
                        + str(error)) from error
    try:
        asides = [record for record in done if record[0] == "aside"]
        for record in done:
            # The backups in a folder set aside go with it.
            if record[0] == "restore" and not any(record[1][:len(aside[1])] == aside[1] for aside in asides):
                _unlink(root, record[1][:-1] + (record[2],))
        for step in plan:
            if step["write"] is None:
                _prune(root, tuple(step["parts"][:-1]))
        for record in asides:
            folder, _, _ = _parent(root, record[1])
            if folder is None:
                raise OSError(errno.ENOENT, "the folder of " + _text(b"/".join(record[1])) + " is gone")
            try:
                shutil.rmtree(record[2], dir_fd=folder)  # never follows a link inside it
            finally:
                os.close(folder)
    except OSError as error:
        raise TreeError("apply_failed", "The patch was applied, but removing the backups (" + APPLY_TEMPORARY
                        + "*) or emptied folders failed: " + str(error)) from error


def _place(root, step, done, object_format):
    """Delete or write one file of the plan, recording in `done` what _undo needs: ("folder", parts) for a
    folder made, ("restore", parts, backup) for a file replaced or deleted (backup: its hard link beside it),
    ("added", parts, (device, inode)) for a file added, ("temporary", parts) for a temporary file, ("aside",
    parts, name) for a folder the deletions emptied, renamed beside it to make room for the file."""
    parts, ours, name = tuple(step["parts"]), step["ours"], step["parts"][-1]
    made = []
    try:
        folder, index, kind = _parent(root, parts, create=None if step["write"] is None else made)
    finally:
        done.extend(("folder", folder_parts) for folder_parts in made)
    if folder is None:
        raise TreeError("conflict", f"{_text(b'/'.join(parts[:index + 1]))}, in the path of {_text(step['path'])}, "
                                    f"is no longer a folder; nothing was changed", paths=[_text(step["path"])])
    try:
        temporary = None
        if step["write"] is not None:
            temporary = APPLY_TEMPORARY.encode() + secrets.token_hex(6).encode() + b".tmp"
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                 0o777 if step["exec"] else 0o666, dir_fd=folder)
            done.append(("temporary", parts[:-1] + (temporary,)))
            with os.fdopen(descriptor, "wb") as output, open(step["write"], "rb") as source:
                shutil.copyfileobj(source, output, COPY_CHUNK)
                if step["perms"] is not None:
                    os.fchmod(output.fileno(), step["perms"])
        if ours["kind"] == "file":
            if not _unchanged(folder, name, ours, object_format):
                raise TreeError("conflict", f"{_text(step['path'])} changed after it was checked; nothing was "
                                            "changed", paths=[_text(step["path"])])
            backup = APPLY_TEMPORARY.encode() + secrets.token_hex(6).encode() + b".orig"
            os.link(name, backup, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
            done.append(("restore", parts, backup))
            if _identity(os.stat(backup, dir_fd=folder, follow_symlinks=False))[:2] != ours["stat"][:2]:
                raise TreeError("conflict", f"{_text(step['path'])} changed after it was checked; nothing was "
                                            "changed", paths=[_text(step["path"])])
            if temporary is None:
                os.unlink(name, dir_fd=folder)
            else:
                os.replace(temporary, name, src_dir_fd=folder, dst_dir_fd=folder)
        else:
            # Nothing was here (or the patch's deletions emptied this folder path): link() never replaces
            # what appeared since the check.
            if ours["kind"] == "emptied":
                _set_aside(folder, step, done)
            try:
                os.link(temporary, name, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
            except FileExistsError:
                raise TreeError("conflict", f"{_text(step['path'])} appeared after it was checked; nothing was "
                                            "changed", paths=[_text(step["path"])]) from None
            info = os.stat(name, dir_fd=folder, follow_symlinks=False)
            done.append(("added", parts, (info.st_dev, info.st_ino)))
            os.unlink(temporary, dir_fd=folder)
    finally:
        os.close(folder)


def _set_aside(folder, step, done):
    """Rename the folder step["parts"] (in `folder`), which the deletions done so far emptied of all but their
    backups and empty folders, to an APPLY_TEMPORARY name beside it, recording it in `done`."""
    parts = tuple(step["parts"])
    backups = {b"/".join(record[1][:-1] + (record[2],)) for record in done if record[0] == "restore"}
    try:
        directory = os.open(parts[-1], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=folder)
    except OSError:
        directory = None
    try:
        emptied = directory is not None and _holds_only(directory, b"/".join(parts) + b"/", backups)
    finally:
        if directory is not None:
            os.close(directory)
    if not emptied:
        raise TreeError("conflict", f"{_text(step['path'])} changed after it was checked; nothing was changed",
                        paths=[_text(step["path"])])
    aside = APPLY_TEMPORARY.encode() + secrets.token_hex(6).encode() + b".dir"
    os.rename(parts[-1], aside, src_dir_fd=folder, dst_dir_fd=folder)
    done.append(("aside", parts, aside))


def _unchanged(folder, name, ours, object_format):
    """Whether folder/name is still the regular file `ours` (_ours) describes: the same identity, size,
    modification time and mode, and the same bytes."""
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
    except OSError:
        return False
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(descriptor)
        return _identity(info) == ours["stat"] and _blob_id(stream, info.st_size, object_format) == ours["id"]


def _undo(root, done):
    """Undo the records of _place, newest first; a description of each that failed (none: all undone)."""
    failures = []
    for record in reversed(done):
        kind, parts = record[0], record[1]
        try:
            folder, _, _ = _parent(root, parts)
            if folder is None:
                raise OSError(errno.ENOENT, "its folder is gone")
            try:
                if kind == "restore":
                    # Its original inode takes its name back (a no-op, leaving the backup, when the name
                    # still holds it).
                    os.replace(record[2], parts[-1], src_dir_fd=folder, dst_dir_fd=folder)
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(record[2], dir_fd=folder)
                elif kind == "added":
                    info = os.stat(parts[-1], dir_fd=folder, follow_symlinks=False)
                    if (info.st_dev, info.st_ino) != record[2]:
                        raise OSError(errno.EEXIST, "another file took its place")
                    os.unlink(parts[-1], dir_fd=folder)
                elif kind == "temporary":
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(parts[-1], dir_fd=folder)
                elif kind == "aside":
                    os.rename(record[2], parts[-1], src_dir_fd=folder, dst_dir_fd=folder)
                else:
                    os.rmdir(parts[-1], dir_fd=folder)
            finally:
                os.close(folder)
        except OSError as error:
            failures.append(_text(b"/".join(parts)) + " (" + kind + "): " + str(error))
    return failures


def _unlink(root, parts):
    """Remove root/parts... (a backup the apply made), never through a symbolic link."""
    folder, _, _ = _parent(root, parts)
    if folder is None:
        raise OSError(errno.ENOENT, "the folder of " + _text(b"/".join(parts)) + " is gone")
    try:
        os.unlink(parts[-1], dir_fd=folder)
    finally:
        os.close(folder)


def _prune(root, parts):
    """Remove the folder root/parts... and then each folder above it while they are empty (as git apply does
    after deleting a file), never through a symbolic link; root stays."""
    while parts:
        folder, _, _ = _parent(root, parts)
        if folder is None:
            return
        try:
            os.rmdir(parts[-1], dir_fd=folder)
        except OSError as error:
            if error.errno in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT, errno.ENOTDIR):
                return
            raise
        finally:
            os.close(folder)
        parts = parts[:-1]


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


def matches(path, patterns):
    """Whether the relative file path (text) matches any of the glob patterns, as collect() matches
    them ('*' within one component, '**' across any number of them)."""
    compiled = [_pattern_parts(p) for p in patterns]
    parts = PurePosixPath(path).parts
    return any(_matches(parts, p) for p in compiled)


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


def collect(work, patterns, dest, pruned=()):
    """Copy the regular files in `work` that match any relative glob pattern into `dest`, keeping
    their relative paths. Symlinks are skipped and never followed; .git, EXCLUDED and the folders
    `pruned` names (relative paths, such as mount points) are never collected. Each file is
    streamed from the descriptor opened without following symlinks, never read whole into memory.
    Returns the relative paths copied."""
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
            if d != ".git" and not (not relative and d in EXCLUDED) and "/".join((*relative, d)) not in pruned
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


# Paths named in the result of copy_ignored() (the count covers them all).
IGNORED_LISTED = 50


def _folder(root, parts, create=False):
    """A descriptor of root/parts..., every step opened without following symbolic links (and made
    first with create); OSError when a step is a link, not a folder or missing."""
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts:
            if create:
                try:
                    os.mkdir(part, 0o755, dir_fd=directory)
                except FileExistsError:
                    pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
    except BaseException:
        os.close(directory)
        raise
    return directory


def copy_ignored(repo, work, cancelled=None, room=None):
    """Copy the untracked files Git ignores in `repo` (.gitignore, info/exclude, the global excludes
    file) into its work copy `work` at the same relative paths: the data and build outputs a checkout
    lacks. Left out: EXCLUDED, mount points, nested repositories and private paths (_private, as for
    tracked files: credentials, agent state and caches such as .venv, node_modules and __pycache__).

    No symbolic link is followed: each source and each destination folder is opened step by step
    without following links, and each file is streamed. A symbolic link is copied (as a link) only
    when its target, resolved from its place in the work copy, lies inside the work copy. Links that
    lead elsewhere, special files, unreadable or vanished files and files whose folder in the work copy
    is a link or a file are skipped. `cancelled` (a threading.Event) stops the copy between files
    (InterruptedError). `room` is called with each file's size before it is copied and may raise to stop
    the copy.

    Returns {"files", "bytes", "skipped", "skipped_paths", "paths"}: files and links copied, bytes
    copied, the number of entries skipped (a private folder counts once, by its leading part), the
    first IGNORED_LISTED of them as {"path", "reason"}, and the relative path (bytes) of every file and
    link copied, which diff() leaves out of the patches of this work copy (its `ignored`)."""
    repo = _toplevel(repo)
    work = Path(os.path.abspath(work))
    if not work.is_dir() or work.is_symlink():
        raise ValueError(f"The work copy is not a directory: {work}")
    prefixes = _excluded_prefixes(mount_points(repo))
    listing = _git(repo, ["ls-files", "--others", "--ignored", "--exclude-standard", "-z", *_pathspec(prefixes)],
                   "snapshot_failed").stdout
    result = {"files": 0, "bytes": 0, "skipped": 0, "skipped_paths": [], "paths": []}
    private, links = set(), []

    def skip(path, reason):
        result["skipped"] += 1
        if len(result["skipped_paths"]) < IGNORED_LISTED:
            result["skipped_paths"].append({"path": _text(path), "reason": reason})

    for path in sorted(p for p in listing.split(b"\0") if p):
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError("Delegation cancelled")
        if path.endswith(b"/"):
            skip(path.rstrip(b"/"), "nested repository")
            continue
        if _is_excluded(path, prefixes) or _leftover(path):
            continue
        hidden = _private(path)
        if hidden is not None:
            if hidden not in private:
                private.add(hidden)
                skip(os.fsencode(hidden), "private path (credentials, agent state or a cache)")
            continue
        parts = os.fsdecode(path).split("/")
        try:
            source_folder = _folder(repo, parts[:-1])
        except OSError:
            skip(path, "a folder on its path is a symbolic link or gone")
            continue
        try:
            info = os.stat(parts[-1], dir_fd=source_folder, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                links.append((path, parts, os.readlink(parts[-1], dir_fd=source_folder)))
                continue
            if not stat.S_ISREG(info.st_mode):
                skip(path, "not a regular file")
                continue
            source = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                             dir_fd=source_folder)
        except FileNotFoundError:
            skip(path, "gone")
            continue
        except PermissionError:
            skip(path, "cannot be read")
            continue
        finally:
            os.close(source_folder)
        with os.fdopen(source, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                skip(path, "not a regular file")
                continue
            if room is not None:
                room(info.st_size)
            copied = _copy_into(work, parts, stream, info)
        if copied is None:
            skip(path, "its folder in the work copy is a symbolic link or a file, or it exists there")
            continue
        result["files"] += 1
        result["bytes"] += copied
        result["paths"].append(path)
    root = os.path.realpath(work)
    for path, parts, target in links:
        place = os.path.join(root, *parts[:-1])
        resolved = os.path.realpath(os.path.join(place, os.fsdecode(target)))
        if not (resolved == root or resolved.startswith(root + "/")):
            skip(path, "symbolic link to a place outside the work copy")
            continue
        try:
            folder = _folder(work, parts[:-1], create=True)
        except OSError as error:
            if error.errno not in (errno.ELOOP, errno.ENOTDIR):
                raise
            skip(path, "its folder in the work copy is a symbolic link or a file")
            continue
        try:
            os.symlink(target, parts[-1], dir_fd=folder)
        except FileExistsError:
            skip(path, "already in the work copy")
            continue
        finally:
            os.close(folder)
        result["files"] += 1
        result["paths"].append(path)
    return result


def _copy_into(work, parts, stream, info):
    """Stream the open source file into work/parts... (a new file with the source's permission bits
    and times); the bytes written, or None when its folder in the work copy is a link or a file or
    the file exists there already."""
    try:
        folder = _folder(work, parts[:-1], create=True)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            return None
        raise
    try:
        try:
            descriptor = os.open(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                 0o600, dir_fd=folder)
        except FileExistsError:
            return None
    finally:
        os.close(folder)
    with os.fdopen(descriptor, "wb") as output:
        shutil.copyfileobj(stream, output, COPY_CHUNK)
        output.flush()  # before the times are set: a later write would change them
        os.fchmod(output.fileno(), stat.S_IMODE(info.st_mode))
        os.utime(output.fileno(), ns=(info.st_atime_ns, info.st_mtime_ns))
        return output.tell()


# Paths in the folder a delegate works in that are hashed at the start and the end of each turn (integrity()):
# what Git, direnv and the agent CLIs read there as configuration, hooks, history or instructions. A folder is
# hashed with everything below it.
INTEGRITY_PATHS = (".git/config", ".git/hooks", ".git/info", ".git/HEAD", ".git/packed-refs", ".git/refs",
                   ".gitattributes", ".gitmodules", ".claude", ".mcp.json", ".codex", ".gemini", ".agents", ".agent",
                   ".github/workflows")
# Instruction files (and direnv's .envrc) that are read in any folder: hashed wherever they are.
INTEGRITY_NAMES = ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", "AGENTS.override.md", "GEMINI.md", ".envrc")
# Entries (files and folders) the search for INTEGRITY_NAMES looks at, at most.
INTEGRITY_WALK = 1_000_000


def integrity(work, pruned=()):
    """Signatures (delegate_config.signature) of INTEGRITY_PATHS and of every INTEGRITY_NAMES entry in `work`,
    keyed by relative path; no symbolic link is followed. Compared with delegate_config.changes, two of them
    show what changed there between the start and the end of a turn.

    The search for INTEGRITY_NAMES skips .git folders (nested repositories too), EXCLUDED, the folders `pruned`
    names (relative paths, such as mount points) and private folders (review_snapshot.private: caches such as
    .venv and node_modules, whose packages may ship such files, and the agent folders, which INTEGRITY_PATHS
    covers at the top). It costs one walk of the names in `work`, which stops after INTEGRITY_WALK entries, and
    one read of each file recorded, up to delegate_config.INTEGRITY_HASH_LIMIT bytes; at most
    delegate_config.INTEGRITY_ENTRIES entries are recorded. Either limit sets delegate_config.TRUNCATED."""
    work = os.path.abspath(work)
    entries = {}
    for relative in INTEGRITY_PATHS:
        if not delegate_config.hash_into(entries, work, relative, relative):
            return entries
    seen = 0
    root = os.open(work, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        for top, dirs, files, folder in os.fwalk(".", dir_fd=root, follow_symlinks=False):
            seen += len(dirs) + len(files)
            if seen > INTEGRITY_WALK:
                entries[delegate_config.TRUNCATED] = "truncated"
                return entries
            below = os.path.normpath(top)
            prefix = "" if below == "." else below + "/"
            for name in sorted(n for n in dirs + files if n in INTEGRITY_NAMES):
                value = delegate_config.signature(folder, name)
                if value is not None and not delegate_config.record(entries, prefix + name, value):
                    return entries
            dirs[:] = sorted(d for d in dirs if d != ".git" and not review_snapshot.private(d)
                             and prefix + d not in pruned and not (not prefix and d in EXCLUDED))
    finally:
        os.close(root)
    return entries
