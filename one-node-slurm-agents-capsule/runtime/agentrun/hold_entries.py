#!/usr/bin/env python3
"""The hold job's folder and the entries in it that the dispatcher trusts (used by hold.py).

Every queue/ and members/ entry of a hold job made by v1.0.1 or later carries an HMAC made on the
login host with the hold job's own key (~/.agentrun/hold-keys/); entry_run() is the check the
dispatcher and hold resume apply to each one. Also here: where hold folders are made and noted
(~/.agentrun/hold-folders.txt), the safe short-file read, and the sessions notes the dispatcher
writes (sessions.json, sessions_at_end.json).

Runs on the compute node (the dispatcher) as well as on the login host: Python 3.7 and the
standard library only, besides safe_files. hold.py re-exports every name, so hold.<name> keeps
working.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
from pathlib import Path

import safe_files


def hold_base():
    configured = os.environ.get("AGENTRUN_HOLD_DIR")
    # The folder must be visible from the compute node; run folders already are.
    return Path(configured).expanduser() if configured else Path.cwd() / ".agent-runs" / ".hold"


# ---------------------------------------------------------------------------
# Signed entries: the login host's agentrun is the only writer the hold job trusts
# ---------------------------------------------------------------------------

KEY_ENV = "AGENTRUN_HOLD_KEY"  # the hold job's key, in the dispatcher's environment only
ENTRY_LIMIT = 64 * 1024
# What the dispatcher runs outside the container: their contents are signed with the queue entry.
SIGNED_FILES = ("submit.sbatch", "apptainer_exec.sh")
KEY_FORM = re.compile(r"[0-9a-f]{64}")
DIGEST_FORM = re.compile(r"[0-9a-f]{64}")
# submit.sbatch's SHA-256 as the launcher recorded it when it wrote the file (optional; checked by enqueue).
SUBMIT_DIGEST_ENV = "AGENTRUN_SUBMIT_SHA256"


def private_dir(*names):
    """A folder under ~/.agentrun that only this user can open (and no container sees)."""
    path = Path.home() / ".agentrun"
    for name in names:
        path = path / name
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def digest(folder):
    return hashlib.sha256(os.path.realpath(str(folder)).encode()).hexdigest()[:32]


def key_path(folder):
    return Path.home() / ".agentrun/hold-keys" / f"{digest(folder)}.key"


def make_key(folder):
    key = secrets.token_hex(32)
    directory = private_dir("hold-keys")
    safe_files.write(directory / key_path(folder).name, key + "\n", directory)
    return key


def folder_key(folder):
    """The hold job's key; None for a hold job made before entries were signed."""
    try:
        value = key_path(folder).read_text().strip()
    except OSError:
        return None
    return value if KEY_FORM.fullmatch(value) else None


# members_of(), note_end() and stranded() look the key up from the folder unless one is given.
LOOKUP = object()


def key_for(folder, key):
    """KEY, or the folder's own key when it is LOOKUP."""
    return folder_key(folder) if key is LOOKUP else key


def mac(key, kind, fields):
    message = json.dumps({"kind": kind, **fields}, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hmac.new(bytes.fromhex(key), message.encode(), hashlib.sha256).hexdigest()


def signed_entry(key, kind, run, **fields):
    entry = {"run": str(run), "nonce": secrets.token_hex(16), **fields}
    entry["mac"] = mac(key, kind, entry)
    return entry


def entry_run(entry, key, kind):
    """The run an entry names; ValueError unless it is signed with the key (key None: the old, unsigned form)."""
    if not isinstance(entry, dict) or not isinstance(entry.get("run"), str) or not entry["run"].startswith("/"):
        raise ValueError("run のパスがありません")
    if "\n" in entry["run"] or "\0" in entry["run"]:
        raise ValueError("run のパスに使えない文字があります")
    if key is not None:
        fields = {name: value for name, value in entry.items() if name != "mac"}
        claimed = entry.get("mac")
        if not isinstance(claimed, str) or not hmac.compare_digest(claimed, mac(key, kind, fields)):
            raise ValueError("ログインノードの agentrun が書いたものではありません（署名が合いません）")
    return Path(entry["run"])


def read_entry(path):
    """A queue, started or members entry (JSON; an old members entry is the run's path as text)."""
    raw = safe_files.read(path, path.parent, ENTRY_LIMIT)
    if len(raw) > ENTRY_LIMIT:
        raise ValueError("大きすぎます")
    text = raw.decode("utf-8")
    try:
        return json.loads(text)
    except ValueError:
        return {"run": text.strip()}


def run_files(run):
    """sha256 of the scripts the dispatcher would run, for those the run has."""
    found = {}
    for name in SIGNED_FILES:
        try:
            found[name] = hashlib.sha256(safe_files.read(run / name, run)).hexdigest()
        except FileNotFoundError:
            continue
    return found


def entry_name(run):
    """queue/ and members/ name: the run's name and its path, so runs of two projects never meet."""
    run = Path(run)
    return f"{run.name}-{hashlib.sha256(str(run).encode()).hexdigest()[:8]}"


def queue_items(folder, run):
    """Where the run's queue entry is: the current name, and the run's bare name of earlier versions."""
    queue = Path(folder) / "queue"
    return [queue / f"{entry_name(run)}.json", queue / f"{Path(run).name}.json"]


def entries(folder, key):
    """The runs that joined (members/) or were started (started/), whose entries check out."""
    found = []
    for sub, kind, pattern in (("members", "member", "*"), ("started", "queue", "*.json")):
        try:
            paths = sorted((Path(folder) / sub).glob(pattern))
        except OSError:
            continue
        for path in paths:
            if path.name.startswith("."):
                continue
            try:
                found.append(entry_run(read_entry(path), key, kind))
            except (OSError, ValueError, UnicodeError):
                continue
    return found


# ---------------------------------------------------------------------------
# The hold folders agentrun made, short files in run and hold folders, sessions notes
# ---------------------------------------------------------------------------

def known_folders_file():
    return Path.home() / ".agentrun/hold-folders.txt"


def known_folders():
    """The hold folders agentrun made or used, from ~/.agentrun/hold-folders.txt (which no container sees)."""
    try:
        lines = known_folders_file().read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [Path(line.strip()) for line in lines if line.strip()]


def remember_folder(folder):
    """Note a hold job's folder in ~/.agentrun/hold-folders.txt: hold resume finds it there from any
    directory, and the launcher hides it from the sessions whose repository holds it. A folder of a
    hold job made by an earlier version (none were noted before v1.0.0) is noted when it is used."""
    try:
        real = os.path.realpath(str(folder))
        if real in {os.path.realpath(str(path)) for path in known_folders()}:
            return
        known = known_folders_file()
        known.parent.mkdir(parents=True, exist_ok=True)
        with known.open("a", encoding="utf-8") as handle:
            handle.write(f"{real}\n")
    except OSError:
        pass


def read(path):
    """A short file in a run or hold folder; "" when missing, a link, not a regular file, or unreadable.

    A session can write in those folders: its links and FIFOs must not send this anywhere or hang it."""
    path = Path(path)
    try:
        return safe_files.read(path, path.parent, 4096)[:4096].decode("utf-8", "replace").strip()
    except (OSError, ValueError):
        return ""


# Written once, when the job is told to end (SIGTERM: scancel or its time limit): the sessions it
# cuts off. sessions.json keeps the v1.0.0 meaning (the sessions a moment ago, every 30 s).
END_NOTE = "sessions_at_end.json"


def noted(path, folder):
    """The runs a sessions note lists and the note's mtime, or (None, 0.0) without a readable note."""
    try:
        data = json.loads(safe_files.read_text(path, folder, 1024 * 1024))
        listed = {str(Path(p)) for p in data.get("runs") or [] if isinstance(p, str)}
        return listed, path.stat().st_mtime
    except (OSError, ValueError, TypeError, AttributeError, UnicodeError):
        return None, 0.0
