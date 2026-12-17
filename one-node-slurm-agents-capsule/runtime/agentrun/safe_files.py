#!/usr/bin/env python3
"""Host-side file access inside folders an agent can write to, without following its symbolic links.

A run folder is /runs (read-write) in its container, a session store's folders are the CLIs' homes
there, and a repository is /workspace. Whatever runs outside the container (the launcher, the
batch script's clean-up, the history collector, the overseer's service) must not let a symbolic
link the agent left there send a read or a write to another file of the person's: every step
below the given root is opened with O_NOFOLLOW, files are written to a fresh temporary name and
moved into place, and reads take regular files only. Standard library only, Python 3.7+ (it runs
on the compute node too).

Command line, for the bash parts of the launcher:
  safe_files.py write ROOT REL [--mode 600]   stdin -> ROOT/REL
  safe_files.py append ROOT REL               stdin appended to ROOT/REL
  safe_files.py prepare-run RUN               after a session: live/ is a real folder again and
                                              the files the clean-up writes are not links
  safe_files.py copy-goal RUN DEST            RUN/goal.yaml (a regular file, at most 1 MiB) -> DEST
"""

from __future__ import annotations

import argparse
import os
import secrets
import stat
import sys
from pathlib import Path

# What the clean-up after a session writes into the run folder (submit.sbatch, the interactive
# clean-up, sessions.py finalize). prepare-run removes links at these names before that happens.
CLEANUP_FILES = (
    "live/exit_code.txt", "live/status.json", "live/session_finished.txt",
    "live/session_finished.txt.tmp", "live/post_exit.log", "live/history_export.log",
    "live/home_cleanup.log", "live/home_cleanup_failed.txt", "live/stderr.log", "live/slurm_job_id.txt",
    "artifacts/environment.txt", "artifacts/container.txt", "session.json", "session.json.tmp",
)


class UnsafePath(ValueError):
    """A step of the path is a symbolic link, or not what it should be."""


def _parts(path: Path, root: Path) -> tuple:
    relative = Path(os.path.normpath(path)).relative_to(os.path.normpath(root))
    parts = relative.parts
    if not parts or any(part in (".", "..") for part in parts):
        raise UnsafePath(f"{path} は {root} の中のファイルではありません")
    return parts


def open_dir(root: Path, parts, create: bool = False, mode: int = 0o700) -> int:
    """A descriptor for root/parts..., each step opened without following links."""
    try:
        descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as error:
        raise UnsafePath(f"{root} を開けません: {error}") from error
    try:
        for part in parts:
            if create:
                try:
                    os.mkdir(part, mode, dir_fd=descriptor)
                except FileExistsError:
                    pass
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            except OSError as error:
                raise UnsafePath(f"{root}/{part} はフォルダではないか、シンボリックリンクです") from error
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def write(path, data, root, mode: int = 0o600, create_dirs: bool = True) -> None:
    """Replace root/…/path with data, through a fresh temporary file in the same folder."""
    path, root = Path(path), Path(root)
    parts = _parts(path, root)
    if isinstance(data, str):
        data = data.encode("utf-8")
    parent = open_dir(root, parts[:-1], create=create_dirs)
    temporary = f".agentrun-{secrets.token_hex(8)}.tmp"
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode,
                             dir_fd=parent)
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), mode)  # the umask may have narrowed or widened it
            stream.write(data)
        os.replace(temporary, parts[-1], src_dir_fd=parent, dst_dir_fd=parent)
    finally:
        try:
            os.unlink(temporary, dir_fd=parent)
        except FileNotFoundError:
            pass
        os.close(parent)


def append(path, data, root, mode: int = 0o600, create_dirs: bool = True, *, single_link=False) -> None:
    """Append data to root/…/path; a link at the name is refused."""
    path, root = Path(path), Path(root)
    parts = _parts(path, root)
    if isinstance(data, str):
        data = data.encode("utf-8")
    parent = open_dir(root, parts[:-1], create=create_dirs)
    try:
        descriptor = os.open(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, mode,
                             dir_fd=parent)
    except OSError as error:
        os.close(parent)
        raise UnsafePath(f"{path} に追記できません（シンボリックリンクか、通常のファイルではありません）") from error
    os.close(parent)
    with os.fdopen(descriptor, "ab") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or (single_link and info.st_nlink != 1):
            raise UnsafePath(f"{path} は通常のファイルではありません")
        stream.write(data)


def read(path, root, limit: int | None = None, *, single_link=False) -> bytes:
    """The bytes of a regular file root/…/path (at most limit + 1 when a limit is given).

    With single_link, reject hard links and changes during the read on the open descriptor.
    """
    path, root = Path(path), Path(root)
    parts = _parts(path, root)
    parent = open_dir(root, parts[:-1])
    try:
        descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except OSError as error:
        if isinstance(error, FileNotFoundError):
            raise
        raise UnsafePath(f"{path} を読めません（シンボリックリンクか、通常のファイルではありません）") from error
    finally:
        os.close(parent)
    before = os.fstat(descriptor)
    if not stat.S_ISREG(before.st_mode):  # before fdopen, which raises OSError for a folder
        os.close(descriptor)
        raise UnsafePath(f"{path} は通常のファイルではありません")
    with os.fdopen(descriptor, "rb") as stream:
        if single_link and before.st_nlink != 1:
            raise UnsafePath(f"{path} はハードリンクです")
        data = stream.read() if limit is None else stream.read(limit + 1)
        if single_link:
            after = os.fstat(stream.fileno())
            if (after.st_nlink != 1 or before.st_ctime_ns != after.st_ctime_ns
                    or before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns):
                raise UnsafePath(f"{path} は読み込み中に変更されました")
        return data


def read_text(path, root, limit: int | None = None, errors: str = "strict") -> str:
    return read(path, root, limit).decode("utf-8", errors)


def no_links(path, root) -> bool:
    """True when path is root itself or lies under it with no step (the last included) a link."""
    path, root = Path(path), Path(root)
    try:
        if os.path.normpath(path) == os.path.normpath(root):
            return not root.is_symlink()
        parts = _parts(path, root)
    except (ValueError, UnsafePath):
        return False
    current = root
    if current.is_symlink():
        return False
    for part in parts:
        current = current / part
        if current.is_symlink():
            return False
    return True


def prepare_run(run) -> list:
    """After a session, before the clean-up writes: live/ and artifacts/ are real folders, and
    the files the clean-up writes are not links. Returns what was set aside or removed."""
    run = Path(run)
    changed = []
    if run.is_symlink() or not run.is_dir():
        raise UnsafePath(f"{run} は実行フォルダではありません")
    for folder in ("live", "artifacts"):
        path = run / folder
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            aside = run / f"{folder}.untrusted-{secrets.token_hex(4)}"
            os.rename(path, aside)
            changed.append(f"{folder} -> {aside.name}")
        if not path.exists():
            path.mkdir(mode=0o700)
    for rel in CLEANUP_FILES:
        path = run / rel
        if path.is_symlink():
            path.unlink()
            changed.append(f"removed link {rel}")
        elif path.exists() and not path.is_file():
            # A folder, a named pipe or a socket at the name: a write would fail or wait forever.
            aside = path.with_name(f"{path.name}.untrusted-{secrets.token_hex(4)}")
            os.rename(path, aside)
            changed.append(f"{rel} -> {aside.name}")
    return changed


GOAL_LIMIT = 1 << 20


def copy_goal(run, dest) -> int:
    """Copy RUN/goal.yaml, a regular file read without following links, to dest (a resume's new
    run). RUN itself is resolved first. Returns the exit status: 1 when it cannot be copied."""
    source = Path(run).resolve()
    try:
        data = read(source / "goal.yaml", source, GOAL_LIMIT)
    except (OSError, ValueError) as error:
        print("safe_files: {}".format(error), file=sys.stderr)
        return 1
    if len(data) > GOAL_LIMIT:
        print("目標ファイルが大きすぎます（1 MiB まで）", file=sys.stderr)
        return 1
    try:
        Path(dest).write_bytes(data)
    except OSError as error:
        print("safe_files: {}".format(error), file=sys.stderr)
        return 1
    return 0


def main(argv) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("write", "append"):
        command = sub.add_parser(name)
        command.add_argument("root", type=Path)
        command.add_argument("rel")
        command.add_argument("--mode", default="600")
    sub.add_parser("prepare-run").add_argument("run", type=Path)
    command = sub.add_parser("copy-goal")
    command.add_argument("run", type=Path)
    command.add_argument("dest", type=Path)
    options = parser.parse_args(argv)
    if options.action == "copy-goal":
        return copy_goal(options.run, options.dest)
    if options.action == "prepare-run":
        for line in prepare_run(options.run):
            print(f"実行フォルダの中のシンボリックリンクを片付けました: {line}", file=sys.stderr)
        return 0
    data = sys.stdin.buffer.read()
    target = options.root / options.rel
    (write if options.action == "write" else append)(target, data, options.root, mode=int(options.mode, 8))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, ValueError) as error:
        print(f"safe_files: {error}", file=sys.stderr)
        sys.exit(2)
