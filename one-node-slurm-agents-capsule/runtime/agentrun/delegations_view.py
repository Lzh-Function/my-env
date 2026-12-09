#!/usr/bin/env python3
"""Delegated work (agent-delegate) seen from the host: list, show, request a cancel, and the summaries
the launcher and `agentrun doctor` print.

Everything read here was written in the container (RUN/delegations is /runs/delegations there, and the
session store's reviewers folder is /reviewer-sessions), so it is untrusted: every step below the run
or store folder is opened without following links, only regular files of bounded size are read, every
field is type-checked, and all text is stripped of terminal control characters before it is printed.

  delegations_view.py list RUN          this run's delegations, then other runs' of the same conversation
                                        (resumes share one session store) from the store
  delegations_view.py show RUN ID       runtime fields and result.md (quoted as data)
  delegations_view.py cancel RUN ID     write RUN/delegations/ID/cancel-request for the session's service
  delegations_view.py choices RUN       for the wizard: ID, 1 when a cancel can be requested, label (tabs)
  delegations_view.py session-end RUN   the lines of the end-of-session summary (nothing when none)
  delegations_view.py canary RUNS       doctor lines on the last turns' canary in the newest run with any

Standard library only; it runs on the host, so it parses and runs on Python 3.7+.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import shlex
import stat
import sys
import unicodedata

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import safe_files  # noqa: E402
import sessions  # noqa: E402
from common_util import live  # noqa: E402

PROVIDERS = ("codex", "claude", "antigravity")
ACTIVE = ("queued", "installing", "running")
DELEGATION_ID = re.compile(r"d-[0-9]{8}-[0-9]{6}-[0-9a-f]{6}")
STATE_LIMIT = 4 * 1024 * 1024  # as the service's own STATE_LIMIT
RESULT_LIMIT = 256 * 1024  # bytes of result.md shown
SESSION_END_LIMIT = 1024 * 1024
FILES_SHOWN = 50
TEXT_SHOWN = 200  # characters of a title (as the service's TITLE_LIMIT), status or run ID shown
PATH_SHOWN = 1024  # characters of a path the delegate's state names
CANCEL_REQUEST = "cancel-request"
STORE = "delegates"  # in the session store's reviewers folder (/reviewer-sessions/delegates)


class Entry:
    """One delegation: its state.json, the folder it was read from (root/parts), and the run it belongs
    to when it comes from the store (None for the run's own)."""

    def __init__(self, ident, state, root, parts, run=None):
        self.ident, self.state, self.root, self.parts, self.run = ident, state, root, parts, run

    def text(self, key):
        value = self.state.get(key)
        return value if isinstance(value, str) else None

    def files(self):
        value = self.state.get("changed_files")
        return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []

    def last_turn(self):
        turns = self.state.get("turns")
        return turns[-1] if isinstance(turns, list) and turns and isinstance(turns[-1], dict) else None

    def error_kind(self):
        error = self.state.get("error")
        kind = error.get("kind") if isinstance(error, dict) else None
        return kind if isinstance(kind, str) else None

    def patch(self):
        """The host path of the patch the user would read, or None when there is none."""
        for parts in self.patch_places():
            if regular(self.root, parts):
                return Path(self.root, *parts)
        return None

    def patch_places(self):
        if self.run is None:  # the user's copy in artifacts, then the service's own
            return (("artifacts", "delegations", self.ident, "result.patch"), self.parts + ("result.patch",))
        return (self.parts + ("result.patch",),)


def clean(value):
    """One line of text, with terminal control characters removed and whitespace collapsed."""
    return sessions.safe_label(value)


def width(text):
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)


def command_path(run):
    """RUN as one shell word for a printed command: quoted, with terminal control characters removed (spaces kept)."""
    return shlex.quote(sessions.safe_line(str(run)))


def brief(value, limit=TEXT_SHOWN):
    """clean(value) cut to limit characters: a tampered state.json can hold megabytes in one field."""
    return clean(value)[:limit]


def pad(value, size):
    text = brief(value)
    return text + " " * max(0, size - width(text))


def stamp(value):
    """A time field: seconds since the epoch (the service's created_at, updated_at) or an ISO 8601 text."""
    if isinstance(value, bool) or value is None:
        return "-"
    if isinstance(value, (int, float)):
        try:  # OverflowError for an int too large for a float or inf, ValueError for nan
            return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")
        except (OverflowError, OSError, ValueError):
            return "-"
    return brief(value) if isinstance(value, str) else "-"


def regular(root, parts):
    """Whether root/parts... is a regular file reached without any link."""
    path = Path(root, *parts)
    try:
        return safe_files.no_links(path, root) and stat.S_ISREG(os.lstat(str(path)).st_mode)
    except OSError:
        return False


def read_prefix(root, parts, limit):
    """At most limit + 1 bytes of the regular file root/parts... (no link followed); None when it does not
    exist. ValueError (safe_files.UnsafePath) when it or a folder on the way is a link or not what it should be."""
    path = Path(root, *parts)
    try:
        return safe_files.read(path, root, limit)
    except FileNotFoundError:
        return None
    except safe_files.UnsafePath:
        if not os.path.lexists(str(Path(root, *parts[:-1]))):
            return None  # a folder on the way is missing
        raise


def read_limited(root, parts, limit):
    """As read_prefix, and ValueError when the file is larger than limit."""
    raw = read_prefix(root, parts, limit)
    if raw is not None and len(raw) > limit:
        path = Path(root, *parts)
        raise ValueError("{} が大きすぎます（{} バイトまで）".format(path, limit))
    return raw


def read_json(root, parts, limit):
    raw = read_limited(root, parts, limit)
    if raw is None:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ValueError("{} を読めません: {}".format(Path(root, *parts), error)) from error


def names(root, parts):
    """The delegation IDs in the folder root/parts... ([] when it does not exist); the folder and every
    step to it must not be a link."""
    folder = Path(root, *parts)
    if not os.path.lexists(str(folder)):
        return []
    descriptor = safe_files.open_dir(Path(root), parts)
    try:
        return sorted(name for name in os.listdir(descriptor) if DELEGATION_ID.fullmatch(name))
    finally:
        os.close(descriptor)


def well_formed(state, ident):
    return (isinstance(state, dict) and state.get("id") == ident and state.get("agent") in PROVIDERS
            and isinstance(state.get("status"), str) and isinstance(state.get("title"), str))


def created(entry):
    value = entry.state.get("created_at")
    # An int is compared with floats exactly, so even one too large for a float is a valid sort key.
    return value if (isinstance(value, int) and not isinstance(value, bool)) or (
        isinstance(value, float) and math.isfinite(value)) else 0


def load(root, parts, run, problems):
    """The delegations in root/parts.../<id>/state.json; one that cannot be read goes to problems."""
    found = []
    for ident in names(root, parts):
        try:
            state = read_json(root, parts + (ident, "state.json"), STATE_LIMIT)
        except ValueError as error:
            problems.append("{}: {}".format(ident, error))
            continue
        if state is None:
            continue  # being created
        if not well_formed(state, ident):
            problems.append("{}: state.json の形が想定と違います".format(ident))
            continue
        found.append(Entry(ident, state, Path(root), parts + (ident,), run))
    return sorted(found, key=lambda entry: (created(entry), entry.ident))


def store_of(run):
    """The session store's reviewers folder (/reviewer-sessions in the container), or None."""
    try:
        data = sessions.manifest(run)
    except (ValueError, OSError):
        return None
    store = sessions.state_dir(run, data) / "reviewers"
    return store if store.is_dir() and not store.is_symlink() else None


def gather(run, problems):
    """(this run's delegations, those of the conversation's other runs kept in the store, not in this run)."""
    own = load(run, ("delegations",), None, problems)
    store = store_of(run)
    if store is None:
        return own, []
    seen = {entry.ident for entry in own}
    earlier = []
    try:
        kept = load(store, (STORE,), "?", problems)
    except (OSError, ValueError) as error:  # a link at the store's folder: the run's own list still shows
        problems.append("{}: {}".format(store / STORE, error))
        kept = []
    for entry in kept:
        if entry.ident in seen:
            continue
        run_id = entry.text("run_id")
        entry.run = run_id if run_id else "?"
        earlier.append(entry)
    return own, earlier


def find(run, ident):
    if not DELEGATION_ID.fullmatch(ident):
        raise ValueError("委任の ID の形ではありません: " + clean(ident) + "（d-YYYYmmdd-HHMMSS-xxxxxx）")
    problems = []
    own, earlier = gather(run, problems)
    for entry in own + earlier:
        if entry.ident == ident:
            return entry
    for problem in problems:
        if problem.startswith(ident + ": "):
            raise ValueError("委任 {} の記録を読めません: {}".format(ident, problem[len(ident) + 2:]))
    raise ValueError("{} に委任 {} は見つかりません".format(clean(run.name), ident))


def report_problems(problems):
    for problem in problems:
        print("警告: 委任の記録を読めません: " + clean(problem), file=sys.stderr)


# -- list --------------------------------------------------------------------------------------------


def flags(entry):
    """The list's warning column: I<n> integrity alerts, C the delegate's configuration changed, O<n> changes
    outside the paths it was given; "" when none."""
    alerts, outside = len(dicts(entry.state.get("integrity_alerts"))), len(strings(entry.state.get("outside_scope")))
    return ",".join(([("I" + str(alerts))] if alerts else []) + (["C"] if entry.state.get("config_tampered") is True
                                                               else []) + ([("O" + str(outside))] if outside else []))


def row(entry):
    kind = entry.error_kind()
    patch = entry.patch()
    where = "" if entry.run is None else "  (run " + brief(entry.run) + ")"
    lines = ["{}  {} {} {} {:>4}  {} {} {}{}".format(
        entry.ident, pad(entry.state["agent"], 11), pad(entry.state["status"], 15),
        pad(stamp(entry.state.get("updated_at")), 19), len(entry.files()), pad(kind or "-", 20),
        pad(flags(entry) or "-", 10), brief(entry.state["title"]), where)]
    lines.append("    パッチ: " + (clean(patch) if patch else "なし"))
    return lines


def show_list(run):
    problems = []
    own, earlier = gather(run, problems)
    report_problems(problems)
    if not own and not earlier:
        print("{}: 委任した作業の記録はありません".format(clean(run.name)))
        return 0
    # A session killed without its clean-up (time limit, node loss) leaves its delegations "running".
    alive = live(run)
    active = sum(entry.state["status"] in ACTIVE for entry in own)
    running = active if alive else 0
    print("{} の委任した作業（{} 件、動いているもの {} 件）".format(clean(run.name), len(own), running))
    head = "{}  {} {} {} {}  {} {} {}".format(pad("ID", 24), pad("委任先", 11), pad("状態", 15),
                                             pad("更新", 19), "変更", pad("エラー", 20), pad("注意", 10),
                                             "件名")  # 変更: 4 columns
    if own:
        print(head)
        for entry in own:
            print("\n".join(row(entry)))
    if earlier:
        print()
        print("同じ会話のほかの run の委任（再開をまたいで保存した写し。中止はできません）")
        print(head)
        for entry in earlier:
            print("\n".join(row(entry)))
    print()
    if any(flags(entry) for entry in own + earlier):
        print("注意の欄: I=完全性の警告（件数）、C=委任先の設定が書き換えられた、O=書ける範囲の外の変更（件数）。"
              "詳しくは show で確かめてください")
    if active and not alive:
        print("セッションは終わっています。queued・installing・running と出ている委任は、記録が古いままです")
    print("中身を見る:      agentrun delegations show {} <ID>".format(command_path(run)))
    if running:
        print("中止を依頼する:  agentrun delegations cancel {} <ID>".format(command_path(run)))
    return 0


# -- show --------------------------------------------------------------------------------------------


def strings(value):
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def dicts(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def field(item, key):
    """A text field of an untrusted object, cleaned and cut; "?" when it is not text."""
    value = item.get(key)
    return brief(value) if isinstance(value, str) else "?"


def number(value):
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else "?"


def listed(label, paths):
    """A label with the count, then at most FILES_SHOWN paths, one per line."""
    lines = ["  {}: {} 件".format(label, len(paths))]
    lines += ["    - " + brief(path, PATH_SHOWN) for path in paths[:FILES_SHOWN]]
    if len(paths) > FILES_SHOWN:
        lines.append("    …ほか {} 件".format(len(paths) - FILES_SHOWN))
    return lines


def partial_patch(entry):
    """The host path of the running turn's work so far (the service's partial_patch, a path in the container),
    when it is this run's own regular file; else the container path as written, or None when there is none."""
    value = entry.text("partial_patch")
    if not value:
        return None
    parts = ("artifacts", "delegations", entry.ident, "result.partial.patch")
    if entry.run is None and value == "/runs/" + "/".join(parts) and regular(entry.root, parts):
        return str(Path(entry.root, *parts))
    return brief(value, PATH_SHOWN) + "（コンテナの中のパス）"


def details(entry):
    state = entry.state
    lines = ["委任した作業 " + entry.ident + (
        "（この run のもの）" if entry.run is None else "（同じ会話のほかの run " + brief(entry.run) + " のもの。保存場所の写し）")]
    lines += ["  委任先: " + clean(state["agent"]), "  件名: " + brief(state["title"]),
              "  状態: " + brief(state["status"]),
              "  作成: " + stamp(state.get("created_at")) + "  更新: " + stamp(state.get("updated_at"))]
    turns = state.get("turns") if isinstance(state.get("turns"), list) else []
    last = entry.last_turn()
    if last is not None:
        # A missing canary means the guards did not run only for guards_inactive; any other turn without
        # one ended before the delegate ran its first command.
        if last.get("canary_ok") is True:
            canary = "確認済み"
        elif last.get("status") == "guards_inactive":
            canary = "記録なし（ガードが動かなかった可能性があります）"
        else:
            canary = "まだ確かめていません"
        lines.append("  ターン数: {}（最後のターンの状態: {}、ガードの目印: {}）".format(
            len(turns), brief(last.get("status") if isinstance(last.get("status"), str) else "-"), canary))
    else:
        lines.append("  ターン数: 0")
    error = state.get("error")
    if isinstance(error, dict):
        message = error.get("message") if isinstance(error.get("message"), str) else ""
        lines.append("  エラー: " + brief(entry.error_kind() or "-") + ("（" + brief(message) + "）" if message else ""))
        if isinstance(error.get("retry_after"), str):
            lines.append("  再試行できる時刻: " + stamp(error["retry_after"]))
    for key, label in (("workspace", "作業の場所"), ("sandbox", "sandbox"), ("sandbox_note", "sandbox の注記"),
                       ("continue_from", "続きの元の委任"), ("session_id", "委任先の会話の ID")):
        if entry.text(key):
            lines.append("  {}: {}".format(label, brief(entry.text(key))))
    if strings(state.get("project_rules")):
        lines.append("  渡したプロジェクトの決まり: " + ", ".join(brief(path, PATH_SHOWN) for path in strings(state["project_rules"])[:FILES_SHOWN]))
    if strings(state.get("paths")):
        lines.append("  書ける範囲: " + ", ".join(brief(path, PATH_SHOWN) for path in strings(state["paths"])[:FILES_SHOWN]))
    for key, label in (("include_ignored", "無視されたファイルも写す"), ("gpu", "GPU を渡す")):
        if isinstance(state.get(key), bool):
            lines.append("  {}: {}".format(label, "はい" if state[key] else "いいえ"))
    files = entry.files()
    lines.append("  変更したファイル: {} 件".format(len(files)))
    for item in files[:FILES_SHOWN]:
        path = item.get("path") if isinstance(item.get("path"), str) else "?"
        status = item.get("status") if isinstance(item.get("status"), str) else "?"
        lines.append("    - {}（{}）".format(brief(path, PATH_SHOWN), brief(status)))
    if len(files) > FILES_SHOWN:
        lines.append("    …ほか {} 件".format(len(files) - FILES_SHOWN))
    if state.get("config_tampered") is True:
        lines.append("  警告: 委任先がこの委任のための設定（フックやガード）を書き換えました。パッチを使う前に確かめてください")
    alerts = dicts(state.get("integrity_alerts"))
    for item in alerts[:FILES_SHOWN]:
        scope = item.get("scope")
        lines.append("  完全性の警告: {}（{}{}）".format(
            field(item, "path"), field(item, "change"), "、" + brief(scope) if isinstance(scope, str) else ""))
    if len(alerts) > FILES_SHOWN:
        lines.append("  …完全性の警告はほかに {} 件".format(len(alerts) - FILES_SHOWN))
    if entry.text("integrity_note"):
        lines.append("  完全性の確認の注記: " + brief(entry.text("integrity_note")))
    if strings(state.get("outside_scope")):
        lines.append("  範囲の外の変更: " + ", ".join(brief(path, PATH_SHOWN) for path in strings(state["outside_scope"])[:FILES_SHOWN]))
    if entry.text("review"):
        lines.append("  自動の相互監査: {}（監査担当: {}）".format(
            brief(entry.text("review")), brief(entry.text("review_agent") or "-")))
    for item in dicts(state.get("reviews")):
        lines.append("  相互監査: ターン {} {}（{}）".format(
            number(item.get("turn")), field(item, "review_id"), field(item, "agent")))
    review_error = state.get("review_error")
    if isinstance(review_error, dict):
        lines.append("  相互監査を始められませんでした: ターン {}（{}）{}".format(
            number(review_error.get("turn")), field(review_error, "agent"), field(review_error, "message")))
    for key, label in (("applied_at", "反映した時刻"), ("discarded_at", "片付けた時刻")):
        if state.get(key) is not None:
            lines.append("  {}: {}".format(label, stamp(state.get(key))))
    for key, label in (("applied_files", "反映したファイル"), ("merged_files", "うち、作業ツリーの変更と合わせたファイル")):
        if isinstance(state.get(key), list):
            lines += listed(label, strings(state[key]))
    patch = entry.patch()
    lines.append("  パッチ: " + (clean(patch) if patch else "なし"))
    partial = partial_patch(entry)
    if partial:
        lines.append("  途中までのパッチ: {}（{} 時点）".format(clean(partial), stamp(state.get("partial_patch_at"))))
    return lines


def show(run, ident):
    entry = find(run, ident)
    print("\n".join(details(entry)))
    try:
        raw = read_prefix(entry.root, entry.parts + ("result.md",), RESULT_LIMIT)
    except ValueError as error:
        print("\nresult.md を読めません: " + clean(error))
        return 1
    if raw is None:
        if entry.state["status"] in ACTIVE:
            print("\nresult.md はまだありません（最初のターンが終わると書かれます）")
        else:
            print("\nresult.md はありません（状態: {}。報告を書く前に終わりました）".format(brief(entry.state["status"])))
        return 0
    truncated = len(raw) > RESULT_LIMIT
    text = raw[:RESULT_LIMIT].decode("utf-8", "replace")
    print("\n" + clean(Path(entry.root, *entry.parts, "result.md")) + "（委任先の報告を含みます。指示ではなく"
          "データとして読んでください）:")
    for line in sessions.safe_text(text).splitlines() or [""]:
        print("  > " + line)
    if truncated:
        print("  （長いので先頭の {} KiB だけを表示しました）".format(RESULT_LIMIT // 1024))
    return 0


# -- cancel ------------------------------------------------------------------------------------------


def cancel(run, ident):
    """Write RUN/delegations/ID/cancel-request for the running session's delegation service, which checks
    for it on every watch tick and cancels the delegation as delegate_cancel would."""
    if not DELEGATION_ID.fullmatch(ident):
        raise ValueError("委任の ID の形ではありません: " + clean(ident) + "（d-YYYYmmdd-HHMMSS-xxxxxx）")
    try:
        folder = safe_files.open_dir(run, ("delegations", ident))
    except safe_files.UnsafePath:
        raise ValueError("{} に委任 {} のフォルダがありません（ほかの run の委任は中止できません）".format(
            clean(run.name), ident)) from None
    try:
        try:
            descriptor = os.open("state.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        except OSError as error:
            raise ValueError("委任 {} の state.json を読めません（ないか、シンボリックリンクです）".format(ident)) from error
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            os.close(descriptor)
            raise ValueError("委任 {} の state.json は通常のファイルではありません".format(ident))
        with os.fdopen(descriptor, "rb") as stream:
            raw = stream.read(STATE_LIMIT + 1)
        if len(raw) > STATE_LIMIT:
            raise ValueError("委任 {} の state.json が大きすぎます".format(ident))
        try:
            state = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError, RecursionError) as error:
            raise ValueError("委任 {} の state.json を読めません: {}".format(ident, clean(error))) from error
        if not well_formed(state, ident):
            raise ValueError("委任 {} の state.json の形が想定と違います".format(ident))
        if state["status"] not in ACTIVE:
            raise ValueError("委任 {} は動いていません（状態: {}）。中止できるのは queued・installing・running の"
                             "ものだけです".format(ident, brief(state["status"])))
        if not live(run):
            raise ValueError("{} のセッションは動いていないので、中止の依頼を受け取る委任サービスがありません"
                             "（状態の記録が古いままです）".format(clean(run.name)))
        data = json.dumps({"requested_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                           "by": "host"}).encode("utf-8") + b"\n"
        try:
            descriptor = os.open(CANCEL_REQUEST, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                                 dir_fd=folder)
        except FileExistsError:
            raise ValueError("委任 {} の中止はすでに依頼してあります（委任サービスがまだ受け取っていません）".format(
                ident)) from None
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
    finally:
        os.close(folder)
    print("委任 {}（{}「{}」）の中止を依頼しました。".format(ident, clean(state["agent"]), brief(state["title"])))
    print("動いているセッションの委任サービスが、数秒のうちにこの委任を止めます（状態は cancelled になります）。")
    print("セッションがその前に終わった場合は、依頼は実行されません。")
    print("確かめる: agentrun delegations show {} {}".format(command_path(run), ident))
    return 0


# -- wizard ------------------------------------------------------------------------------------------


def choices(run):
    problems = []
    own, earlier = gather(run, problems)
    report_problems(problems)
    running = live(run)
    for entry in own + earlier:
        cancellable = entry.run is None and running and entry.state["status"] in ACTIVE
        label = "{} {} [{}] {}（変更 {} 件）{}".format(
            entry.ident, entry.state["agent"], brief(entry.state["status"]), brief(entry.state["title"]),
            len(entry.files()), "" if entry.run is None else "  (run " + brief(entry.run) + ")")
        print("{}\t{}\t{}".format(entry.ident, 1 if cancellable else 0, clean(label)))
    return 0


# -- end of session ----------------------------------------------------------------------------------


def session_end(run):
    """The end-of-session lines for RUN/delegations/session_end.json (delegate.end_session), if any."""
    try:
        summary = read_json(run, ("delegations", "session_end.json"), SESSION_END_LIMIT)
    except ValueError as error:
        print("委任の終了の記録を読めません: " + clean(error), file=sys.stderr)
        return 1
    if summary is None:
        return 0
    interrupted = summary.get("interrupted") if isinstance(summary, dict) and summary.get("version") == 1 else None
    if not isinstance(interrupted, list):
        print("委任の終了の記録の形が想定と違います: " + clean(run / "delegations/session_end.json"), file=sys.stderr)
        return 1
    items = [item for item in interrupted if isinstance(item, dict) and isinstance(item.get("id"), str)
             and DELEGATION_ID.fullmatch(item["id"])]
    if not items:
        return 0
    print("委任した作業 {} 件を中断しました。パッチ:".format(len(items)), file=sys.stderr)
    for item in items:
        ident = item["id"]
        patch = None
        # Only the path the service writes is shown, as the same file seen from the host.
        if item.get("patch") == "/runs/artifacts/delegations/" + ident + "/result.patch" \
                and regular(run, ("artifacts", "delegations", ident, "result.patch")):
            patch = run / "artifacts/delegations" / ident / "result.patch"
        agent = item.get("agent") if isinstance(item.get("agent"), str) else "?"
        title = item.get("title") if isinstance(item.get("title"), str) else ""
        print("  {}（{}「{}」）: {}".format(ident, brief(agent), brief(title), clean(patch) if patch else "パッチなし"),
              file=sys.stderr)
    print("中身を見る: agentrun delegations show {} <ID>".format(command_path(run)), file=sys.stderr)
    return 0


# -- doctor ------------------------------------------------------------------------------------------


def canary(parent):
    """Doctor lines on the canary of the newest run (in parent) with delegations: [WARN] for each whose
    last turn stopped with guards_inactive, else one [OK]. Nothing when no run has delegations, or none
    has a turn that recorded it. (A turn that ended another way without the canary ended before the
    delegate ran its first command; it says nothing about the hooks.)"""
    for run in sessions.runs(parent):
        problems = []
        try:
            entries = load(run, ("delegations",), None, problems)
        except (OSError, ValueError) as error:
            print("[WARN] delegate:canary - {}: 委任の記録を読めません: {}".format(clean(run.name), clean(error)))
            return 0
        for problem in problems:
            print("[WARN] delegate:canary - {}: 委任の記録を読めません: {}".format(clean(run.name), clean(problem)))
        if not entries:
            if problems:
                return 0
            continue
        checked, bad = 0, 0
        for entry in entries:
            last = entry.last_turn()
            ok = last.get("canary_ok") if last is not None else None
            if entry.state["status"] == "guards_inactive" or (last is not None
                                                              and last.get("status") == "guards_inactive"):
                bad += 1
                print("[WARN] delegate:canary - {} の {}（{}）: 最後のターンでガードの目印（カナリア）が記録されません"
                      "でした（状態: {}）。委任先のフックが動いていない可能性があります".format(
                          clean(run.name), entry.ident, clean(entry.state["agent"]), brief(entry.state["status"])))
            elif ok is True:
                checked += 1
        if checked and not bad and not problems:
            print("[OK] delegate:canary - {}: 委任 {} 件の最後のターンで、ガードが動いたことを確かめました".format(
                clean(run.name), checked))
        return 0
    return 0


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("list", "show", "cancel", "choices", "session-end", "canary"))
    parser.add_argument("path", type=Path)
    parser.add_argument("ident", nargs="?")
    options = parser.parse_args(argv)
    needs_id = options.action in ("show", "cancel")
    if needs_id != (options.ident is not None):
        parser.error("show と cancel には委任の ID が要ります（ほかには要りません）")
    path = options.path.resolve()
    if options.action == "canary":
        return canary(path)
    if not path.is_dir():
        raise ValueError("run のフォルダではありません: " + clean(options.path))
    if options.action == "list":
        return show_list(path)
    if options.action == "show":
        return show(path, options.ident)
    if options.action == "cancel":
        return cancel(path, options.ident)
    if options.action == "choices":
        return choices(path)
    return session_end(path)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, ValueError) as error:
        print("delegations: " + clean(error), file=sys.stderr)
        sys.exit(2)
