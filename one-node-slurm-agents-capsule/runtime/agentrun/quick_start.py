#!/usr/bin/env python3
"""agentrun quick-start: one command from logging in to working.

It gets everything ready in agentrun's tmux session (`agentrun`):

1. a hold job: a running or waiting one is used (its node allocated first), else one is made
   (partition and time from the options or the saved defaults) and waited for; Ctrl+C while it
   waits asks whether to cancel it;
2. the tmux session `agentrun` (window 0 is a shell), even when `agentrun tmux off`;
3. an overseer session in a window of its own (`agentrun overseer`, by default continuing the latest
   overseer conversation of that agent that can be resumed), unless one already runs;
4. the group chat (when the agent-groupchat extension, the one that adds `agentrun group`, is
   registered): the latest group continued (or a new one), and its chat window linked into
   `agentrun` (`agentrun group resume --or-start --link`), unless a group already runs there;
5. then window 0, where ordinary sessions start (`agentrun assist`, `agentrun wizard`: they go into
   the hold job by default).

Running it again changes nothing that is already there. The overseer and the group need the shared
folder (`agentrun shared set DIR`). Saved defaults live in ~/.agentrun/quick-start.json (--save).

Which windows exist and what they are come from tmux options the host sets (@agentrun_kind,
@agentrun_run, @agentrun_active, set by the overseer window's own script while its launcher runs,
and agent-groupchat's @agentrun_group on a group's session and @agentrun_group_window on its chat
window), never from the run folders, which a session's container can write. The run
folders only choose which overseer conversation to continue; the launcher checks that run itself
as it resumes it.

Login host only; Python 3.7 and the standard library, like hold.py.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import all_sessions
import extensions
import hold
import overseer_shared
import run_names
import safe_files
import sessions
import tmux_windows
from common_util import live

AGENTS = ("claude", "codex", "antigravity")
SETTINGS = "quick-start.json"
DEFAULTS = {"partition": "", "time": "", "overseer": "claude", "group": True, "continue": True}
ACTIVE_OPTION = "@agentrun_active"  # set by the overseer window's script while its launcher runs
GROUP_COMMAND = "group"
GROUP_SESSION_MARK = "@agentrun_group"  # agent-groupchat's mark on a group's own tmux session
GROUP_WINDOW_MARK = "@agentrun_group_window"  # and on its chat window (the same value: which group)
KEYS = ("Ctrl-b n / Ctrl-b p で次・前の窓、Ctrl-b 数字でその番号の窓、Ctrl-b w で窓の一覧、"
        "Ctrl-b d で tmux から抜ける（セッションは動いたまま。戻るのは agentrun attach）")

text = sessions.safe_line


# ---------------------------------------------------------------------------
# Saved defaults
# ---------------------------------------------------------------------------

def settings_path():
    return Path.home() / ".agentrun" / SETTINGS


def clean_settings(value):
    """The saved defaults, each value checked (a wrong one falls back to the built-in default)."""
    found = dict(DEFAULTS)
    if not isinstance(value, dict):
        return found
    partition = value.get("partition")
    if isinstance(partition, str) and hold.PARTITION_FORM.fullmatch(partition):
        found["partition"] = partition
    limit = value.get("time")
    if isinstance(limit, str) and (not limit or hold.TIME_FORM.fullmatch(limit)):
        found["time"] = limit
    if value.get("overseer") in AGENTS + ("none",):
        found["overseer"] = value["overseer"]
    for key in ("group", "continue"):
        if isinstance(value.get(key), bool):
            found[key] = value[key]
    return found


def load_settings():
    try:
        value = json.loads(safe_files.read_text(settings_path(), settings_path().parent, 64 * 1024))
    except (OSError, ValueError, UnicodeError, RecursionError):
        return dict(DEFAULTS)
    return clean_settings(value)


def save_settings(values):
    folder = settings_path().parent
    folder.mkdir(exist_ok=True, mode=0o700)
    safe_files.write(settings_path(), json.dumps(clean_settings(values), ensure_ascii=False, indent=1) + "\n",
                     folder, mode=0o600)
    print(f"quick-start の既定を保存しました: {settings_path()}")


def effective(options):
    """The saved defaults with the options given on the command line applied."""
    values = load_settings()
    if options.partition is not None:
        values["partition"] = options.partition
    if options.time is not None:
        values["time"] = options.time
    if options.no_overseer:
        values["overseer"] = "none"
    elif options.overseer:
        values["overseer"] = options.overseer
    if options.group is not None:
        values["group"] = options.group
    if options.new:
        values["continue"] = False
    elif options.continue_:
        values["continue"] = True
    if values["partition"] and not hold.PARTITION_FORM.fullmatch(values["partition"]):
        raise ValueError(f"パーティション名として使えない文字があります: {sessions.safe_label(values['partition'])}")
    if values["time"] and not hold.TIME_FORM.fullmatch(values["time"]):
        raise ValueError(f"制限時間の形式が正しくありません: {sessions.safe_label(values['time'])}"
                         "（HH:MM:SS か D-HH:MM:SS）")
    return values


# ---------------------------------------------------------------------------
# Asking
# ---------------------------------------------------------------------------

def interactive():
    return sys.stdin.isatty()


def confirm(question, default=False):
    """y/n on the terminal; DEFAULT when Enter is pressed."""
    answer = input(question + (" [Y/n] " if default else " [y/N] ")).strip().lower()
    if not answer:
        return default
    return answer in ("y", "yes")


# ---------------------------------------------------------------------------
# 1. The hold job
# ---------------------------------------------------------------------------

def pick(records):
    print("確保ジョブが複数あります:")
    for index, record in enumerate(records, 1):
        print(f"  {index}. {hold.describe(record)}")
    if not interactive():
        raise ValueError("どの確保ジョブを使うか決められません。--partition で選ぶか、端末から実行してください")
    while True:
        answer = input(f"使う確保ジョブの番号（1〜{len(records)}、Enter=1）: ").strip() or "1"
        if answer.isdigit() and 1 <= int(answer) <= len(records):
            return records[int(answer) - 1]
        print("番号で答えてください。")


def wait(job):
    """The job once it runs, or "" when waiting stopped (Ctrl+C asks whether to cancel it)."""
    if hold.wait_running(job):
        return job
    if interactive() and confirm(f"割り当て待ちの確保ジョブ {job} を取り消しますか？"):
        hold.stop(job, yes=True)
    else:
        print(f"確保ジョブ {job} が動き始めてから、もう一度 agentrun quick-start を実行してください。")
    return ""


def hold_job(values, partition_given, yes):
    """(job ID or "", what happened, the job's record or None)."""
    records = hold.holders("RUNNING,PENDING")
    if partition_given:
        records = [record for record in records if record["partition"] == values["partition"]]
    if records:
        record = records[0] if len(records) == 1 else pick(records)
        print(text(f"今ある確保ジョブを使います: {hold.describe(record)}"))
        job = record["job"] if record["state"] == "RUNNING" else wait(record["job"])
        return job, "今ある確保ジョブ", record
    partition = hold.chosen_partition(values["partition"])
    resources = hold.partition_resources(partition)
    limit = values["time"] or resources["limit"]
    print(text(f"確保ジョブを作ります: partition {partition or '（既定）'} のノード {resources['node']} を確保します: "
               f"CPU {resources['cpus']} / メモリ {resources['mem']}MB（全部）/ GPU {resources['gpus']} / "
               f"上限時間 {limit or 'なし'}"))
    if not yes:
        if not interactive():
            raise ValueError("確保ジョブがありません。作ってよければ --yes を付けるか、端末から実行してください")
        if not confirm("作りますか？", default=True):
            raise ValueError("確保ジョブを作らずに終わりました（agentrun hold start で作れます）")
    job = hold.start(partition, values["time"], wait=False)
    return wait(job), "新しく作った確保ジョブ", None


# ---------------------------------------------------------------------------
# 2. agentrun's tmux session
# ---------------------------------------------------------------------------

def window_list():
    """[(window id, kind, active, run, name)] of the windows of agentrun's tmux session."""
    try:
        output = tmux_windows.tmux("list-windows", "-t", tmux_windows.TARGET, "-F",
                                   f"#{{window_id}}\t#{{{tmux_windows.KIND_OPTION}}}\t#{{{ACTIVE_OPTION}}}\t"
                                   f"#{{{tmux_windows.RUN_OPTION}}}\t#{{{tmux_windows.SHELL_OPTION}}}\t#{{window_name}}")
    except tmux_windows.TmuxError:
        return []
    found = []
    for line in output.splitlines():
        parts = line.split("\t", 5)
        if len(parts) == 6:
            found.append(tuple(parts))
    return found


def shell_window():
    windows = window_list()
    for window in windows:
        if window[4] == "1":
            return window[0]
    return windows[0][0] if windows else None


def ensure_tmux():
    if not tmux_windows.available():
        raise ValueError("tmux が見つかりません。ログインノードに tmux が必要です")
    value, source = tmux_windows.choice()
    try:
        made = tmux_windows.ensure_session(Path.cwd())
    except (tmux_windows.TmuxError, OSError, ValueError) as error:
        raise RuntimeError(f"tmux のセッション {tmux_windows.SESSION} を作れませんでした: {error}") from None
    if value == "off":
        print(f"対話セッションを tmux の窓で起動しない設定（{source}）ですが、quick-start は tmux のセッション "
              f"{tmux_windows.SESSION} に窓を作ります。")
    return made


# ---------------------------------------------------------------------------
# 3. The overseer
# ---------------------------------------------------------------------------

def plain_overseer(run):
    """An overseer of its own (not a member of a group chat), as resume-all tells them apart."""
    overseer, group = all_sessions.overseer_of(run)
    return overseer and not group


def running_overseer(job):
    """What shows that an overseer already runs: a window of one (its launcher has not returned, or
    the run it shows is live), or a live overseer run in the hold job. None when there is none."""
    for window, kind, active, run, _shell, name in window_list():
        if kind != "overseer":
            continue
        if active == "1" or (run and live(Path(run)) and plain_overseer(Path(run))):
            return f"窓 {tmux_windows.SESSION}:{name}"
    for run in hold.runs_on(job):
        if plain_overseer(run):
            return f"run {run.name}"
    return None


def resumable(run, data):
    """Whether RUN has a conversation to resume (what sessions.describe calls 再開可能): a run that
    ended before its CLI saved one (quit at once, the job ended first) has none."""
    return sessions.discover(run, data, preview=False) is not None


def latest_overseer(workspace, agent):
    """The newest run of the overseer's workspace that is an overseer of AGENT (not a group member)
    and can be resumed."""
    for run in sessions.runs(workspace / ".agent-runs"):
        try:
            if not plain_overseer(run):
                continue
            data = sessions.manifest(run)
            if data.get("agent") == agent and resumable(run, data):
                return run
        except (OSError, ValueError, AttributeError, TypeError, KeyError):
            continue
    return None


def still_running(run):
    """What still runs RUN's conversation (sessions.running_with: its Slurm step or job), or "".
    A run left looking live by a launcher that died without its clean-up (a reboot, kill -9) is
    not counted: its step or job is gone."""
    try:
        return "、".join(sessions.running_with(run, sessions.manifest(run)))
    except (OSError, ValueError, KeyError):
        return ""


def launcher():
    return hold.ROOT / "runtime/agentrun/agentrun"


def overseer_body(workspace, words, banner, resume):
    """The window's script body: mark the window active, run the launcher in place, unmark it."""
    argv = (["_AGENTRUN_RESUME_CONFIRMED=1"] if resume else []) + [str(launcher()), *words]
    lines = tmux_windows.session_body(workspace, argv, banner=banner)
    lines.insert(lines.index("_rc=$?") + 1, f'tmux set-option -wu -t "$TMUX_PANE" {ACTIVE_OPTION} 2>/dev/null || true')
    lines.insert(1, f'tmux set-option -w -t "$TMUX_PANE" {ACTIVE_OPTION} 1 2>/dev/null || true')
    return lines


def open_overseer(job, agent, new):
    """Returns a line for the summary."""
    shared = overseer_shared.shared_dir()
    workspace = overseer_shared.workspace(shared)
    found = running_overseer(job)
    if found:
        print(f"監督セッションはもう動いています（{found}）。新しくは起動しません。")
        return f"もう動いています（{found}）"
    run = None if new else latest_overseer(workspace, agent)
    busy = still_running(run) if run is not None and live(run) else ""
    if busy:
        print(text(f"前回の監督セッション {run.name} はまだ動いています（{busy}）。新しくは起動しません。"))
        return f"前回の {run.name} がまだ動いています"
    overseer_shared.prepare_folder(shared)  # the window starts in it
    if run is not None:
        words = ["overseer", "resume", run.name, "--overlap", job]
        banner, what = "監督セッションを再開: " + run.name, f"前回の会話 {run.name} の続き"
        name = run_names.get(run)
    else:
        # An overseer has no repository to push: the GitHub broker would only add a container.
        words = ["overseer", "--agent", agent, "--overlap", job, "--no-gh-broker"]
        banner, what = f"監督セッションを起動: {agent}", "新しい会話"
        name = ""
    label = tmux_windows.window_label(workspace, agent, "overseer", name)
    label = tmux_windows.unique_name(label, tmux_windows.taken_names())
    script = tmux_windows.write_script(overseer_body(workspace, words, banner, run is not None), name="overseer")
    try:
        tmux_windows.add_window(label, workspace, script, kind="overseer", repo=workspace)
    except tmux_windows.TmuxError as error:
        raise RuntimeError(f"監督セッションの窓を作れませんでした: {error}") from None
    print(f"監督セッション（{agent}、{what}）を窓 {tmux_windows.SESSION}:{label} で起動しました。")
    return f"窓「{label}」で起動（{agent}、{what}）"


# ---------------------------------------------------------------------------
# 4. The group chat
# ---------------------------------------------------------------------------

def group_registered():
    try:
        return extensions.find_command(GROUP_COMMAND) is not None
    except (OSError, ValueError):
        return False


def group_sessions():
    """{group mark: tmux session name} of the groups' own tmux sessions on this server (a group runs
    there while its session is open: agent-groupchat closes it on stop)."""
    try:
        output = tmux_windows.tmux("list-sessions", "-F", f"#{{session_name}}\t#{{{GROUP_SESSION_MARK}}}")
    except tmux_windows.TmuxError:
        return {}
    found = {}
    for line in output.splitlines():
        name, _, mark = line.partition("\t")
        if mark:
            found.setdefault(mark, name)
    return found


def group_windows():
    """[(window name, group mark)] of the group chat windows linked into agentrun's tmux session."""
    try:
        output = tmux_windows.tmux("list-windows", "-t", tmux_windows.TARGET, "-F",
                                   f"#{{{tmux_windows.KIND_OPTION}}}\t#{{{GROUP_WINDOW_MARK}}}\t#{{window_name}}")
    except tmux_windows.TmuxError:
        return []
    found = []
    for line in output.splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3 and parts[0] == "group":
            found.append((parts[2], parts[1]))
    return found


def running_group():
    """(linked window name or "", the group's tmux session) of a group that runs on this tmux server:
    one whose chat window is linked into agentrun's session comes first. None when no group runs."""
    running = group_sessions()
    for name, mark in group_windows():
        if mark and mark in running:
            return name, running[mark]
    for session in running.values():
        return "", session
    return None


def group_window():
    """The name of the linked chat window of a running group, or None."""
    found = running_group()
    return found[0] if found and found[0] else None


def open_group(job, new):
    """`agentrun group` continues the latest group (or starts one) inside JOB and links its chat
    window into agentrun's tmux session, unless a group already runs: nothing is started twice
    (not with --new either). Returns a line for the summary."""
    found = running_group()
    if found and found[0]:
        print(f"グループチャットはもう動いています（窓 {tmux_windows.SESSION}:{found[0]}）。新しくは始めません。")
        return f"もう動いています（窓「{found[0]}」）"
    if found and new:
        print(f"グループチャットはもう動いています（tmux のセッション {found[1]}）。新しくは始めません"
              "（agentrun group resume --link で、チャットの窓をつなげます）。")
        return f"もう動いています（tmux のセッション {found[1]}。つないでいません）"
    words = ["start"] if new else ["resume", "--or-start"]
    args = [str(launcher()), GROUP_COMMAND, *words, "--overlap", job, "--yes", "--no-attach", "--link"]
    print(f"グループチャットを{'新しく始めます' if new else '前回の続きから再開します（なければ新しく始めます）'}。", flush=True)
    result = subprocess.run(args, stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        return f"起動できませんでした（終了コード {result.returncode}。上の表示を確認してください）"
    linked = group_window()
    if linked:
        return f"窓「{linked}」（tmux のセッション {tmux_windows.SESSION} につないだチャットの窓）"
    return "起動できませんでした（チャットの窓をつなげませんでした。上の表示を確認してください）"


# ---------------------------------------------------------------------------
# All of it
# ---------------------------------------------------------------------------

def run(options):
    values = effective(options)
    # Before a hold job is made and waited for: without tmux nothing could use it.
    if not tmux_windows.available():
        raise ValueError("tmux が見つかりません。ログインノードに tmux が必要です")
    if options.save:
        save_settings(values)
    shared = overseer_shared.shared_dir()
    agent = values["overseer"] if values["overseer"] in AGENTS else ""
    want_group = values["group"]
    skipped = {}
    if shared is None or not shared.is_dir():
        reason = ("共有フォルダが設定されていないので起動しません（agentrun shared set DIR で設定できます）"
                  if shared is None else f"共有フォルダ {shared} がないので起動しません")
        if agent:
            skipped["overseer"] = reason
        if want_group:
            skipped["group"] = reason
        agent, want_group = "", False
    if want_group and not group_registered():
        if options.group:
            skipped["group"] = ("グループチャットの拡張（agent-groupchat）が登録されていないので起動しません"
                                "（agentrun extension add FOLDER で登録できます）")
        want_group = False
    for what, reason in skipped.items():
        print(("監督セッション: " if what == "overseer" else "グループチャット: ") + reason)

    job, where, _record = hold_job(values, options.partition is not None, options.yes)
    if not job:
        return 1
    made = ensure_tmux()
    lines = [f"確保ジョブ: job {job}（{where}）",
             f"tmux のセッション {tmux_windows.SESSION}: {'作りました' if made else 'ありました'}"]
    failed = False
    if agent:
        try:
            lines.append("監督セッション: " + open_overseer(job, agent, not values["continue"]))
        except (RuntimeError, ValueError, OSError) as error:
            print(f"監督セッションを起動できませんでした: {error}")
            lines.append("監督セッション: 起動できませんでした")
            failed = True
    else:
        lines.append("監督セッション: " + skipped.get("overseer", "起動しません（--no-overseer か、既定で「なし」）"))
    if want_group:
        line = open_group(job, not values["continue"])
        failed = failed or line.startswith("起動できませんでした")
        lines.append("グループチャット: " + line)
    else:
        lines.append("グループチャット: " + skipped.get("group", "起動しません"))
    print("\n== quick-start の結果 ==")
    for line in lines:
        print(text(line))
    print(f"ふつうのセッションは、窓 0（shell）で agentrun assist か agentrun wizard を実行して始めます"
          f"（確保ジョブ {job} の中で起動します）。")
    print("tmux の操作: " + KEYS)
    if options.no_attach or not interactive():
        print(f"agentrun attach（または tmux attach -t {tmux_windows.SESSION}）で開きます。")
        return 1 if failed else 0
    rc = tmux_windows.enter(shell_window())
    return 1 if failed else rc


def show_defaults():
    """For the wizard: the saved defaults and what is available, one value per line."""
    values = load_settings()
    shared = overseer_shared.shared_dir()
    for value in (values["partition"], values["time"], values["overseer"], "on" if values["group"] else "off",
                  "continue" if values["continue"] else "new", "1" if group_registered() else "0",
                  str(shared) if shared is not None else ""):
        print(value)
    return 0


def parser():
    p = argparse.ArgumentParser(prog="agentrun quick-start",
                                description="確保ジョブ・tmux・監督セッション・グループチャットをまとめて用意する")
    p.add_argument("--partition", default=None, help="使う確保ジョブ・作る確保ジョブのパーティション")
    p.add_argument("--time", default=None, help="作る確保ジョブの制限時間（HH:MM:SS か D-HH:MM:SS）")
    p.add_argument("--overseer", choices=AGENTS, default=None, help="監督セッションのエージェント（既定 claude）")
    p.add_argument("--no-overseer", action="store_true", help="監督セッションを起動しない")
    p.add_argument("--group", dest="group", action="store_true", default=None, help="グループチャットも起動する")
    p.add_argument("--no-group", dest="group", action="store_false", help="グループチャットを起動しない")
    p.add_argument("--new", action="store_true", help="監督セッションとグループチャットを、前回の続きではなく新しく始める")
    p.add_argument("--continue", dest="continue_", action="store_true",
                   help="前回の続きにする（--save で「新しく始める」を保存したときに）")
    p.add_argument("--save", action="store_true", help="この設定を次回の既定として保存する")
    p.add_argument("--save-only", action="store_true", help="既定を保存するだけで、何も起動しない")
    p.add_argument("--show-defaults", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--yes", action="store_true", help="確保ジョブを作るときの確認を省く")
    p.add_argument("--no-attach", action="store_true", help="最後に tmux に入らない")
    return p


def main(argv=None):
    options = parser().parse_args(argv)
    if options.no_overseer and options.overseer:
        raise ValueError("--overseer と --no-overseer は一緒に指定できません")
    if options.new and options.continue_:
        raise ValueError("--new と --continue は一緒に指定できません")
    if options.show_defaults:
        return show_defaults()
    if options.save_only:
        save_settings(effective(options))
        return 0
    return run(options)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, tmux_windows.TmuxError) as error:
        print("quick-start: " + sessions.safe_label(str(error)), file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        print()
        sys.exit(130)
