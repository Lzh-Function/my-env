#!/usr/bin/env python3
"""Names people give their sessions (`--name` of agentrun assist, overseer and resume).

A name is kept on the host, in ~/.agentrun/run-names.json ({run folder (resolved): record}),
never in the run folder (its container can write there). It shows in the session's tmux tab
(tmux_windows.window_label), in agentrun ps, and as the conversation's title in the history
(the same titles.json that `agentrun history rename` writes).

A resumed run takes the name of the run it resumes unless the resume gives one: hold resume and
resume-all windows thus keep their names. `--name ''` on a resume takes the name away.

A run folder whose session wrote artifacts/run_title.txt is renamed at the end of the session
(<run ID>_<title>); its name is still found under the folder it had at launch (lookup).

Runs on the login host: Python 3.7 compatible.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import time
import unicodedata
from pathlib import Path

import safe_files

LIMIT = 60
STORE = "run-names.json"
VERSION = 1


def clean(text):
    """TEXT as a name: whitespace collapsed to single spaces, control characters dropped. Raises
    ValueError when it is longer than LIMIT characters ("" means no name)."""
    kept = []
    for char in str(text):
        if char.isspace():
            kept.append(" ")
        elif not unicodedata.category(char).startswith("C"):
            kept.append(char)
    name = " ".join("".join(kept).split())
    if len(name) > LIMIT:
        raise ValueError(f"セッションの名前は {LIMIT} 文字までにしてください（今は {len(name)} 文字）")
    return name


def root():
    return Path.home() / ".agentrun"


def key_of(run):
    return os.path.realpath(str(run))


def load():
    """{run folder: record}; {} when nothing was saved or the file cannot be read."""
    try:
        data = json.loads(safe_files.read_text(root() / STORE, root(), 4 * 1024 * 1024))
    except (OSError, ValueError, UnicodeError, RecursionError):
        return {}
    runs = data.get("runs") if isinstance(data, dict) else None
    if not isinstance(runs, dict):
        return {}
    return {key: value for key, value in runs.items()
            if isinstance(key, str) and isinstance(value, dict) and isinstance(value.get("name"), str)}


def lookup(runs, run):
    """(key, record) of RUN in RUNS, or (None, {}). A run folder renamed at the session's end
    (<run ID>_<title>, see the launcher's finish code) is found under the key it had at launch:
    that folder is gone, it sits in the same runs folder, its name starts with "<that name>_", and
    the run's session.json gives that name as its run ID (read-only for the container since v1.0.1;
    a name only labels tabs and lists)."""
    key = key_of(run)
    if key in runs:
        return key, runs[key]
    parent, base = os.path.split(key)
    candidates = [other for other in runs
                  if os.path.dirname(other) == parent and base.startswith(os.path.basename(other) + "_")
                  and not os.path.lexists(other)]
    if not candidates:
        return None, {}
    try:
        import sessions
        run_id = sessions.manifest(Path(key)).get("run_id")
    except (OSError, ValueError, AttributeError):
        return None, {}
    for other in candidates:
        if os.path.basename(other) == run_id:
            return other, runs[other]
    return None, {}


def get(run):
    """The name of RUN, or ""."""
    return lookup(load(), run)[1].get("name", "")


@contextlib.contextmanager
def locked():
    """Held while the store is read and written again (two launches at once keep both names)."""
    import fcntl
    folder = root()
    folder.mkdir(exist_ok=True, mode=0o700)
    descriptor = os.open(str(folder / "run-names.lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def save(runs):
    text = json.dumps({"version": VERSION, "runs": runs}, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    safe_files.write(root() / STORE, text, root(), mode=0o600)


def resumed_part(parent, session_key, source_id):
    """(history key, ID) of the conversation a resume of the run SOURCE_ID continues, when /clear
    split that run's conversation into parts in the history (history_index.Conversation.split):
    the last part SOURCE_ID added to, which holds the native session the resume continues. None
    when the history has no such split (the first part's key is then the right one)."""
    import sqlite3
    try:
        import history_index
        from history_export import chronological
        db = history_index.connect()
        if db is None:
            return None
        try:
            db.row_factory = sqlite3.Row
            rows = [dict(row, markdown=chronological(row["markdown"])) for row in db.execute(
                "SELECT archive_id, run_id, run_parent, agent, repo, session_key, markdown_path, metadata_json, "
                "markdown, updated_at FROM conversations WHERE run_parent = ? AND session_key = ?",
                (str(Path(parent).resolve()), session_key))]
        finally:
            db.close()
        if not rows:
            return None
        parts = [part for part in history_index.Conversation(rows).split()
                 if part.part and any(row["run_id"] == source_id for row in part.runs)]
    except (ImportError, SyntaxError, sqlite3.Error, OSError, ValueError, KeyError, TypeError):
        return None
    if not parts:
        return None
    chosen = max(parts, key=lambda part: part.part[0])
    return chosen.key, chosen.ident


def conversation_of(run, source=None):
    """(history key, ID) of the conversation RUN belongs to, as `agentrun history` forms it
    (history_index.Conversation.key and ident): read right after the launcher wrote session.json,
    before the session's container started. A run that resumes SOURCE continues the part of the
    conversation SOURCE ended in (after /clear: "<key>~<conversation ID>"). None when the run has
    no usable session record."""
    import sessions
    from history_export import archive_key
    try:
        data = sessions.manifest(Path(run))
        found = (archive_key(Path(run).parent, data["session_key"]), data["session_key"])
        if source:
            source_id = sessions.manifest(Path(source)).get("run_id")
            if isinstance(source_id, str):
                found = resumed_part(Path(run).parent, data["session_key"], source_id) or found
        return found
    except (OSError, ValueError, KeyError):
        return None


def set_title(conversation, name, old=""):
    """Write NAME as the conversation's title in the history (as `agentrun history rename` does).
    An empty NAME removes the title only when it is OLD (a name this file gave), so a title the
    person chose with history rename stays."""
    import history_index
    from history_export import history_root
    from history_notes import write_private
    key, ident = conversation
    titles = history_index.load_titles()
    if name:
        titles[key] = {"title": name, "run_id": ident, "renamed_at": time.time()}
    elif old and titles.get(key, {}).get("title") == old:
        titles.pop(key, None)
    else:
        return
    folder = history_root()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_private(folder / history_index.TITLES,
                  json.dumps(titles, ensure_ascii=False, indent=1, sort_keys=True) + "\n")


def assign(run, name=None, source=None):
    """Give RUN its name: NAME when given ("" = none), else the name of SOURCE (the run it resumes).
    A NAME given here also becomes the conversation's history title. Returns the name."""
    with locked():
        runs = load()
        source_key, source_record = lookup(runs, source) if source else (None, {})
        before = source_record.get("name", "")
        if name is None:
            if not before:
                return ""
            record = dict(source_record)
            record.update(at=time.time(), inherited_from=source_key)
            runs[key_of(run)] = record
            save(runs)
            return before
        if name:
            runs[key_of(run)] = {"name": name, "at": time.time()}
        else:
            runs.pop(key_of(run), None)
        save(runs)
    conversation = conversation_of(run, source)
    if conversation is not None and (name or before):
        try:
            set_title(conversation, name, old=before)
        except (OSError, ValueError) as error:
            print(f"警告: 会話の名前を履歴に書けませんでした: {error}", file=sys.stderr)
    return name


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="action")
    sub.required = True
    p = sub.add_parser("clean")
    p.add_argument("text")
    p = sub.add_parser("get")
    p.add_argument("run")
    p = sub.add_parser("set")
    p.add_argument("run")
    p.add_argument("--name", default=None)
    p.add_argument("--from", dest="source", default=None)
    options = parser.parse_args(argv)
    try:
        if options.action == "clean":
            print(clean(options.text))
        elif options.action == "get":
            print(get(options.run))
        else:
            name = None if options.name is None else clean(options.name)
            given = assign(options.run, name, options.source)
            if given:
                print(f"セッションの名前: {given}")
            elif options.name is not None and options.source and get(options.source):
                print("セッションの名前を外しました")
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    except OSError as error:
        print(f"セッションの名前を保存できませんでした: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
