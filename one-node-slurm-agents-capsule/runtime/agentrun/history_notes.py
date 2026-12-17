"""Write archived conversations as Obsidian notes (`history export-md`) and keep the machine name
saved with `history host` that the notes carry.

history_index.py stays the command; it imports this module when it exports, renames or sets the
host name. Only the export folder, its state file and the history folder's config.json are written.
"""

import json
import os
import re
from pathlib import Path

import safe_files
from history_export import history_root
from history_index import RUN_TIME, history_json, first_request, load_titles, log_lines, one_line
from obsidian_note import FORMAT, GUIDES, obsidian_body, zone
from sessions import safe_text


# Characters Obsidian (and Windows/macOS sync) cannot keep in a file name or a [[link]].
UNSAFE_NAME = re.compile(r'[\\/:*?"<>|#^\[\]\x00-\x1f]')
EXPORT_STATE = ".agentrun-export.json"
ARCHIVE_HEADER = re.compile(r"# Conversation archive\n\n(`{3,})json\n.*?\n\1\n", re.DOTALL)


def note_name(run_id, label, begin=None):
    stamp = RUN_TIME.match(run_id)
    prefix = f"{begin:%Y-%m-%d %H%M}" if begin else "{}-{}-{} {}{}".format(*stamp.groups()[:5]) if stamp else run_id
    label = " ".join(UNSAFE_NAME.sub(" ", safe_text(label)).split()).strip(" .")
    if len(label) > 60:
        label = label[:59].rstrip() + "…"
    return f"{prefix} {label}".strip()


def iso_time(run_id):
    stamp = RUN_TIME.match(run_id)
    return "{}-{}-{}T{}:{}:{}".format(*stamp.groups()) if stamp else None


# Notes carry the machine name saved with `history host set`, and nothing when none is saved: the
# login node's own host name is not a name the Vault knows.
CONFIG = "config.json"
PLAIN_TAG = re.compile(r"[A-Za-z0-9_./-]+")


def load_config():
    return history_json(CONFIG)


def saved_host():
    value = load_config().get("host")
    return " ".join(value.split()) if isinstance(value, str) else ""


def host_command(words):
    config = load_config()
    if not words:
        name = saved_host()
        print(name if name else "名前は登録されていません（ノートに host は書きません）。")
        return
    if words == ["get"]:  # for the wizard: the bare name, or nothing
        print(saved_host())
        return
    if words[0] == "set" and len(words) == 2 and " ".join(words[1].split()):
        config["host"] = " ".join(words[1].split())
        message = (f"このマシンの名前を {config['host']} にしました（書き出すノートの host と host/{config['host']} のタグ）。\n"
                   "次に export-md を実行すると、書き出し済みのノートにも入ります。")
    elif words == ["unset"]:
        if config.pop("host", None) is None:
            print("名前は登録されていません。")
            return
        message = "登録した名前を消しました。ノートには host を書きません。"
    else:
        raise ValueError("使い方: agentrun history host [set NAME | unset]")
    root = history_root()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_private(root / CONFIG, json.dumps(config, ensure_ascii=False, indent=1, sort_keys=True) + "\n")
    print(message)


def frontmatter(conversation, label, host=""):
    first, latest = conversation.first, conversation.latest
    fields = {
        "date": f"{conversation.begin:%Y-%m-%dT%H:%M:%S}" if conversation.begin else iso_time(first["run_id"]),
        "last_active": conversation.last_active.strftime("%Y-%m-%dT%H:%M:%S") if conversation.last_active else None,
        "agent": latest["agent"], "host": host or None, "mode": conversation.metadata.get("mode"), "repo": latest["repo"],
        "role": "orchestrator" if conversation.orchestrator else None,
        "plan_count": len({p["plan_id"] for p in conversation.records["plans"]}),
        "title": label, "run_id": first["run_id"],
        "runs": [row["run_id"] for row in conversation.runs] if conversation.resumes else None,
        "resumes": conversation.resumes or None,
        "archive_id": latest["archive_id"], "archived_at": latest["updated_at"],
        # Only in runs split by /clear: which of the run's conversations the note holds.
        "conversation_id": conversation.part[1] if conversation.part else None,
    }
    # JSON values are valid YAML flow scalars and sequences, so any text is safe here.
    lines = [f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in fields.items() if value]
    tags = ["agentrun"] + ([f"host/{host}"] if host else [])
    tags = ", ".join(tag if PLAIN_TAG.fullmatch(tag) else json.dumps(tag, ensure_ascii=False) for tag in tags)
    return "---\n" + "\n".join(lines) + f"\ntags: [{tags}]\n---\n"


def write_private(path, text, root=None):
    safe_files.write(path, text, root or path.parent)


FRONTMATTER_FIELD = re.compile(r"^(archive_id|conversation_id):[ \t]*(.*?)[ \t]*$", re.MULTILINE)


def note_identity(path):
    """(archive_id, conversation_id or "") from a note's properties; None for a note this command did not write."""
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            head = stream.read(8192)
    except OSError:
        return None
    if not head.startswith("---\n") or "\n---" not in head[3:]:
        return None
    fields = {}
    for key, value in FRONTMATTER_FIELD.findall(head[4:head.index("\n---", 3)]):
        try:
            value = json.loads(value)  # as written; Obsidian may drop the quotes when it saves properties
        except ValueError:
            value = value.strip("'\"")
        fields[key] = str(value)
    return (fields["archive_id"], fields.get("conversation_id", "")) if fields.get("archive_id") else None


def find_notes(directory):
    """Every note in the export folder, keyed by the archive its properties name.

    Notes renamed or moved inside Obsidian are found here by what they say, not by file name.
    Hidden folders (.obsidian, .trash) are skipped.
    """
    found = {}
    for root, folders, files in os.walk(directory):
        folders[:] = sorted(f for f in folders if not f.startswith("."))
        for file in files:
            if file.endswith(".md") and not file.startswith("."):
                path = Path(root) / file
                if not safe_files.no_links(path, directory) or not path.is_file():
                    continue
                identity = note_identity(path)
                if identity:
                    found.setdefault(identity[0], []).append((identity[1], path.relative_to(directory).as_posix()))
    return found


def ours(file, name):
    """True when the note still has the name export-md gave it (perhaps with a clash suffix)."""
    return Path(file).name == name or bool(re.fullmatch(re.escape(name[:-3]) + r" \(\d+\)\.md", Path(file).name))


def export_markdown(found, directory, hidden=()):
    """Write one Obsidian-friendly note per conversation; touch only notes this command wrote.

    A note renamed or moved inside the export folder is found again by the archive_id in its
    properties (any run of the conversation) and updated where it is, under the name it now has.
    """
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_path = directory / EXPORT_STATE
    state = json.loads(safe_files.read(state_path, directory, single_link=True)) if state_path.is_file() else {}
    if not isinstance(state, dict) or not all(isinstance(v, dict) for v in state.values()):
        raise ValueError("書き出し記録の形式を確認してください")
    for entry in state.values():
        name = entry.get("file")
        if (not isinstance(name, str) or not name.endswith(".md") or Path(name).is_absolute()
                or ".." in Path(name).parts or not safe_files.no_links(directory / name, directory)):
            raise ValueError("書き出し記録のノート名を確認してください")
    scanned = None
    host = saved_host()

    def locate(conversation):
        nonlocal scanned
        if scanned is None:
            scanned = find_notes(directory)
        idents = [conversation.key, *(row["archive_id"] for row in reversed(conversation.runs))]
        # In a run split by /clear, conversation_id tells its notes apart; a note without one was
        # written before the split and belongs to the first conversation.
        wanted = {conversation.part[1]} if conversation.part else {""}
        if not conversation.part or conversation.part[0] == 1:
            wanted.add("")
        matches = list(dict.fromkeys(file for ident in idents for part, file in scanned.get(ident, [])
                                     if part in wanted))
        if len(matches) > 1:
            # Several copies (a duplicated note): keep updating the one edited last.
            matches.sort(key=lambda file: (directory / file).stat().st_mtime, reverse=True)
            print(safe_text(f"同じ会話のノートが {len(matches)} 件あります。最後に変更した {matches[0]} を更新します"
                            f"（ほか: {', '.join(matches[1:])}）"))
        return matches[0] if matches else None

    # Earlier exports wrote one note per resumed run; those notes now belong to their conversation.
    merged = 0
    for conversation in found:
        if conversation.part and conversation.part[0] > 1:
            continue  # its runs' archive IDs belong to the first conversation of the run
        for row in conversation.runs:
            entry = state.get(row["archive_id"]) if row["archive_id"] != conversation.key else None
            if entry:
                (directory / entry["file"]).unlink(missing_ok=True)
                del state[row["archive_id"]]
                merged += 1
    # Notes this command wrote earlier for conversations that turned out to be empty starts.
    dropped = 0
    for conversation in hidden:
        later = conversation.part and conversation.part[0] > 1  # its runs' IDs name the first conversation
        for ident in {conversation.key} if later else {conversation.key, *(row["archive_id"] for row in conversation.runs)}:
            entry = state.pop(ident, None)
            if entry and not entry.get("renamed"):
                (directory / entry["file"]).unlink(missing_ok=True)
                dropped += 1
    titles = load_titles()
    taken = {entry["file"] for entry in state.values()}
    counts = {"new": 0, "updated": 0, "same": 0}
    followed = 0
    tz = zone()
    for conversation in reversed(found):
        latest = conversation.latest
        label = conversation.label(titles) or one_line(first_request(latest["markdown"]), 60) or latest["agent"]
        name = note_name(conversation.first["run_id"], label, conversation.begin) + ".md"
        previous = state.get(conversation.key)
        if not previous or not (directory / previous["file"]).is_file():
            # Renamed or moved in Obsidian, or the state file was lost: match by content.
            located = locate(conversation)
            if located:
                if located != (previous["file"] if previous else name):
                    followed += 1
                if previous:
                    taken.discard(previous["file"])
                # Without an earlier record (no updated_at) the note is rewritten once to be sure.
                previous = {**(previous or {}), "file": located, "renamed": not ours(located, name)}
                taken.add(located)
        version = {"updated_at": latest["updated_at"], "source": latest["archive_id"], "format": FORMAT,
                   "host": host or None}
        if conversation.resumes:
            version["previous_updates"] = [row["updated_at"] for row in conversation.runs[:-1]]
        if previous and previous.get("renamed"):
            name = previous["file"]  # the name the user gave it stays
        else:
            folder = Path(previous["file"]).parent if previous else Path(".")
            name = (folder / name).as_posix()
            if previous and ours(previous["file"], Path(name).name) and Path(previous["file"]).parent == folder:
                name = previous["file"]  # keeps the suffix it got for a name clash earlier
        if previous and previous["file"] == name and all(previous.get(k) == v for k, v in version.items()) \
                and (directory / name).is_file():
            counts["same"] += 1
            state[conversation.key] = previous
            continue
        if not previous or previous["file"] != name:
            # Never overwrite a note this command did not write (the user's own, or another run's).
            stem, number = name[:-3], 2
            while name in taken or ((directory / name).exists() and not (previous and previous["file"] == name)):
                name, number = f"{stem} ({number}).md", number + 1
        header = ARCHIVE_HEADER.match(latest["markdown"])
        if not header:
            raise ValueError(f"unexpected archive layout: {latest['archive_id']}")
        tasks = conversation.tasks if conversation.orchestrator else None
        report_archive = latest["archive_id"] if conversation.metadata.get("orchestration_format") else None
        body = obsidian_body(latest["markdown"][header.end():], tz, tasks, conversation.records, report_archive)
        write_private(directory / name, frontmatter(conversation, label, host)
                      + "\n" + with_session_log(body, conversation), directory)
        if previous and previous["file"] != name:
            (directory / previous["file"]).unlink(missing_ok=True)  # the title changed
            taken.discard(previous["file"])
        taken.add(name)
        state[conversation.key] = {"file": name, **version}
        if previous and previous.get("renamed"):
            state[conversation.key]["renamed"] = True
        counts["updated" if previous else "new"] += 1
    write_private(state_path, json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True) + "\n")
    note = f"、resume 前の重複ノートを {merged} 件まとめました" if merged else ""
    note += f"、依頼のない会話のノートを {dropped} 件削除しました" if dropped else ""
    if followed:
        note += f"、名前か場所が変わったノート {followed} 件を見つけました（今後もその名前と場所のまま更新します）"
    print(f"書き出しました: 新規 {counts['new']} 件、更新 {counts['updated']} 件、変更なし {counts['same']} 件{note} → {directory}")


def with_session_log(body, conversation):
    """The note body with the agent's session log as its first section, right after the guide comment."""
    if not conversation.session_log:
        return body
    lines = log_lines(conversation.session_log)
    section = "## セッションログ\n\n" + "\n".join(" ".join(line.split()) for line in lines)
    for guide in GUIDES:
        if body.startswith(guide + "\n\n"):
            return guide + "\n\n" + section + "\n\n" + body[len(guide) + 2:]
    return section + "\n\n" + body
