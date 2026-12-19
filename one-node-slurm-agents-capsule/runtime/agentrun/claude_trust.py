"""Carry one interactive Claude Code trust decision across disposable capsule homes.

The launcher supplies the host workspace before srun. Never take a host path or
credentials from the running container. Only the exact /workspace decision may
return from that run, and only to the same checkout.
"""

import argparse
import fcntl
import hashlib
import json
import os
import secrets
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple, Optional

import run_settings
import safe_files

WORKSPACE = "/workspace"
TRUST = "hasTrustDialogAccepted"
MAX_CONFIG = 16 * 1024 * 1024
ERRORS = (OSError, ValueError, RuntimeError, OverflowError, subprocess.SubprocessError)


class Pending(NamedTuple):
    source: Path
    repo: Path
    identity: str
    previous: Optional[bytes]


def birth_times(paths):
    """Linux may reuse both directory inodes immediately after a checkout is removed.

    GNU stat reports birth time with subsecond precision, or '-' on filesystems without it.
    Python's Linux stat_result has no equivalent. mtime and ctime change with ordinary edits.
    """
    return subprocess.check_output(
        ["stat", "-c", "%w", "--", *paths], timeout=2, stderr=subprocess.DEVNULL,
        env={"PATH": os.defpath, "LC_ALL": "C", "TZ": "UTC0"},
    )


def fingerprint(repo):
    """Separate checkouts, including replacements at the same host path. Never execute Git."""
    root = repo.stat()
    if not stat.S_ISDIR(root.st_mode):
        raise ValueError("作業フォルダがありません")
    ids = [(root.st_dev, root.st_ino)]
    paths = [repo]
    worktree = b""
    git_path = repo / ".git"
    try:
        git = git_path.lstat()
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISREG(git.st_mode):
            # A worktree's .git file can be repointed without replacing the file.
            worktree = safe_files.read(git_path, repo, 4096, single_link=True)
            if len(worktree) > 4096:
                raise ValueError(".git ファイルが大きすぎます")
        elif not stat.S_ISDIR(git.st_mode):
            raise ValueError(".git の種類を確認できません")
        ids.append((git.st_dev, git.st_ino))
        paths.append(git_path)
    key = b"\0".join((os.fsencode(repo), str(ids).encode(), birth_times(paths), worktree))
    return hashlib.sha256(key).hexdigest()


def matches_launch(run, repo):
    """Ordinary data mounts are fine. A replacement checkout or config needs its own check."""
    launch = run_settings.load(run)
    session = run_settings.manifest(run)
    if (launch["options"].get("repo") != str(repo)
            or session.get("repo") != str(repo) or session["agent"] != "claude"):
        return False
    for spec in launch["binds"]:
        parts = spec.split(":")
        if len(parts) not in (2, 3) or not parts[1].startswith("/"):
            return False
        target = os.path.normpath("/" + parts[1].lstrip("/"))
        if target in ("/", WORKSPACE, "/home", "/home/sandbox", "/home/sandbox/.claude.json",
                      "/workspace/CLAUDE.md", "/workspace/CLAUDE.local.md", "/workspace/.mcp.json"):
            return False
        for path in ("/workspace/.git", "/workspace/.claude", "/home/sandbox/.claude"):
            if target == path or target.startswith(path + "/"):
                return False
    return True


@contextmanager
def locked_store():
    """Serialize only the small host record updates, never a session or a model call."""
    home = Path.home().resolve()
    folder = home / ".agentrun/claude-trust"
    directory = safe_files.open_dir(home, (".agentrun", "claude-trust"), create=True)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("信頼情報の保存先の権限を確認してください")
        fd = os.open(".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("信頼情報をロックできません")
            deadline = time.monotonic() + 0.5
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
            yield folder
        finally:
            os.close(fd)
    finally:
        os.close(directory)


def record_path(folder, repo):
    return folder / hashlib.sha256(os.fsencode(repo)).hexdigest()


def record(folder, repo):
    try:
        return safe_files.read(record_path(folder, repo), folder, 128, single_link=True)
    except FileNotFoundError:
        return None


def accepted(identity):
    return ("trusted-v1 " + identity + "\n").encode()


def config(run):
    path = run / "home/.claude.json"
    try:
        raw = safe_files.read(path, run, MAX_CONFIG, single_link=True)
    except FileNotFoundError:
        return {}
    if len(raw) > MAX_CONFIG:
        raise ValueError("Claude Code の設定が大きすぎます")
    if not raw.strip():
        return {}
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("projects", {}), dict):
        raise ValueError("Claude Code の設定を読み取れません")
    return data


def stage(run, trusted):
    """Change only the temporary copy. Imported trust must not authorize every /workspace."""
    data = config(run)
    projects = data.get("projects", {})
    changed = False
    for name, entry in projects.items():
        if not isinstance(entry, dict):
            continue
        normalized = os.path.normpath("/" + name.lstrip("/"))
        if normalized in ("/", WORKSPACE) or normalized.startswith(WORKSPACE + "/"):
            if TRUST in entry:
                del entry[TRUST]
                changed = True
    if trusted:
        entry = data.setdefault("projects", {}).setdefault(WORKSPACE, {})
        if isinstance(entry, dict):
            entry[TRUST] = True
            changed = True
    if changed:
        safe_files.write(run / "home/.claude.json", json.dumps(data, allow_nan=False) + "\n", run)


def prepare(run, workspace):
    """Keep the original host identity and reset generation in the launcher's memory."""
    pending = None
    trusted = False
    try:
        repo = workspace.resolve(strict=True)
        if matches_launch(run, repo):
            identity = fingerprint(repo)
            with locked_store() as folder:
                previous = record(folder, repo)
                trusted = previous == accepted(identity)
                if not trusted:
                    pending = Pending(workspace, repo, identity, previous)
        else:
            print("作業フォルダまたは設定のマウントが異なるため、今回は Claude Code の信頼を引き継ぎません。", file=sys.stderr)
    except ERRORS:
        print("Claude Code の信頼情報を参照できません。今回は起動時に確認します。", file=sys.stderr)
    stage(run, trusted)
    return pending


def finish(run, pending):
    """A reset during a session wins over the late write, even on the first launch."""
    if pending is None:
        return
    source, repo, identity, previous = pending
    try:
        project = config(run).get("projects", {}).get(WORKSPACE)
        if not isinstance(project, dict) or project.get(TRUST) is not True:
            return
        if source.resolve(strict=True) != repo or fingerprint(repo) != identity:
            return
        with locked_store() as folder:
            if record(folder, repo) == previous:
                safe_files.write(record_path(folder, repo), accepted(identity), folder)
    except ERRORS:
        print("Claude Code の信頼情報を保存できませんでした。次回の起動時に再確認します。", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description="agentrun での Claude Code の作業フォルダの信頼を確認・解除します。")
    parser.add_argument("action", choices=("status", "reset"), nargs="?", default="status")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="作業フォルダ（既定は現在のフォルダ）")
    args = parser.parse_args()
    repo = args.repo.expanduser().resolve(strict=True)
    if not repo.is_dir():
        parser.error("--repo に作業フォルダを指定してください")
    identity = fingerprint(repo) if args.action == "status" else None
    with locked_store() as folder:
        if args.action == "reset":
            # A unique reset stamp also invalidates pending first approvals.
            safe_files.write(record_path(folder, repo), "reset " + secrets.token_hex(16) + "\n", folder)
            print(f"信頼を解除しました。次回の Claude Code 起動時に確認します（{repo}）。")
        else:
            trusted = record(folder, repo) == accepted(identity)
            print(f"Claude Code  {repo}  " + ("信頼済み" if trusted else "未承認（起動時に確認）"))


if __name__ == "__main__":
    try:
        main()
    except ERRORS:
        print("信頼情報を操作できません。作業フォルダと ~/.agentrun/claude-trust の権限を確認してください。", file=sys.stderr)
        raise SystemExit(1)
