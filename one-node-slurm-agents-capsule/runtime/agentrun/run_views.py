#!/usr/bin/env python3
"""What a container sees of the runs folders inside its repository: each run's artifacts/, read-only.

A runs folder (.agent-runs) under /workspace holds every run's scripts, settings, credentials
(RUN/home while it runs), session stores and hold-job folders, none of which a session may read
or change. The launcher hides each such folder behind a view: a folder of its own with one empty
RUN/artifacts per run, bound read-only over the runs folder, with each run's real artifacts/
bound read-only on top. Reports, metrics and diffs of earlier runs stay readable at the same path
(/workspace/.agent-runs/RUN/artifacts/...); nothing else of the runs folder is there.

Run by apptainer_exec.sh just before apptainer starts, so both lists are the ones of that moment
(runs folders first used after the launch was prepared are included):
  run_views.py RUN_DIR REPO (artifacts|empty FOLDER REL)...
prints the apptainer arguments, one per line (--bind, then its spec). Besides the folders given,
it hides the ones the launcher recorded under ~/.agentrun (runs-folders: runs folders used from
elsewhere in the repository; hold-folders.txt: hold-job folders, shown empty) and ~/.agentrun
itself (hold keys, launch digests), when they lie inside REPO. A folder that is gone is left out;
"empty" hides a folder with nothing shown. Folders inside one already listed are left out.
Standard library only; runs on the compute node too, so it parses and runs on Python 3.7+.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

VIEWS = ".runs-view"
UNSAFE = (",", ":", "\n")  # apptainer reads , and : in a bind as separators


def fresh_views(run: Path) -> Path:
    """RUN/.runs-view, emptied: it is made before the container starts, so nothing in it is the agent's."""
    views = run / VIEWS
    if views.is_symlink() or views.is_file():
        views.unlink()
    elif views.is_dir():
        shutil.rmtree(views)
    views.mkdir(mode=0o755)
    return views


def runs_in(folder: Path) -> list:
    """(name, artifacts folder) of each run in a runs folder; dot folders (.sessions, .hold) and links are left out."""
    found = []
    try:
        entries = sorted(os.scandir(folder), key=lambda entry: entry.name)
    except OSError:
        return found
    for entry in entries:
        if entry.name.startswith(".") or any(mark in entry.name for mark in UNSAFE):
            continue
        if not entry.is_dir(follow_symlinks=False):
            continue
        artifacts = Path(entry.path) / "artifacts"
        if artifacts.is_dir() and not artifacts.is_symlink():
            found.append((entry.name, artifacts))
    return found


def arguments(run: Path, requests: list) -> list:
    views = fresh_views(run)
    args = []
    for index, (mode, folder, rel) in enumerate(requests):
        folder = Path(folder)
        # A folder missing here is not under /workspace either (the paths are the ones the
        # repository is bound from, resolved on this node; see main()), so there is nothing to hide.
        if not folder.is_dir() or folder.is_symlink():
            continue
        if any(mark in str(folder) + rel for mark in UNSAFE) or rel.startswith("/") or ".." in Path(rel).parts:
            raise ValueError(f"隠せない場所です: {folder}")
        view = views / str(index)
        view.mkdir(mode=0o755)
        target = "/workspace/" + rel
        args += ["--bind", f"{view}:{target}:ro"]
        if mode != "artifacts":
            continue
        for name, artifacts in runs_in(folder):
            (view / name / "artifacts").mkdir(parents=True, mode=0o755)
            args += ["--bind", f"{artifacts}:{target}/{name}/artifacts:ro"]
    return args


def recorded(repo: Path, given: list, home: Path | None = None) -> list:
    """The given requests, then the recorded folders inside the repository (see the module text)."""
    home = home or Path.home()
    agentrun = home / ".agentrun"
    candidates = list(given)
    for name, mode in (("runs-folders", "artifacts"), ("hold-folders.txt", "empty")):
        try:
            lines = (agentrun / name).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        candidates += [(mode, line.strip(), None) for line in sorted(set(lines)) if line.strip()]
    candidates.append(("empty", str(agentrun), None))
    requests, covered = [], []
    for mode, folder, rel in candidates:
        try:
            real = Path(os.path.realpath(folder))
        except (OSError, ValueError):
            continue
        if real == repo or not str(real).startswith(str(repo) + os.sep):
            continue
        if any(real == done or str(real).startswith(str(done) + os.sep) for done in covered):
            continue
        requests.append((mode, str(real), rel or str(real.relative_to(repo))))
        covered.append(real)
    return requests


def main(argv: list) -> int:
    if len(argv) < 2 or (len(argv) - 2) % 3:
        print("usage: run_views.py RUN_DIR REPO (artifacts|empty FOLDER REL)...", file=sys.stderr)
        return 2
    run = Path(argv[0])
    # REPO is the path /workspace is bound from. Everything is resolved here, on the node where the
    # container starts, from that path and the folders' places in it (REL): the login node may see
    # the same folders under another physical path (an automounter, a link only there), and a
    # folder looked up by the login node's path could be missed while /workspace still shows it.
    repo = Path(os.path.realpath(argv[1]))
    given = [(mode, str(Path(os.path.realpath(repo / rel))), rel)
             for mode, _, rel in (tuple(argv[i:i + 3]) for i in range(2, len(argv), 3))]
    requests = recorded(repo, given)
    if any(mode not in ("artifacts", "empty") for mode, _, _ in requests):
        print("run_views.py: artifacts か empty を指定してください", file=sys.stderr)
        return 2
    for line in arguments(run, requests):
        print(line)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, ValueError) as error:
        print(f"run_views: {error}", file=sys.stderr)
        sys.exit(2)
