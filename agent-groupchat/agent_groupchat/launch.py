"""Open a group chat: a job to run in, then one tmux session with the chat window and one window per model.

Runs on the login node (`agentrun group start` / `resume`). The three models are overseer sessions
started with agentrun itself (`agentrun overseer --overlap JOB`), each in its own tmux window, so
they keep a terminal like any interactive session. The moderator is a step of the same job; the
user's input pane is a plain process on the login node. They share the group folder, which is in the
shared folder but outside the overseer's workspace, so no session's container can reach it: the
windows' scripts run on the login node, and what `stop` cancels is read from it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import chat
from .asker import agentrun_module, agentrun_modules  # noqa: F401 - agentrun_modules was importable from here
from .chat import Group, create_new, write_text

HERE = Path(__file__).resolve().parent.parent
TOOL = HERE / "bin/agentgroup"
# Not carried into the windows: they belong to this terminal, or tmux sets them itself.
LOCAL_ENV = {"TMUX", "TMUX_PANE", "TERM", "TERM_PROGRAM", "TERM_PROGRAM_VERSION", "COLORTERM", "SHLVL", "PWD",
             "OLDPWD", "_", "COLUMNS", "LINES"}
INPUT_LINES = 6  # height of the input pane under the chat


def launcher() -> str:
    value = os.environ.get("AGENTRUN_LAUNCHER")
    if not value:
        raise ValueError("AGENTRUN_LAUNCHER が設定されていません（agentrun group から起動してください）")
    return value


def shared_folder() -> Path:
    shared = agentrun_module("overseer").shared_dir()
    if shared is None:
        raise ValueError("グループチャットには共有フォルダが必要です。agentrun shared set DIR で設定してください"
                         "（parent と計算ノードから同じパスで見えるフォルダ）")
    return shared


def groups_parent() -> Path:
    """Where groups are made: the shared folder's groups/, which no container sees."""
    return chat.groups_parent(shared_folder())


def group_parents() -> list[Path]:
    """Where groups are found: groups/, then where v1.0.0 made them (overseer/groups/)."""
    shared = shared_folder()
    return [chat.groups_parent(shared), chat.legacy_parent(shared)]


def is_legacy(group: Group) -> bool:
    """A group made by v1.0.0 inside the overseer's workspace (writable from its sessions)."""
    try:
        return group.folder.resolve().parent == chat.legacy_parent(shared_folder()).resolve()
    except ValueError:
        return False


def open_folder(name: str, parent_fd: int) -> int:
    """A folder under PARENT_FD, refusing a link at its name (a container may have put one there)."""
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent_fd)


LEFT_SCRIPTS = (".sh", ".env")


def clear_legacy_scripts(shared: Path | None = None) -> int:
    """Remove the windows' scripts of the groups in overseer/groups/ (also .moved-NAME): v1.0.0 wrote
    the terminal's whole environment (tokens too) into them, inside the overseer's workspace, where
    every overseer session reads it. Running windows keep the script they opened. Each folder is
    opened without following links, so nothing outside overseer/groups/ is removed.
    Returns how many files were removed."""
    if shared is None:
        shared = shared_folder()
    removed = 0
    try:
        top = os.open(str(shared), os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return 0
    opened = [top]
    try:
        for name in chat.LEGACY:
            opened.append(open_folder(name, opened[-1]))
        parent = opened[-1]
        for name in os.listdir(parent):
            try:
                folder = open_folder(name, parent)
            except OSError:
                continue
            try:
                windows = open_folder("windows", folder)
            except OSError:
                os.close(folder)
                continue
            try:
                for entry in os.listdir(windows):
                    if entry.endswith(LEFT_SCRIPTS):
                        try:
                            os.unlink(entry, dir_fd=windows)
                            removed += 1
                        except OSError:
                            pass
            finally:
                os.close(windows)
                os.close(folder)
    except OSError:
        pass
    finally:
        for fd in reversed(opened):
            os.close(fd)
    return removed


def warn_legacy_scripts() -> None:
    """Clear the scripts left by v1.0.0, and tell the user (at the first command that finds them)."""
    try:
        removed = clear_legacy_scripts()
    except (ValueError, ImportError, SystemExit):
        return  # no shared folder (or agentrun is not loaded): no group to clear
    if removed:
        print(f"注意: 以前の版（v1.0.0）で作ったグループの窓のスクリプト {removed} 個を消しました。"
              "これらには起動した端末の環境変数（GH_TOKEN などのトークンも）がそのまま書かれていて、"
              "監督セッションから読める場所（overseer/groups/*/windows/）にありました。"
              "そこにあったトークンや鍵は入れ替えてください。", file=sys.stderr)


def overseer_runs(shared: Path) -> Path:
    return agentrun_module("overseer").workspace(shared) / ".agent-runs"


def is_overseer_run(run: Path, shared: Path) -> bool:
    """RUN is written as a run folder of the overseer (directly in its .agent-runs), as a launch writes it.
    The parent folders are compared with links resolved: `agentrun overseer resume` writes the resolved
    path, while the shared folder is kept as it was given."""
    text = str(run)
    return (os.path.normpath(text) == text and not run.name.startswith(".") and run.name not in ("latest",)
            and os.path.realpath(str(run.parent)) == os.path.realpath(str(overseer_runs(shared))))


def move_legacy(group: Group) -> Group:
    """Copy a group from overseer/groups/ to groups/ before running it again, taking only what checks
    out: the overseer sessions could write that folder, so the windows' scripts, the step files and
    the lines waiting in said/ are not carried over, a member's run is taken only from the overseer's
    run folder, and no line of the old record starts a new talk by itself. The old folder is renamed
    .moved-NAME, without the scripts."""
    settings = group.settings()  # checks the members
    state = group.state()  # normalised
    shared = shared_folder()
    target = chat.new_group_folder(groups_parent(), group.name)
    moved = Group(target)
    kept = {k: settings[k] for k in ("version", "members", "created_at") if k in settings}
    chat.write_json(target / "group.json", kept)
    moved.save_state(state)
    record = group.record
    entries = group.entries() if record.is_file() and not record.is_symlink() else []
    entries = [e for e in entries if e.get("who") in (*chat.AGENTS, "user", "moderator")
               and e.get("kind") in chat.KINDS[:4] and isinstance(e.get("text"), str)  # the kinds v1.0.0 wrote
               and isinstance(e.get("at"), (int, float))]
    write_text(target / "chat.jsonl", "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries))
    # A line of the old record that no talk took up is not answered on its own after the move: anyone
    # in an overseer session could have added it. A talk cut off (active) is still summed up.
    said = [e["n"] for e in entries if e["who"] == "user" and isinstance(e.get("n"), int)]
    if said and not state["active"]:
        state["answered"] = max([int(state.get("answered", 0))] + said)
        moved.save_state(state)
    dropped = []
    for agent in settings["members"]:
        for path in (group.run_file(agent), group.previous_file(agent)):
            if path.is_file() and not path.is_symlink():
                run = group.read_run(path)
                if run is not None and is_overseer_run(run, shared):
                    write_text(target / "members" / path.name, f"{run}\n")
                elif run is not None:
                    dropped.append(agent)
    try:
        waiting = [p for p in group.said.iterdir() if p.suffix == ".json" and not p.name.startswith(".")]
    except OSError:
        waiting = []
    try:
        group.folder.rename(group.folder.with_name(f".moved-{group.name}"))
    except OSError:
        pass
    warn_legacy_scripts()  # the old folder keeps the record only
    print(f"グループを {target} に移しました（前の置き場所 {group.folder} は、監督セッションから書き換えられる場所だったため）。"
          "前の場所の記録（会話・参加者の run・状態）は、監督セッションから書き換えられていたかもしれません。"
          "見覚えのない発言がないか、agentrun group show で確かめてください。")
    if waiting:
        print(f"前の場所の said/ に残っていた未処理の発言 {len(waiting)} 件は取り込みませんでした。必要なら入力欄でもう一度発言してください。")
    if dropped:
        print(f"監督セッションの run の置き場所の外を指していたので、前の会話を引き継がずに新しく起動します: {', '.join(sorted(set(dropped)))}")
    return moved


def hold_module():
    return agentrun_module("hold")


# ---------------------------------------------------------------------------
# The job everything runs in
# ---------------------------------------------------------------------------

def choose_job(overlap: str, partition: str, yes: bool) -> str:
    """The job to run in: --overlap, else the hold job (made after asking when there is none)."""
    if overlap:
        if not re.fullmatch(r"\d+", overlap):
            raise ValueError(f"--overlap にはジョブ ID を指定してください: {overlap}")
        return overlap
    hold = hold_module()
    current = [r for r in hold.holders("RUNNING,PENDING") if not partition or r["partition"] == partition]
    if len(current) > 1:
        raise ValueError("確保ジョブが複数あります。--partition か --overlap JOBID で選んでください: "
                         + ", ".join(f"{r['job']}({r['partition']})" for r in current))
    if current:
        job = current[0]["job"]
        print(f"確保ジョブ {job} の中で動かします。")
        if current[0]["state"] != "RUNNING" and not hold.wait_running(job):
            raise ValueError("確保ジョブが動き始めてから、もう一度実行してください")
        return job
    if not yes:
        if not sys.stdin.isatty():
            raise ValueError("確保ジョブがありません。--overlap JOBID を指定するか、端末から実行して作成を確認してください")
        answer = input("確保ジョブがありません。新しく作って、その中で動かしますか？ [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            raise ValueError("起動しませんでした（agentrun hold start で確保ジョブを作れます）")
    job = hold.start(partition, "")
    if not job:
        raise ValueError("確保ジョブが動き始めてから、もう一度実行してください")
    return job


# ---------------------------------------------------------------------------
# tmux
# ---------------------------------------------------------------------------

def environment_lines(extra: dict) -> list[str]:
    """This terminal's environment for a window, as lines of a file the window reads once and removes."""
    values = {k: v for k, v in os.environ.items() if k not in LOCAL_ENV and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k)}
    values.update(extra)
    return [f"export {key}={shlex.quote(value)}" for key, value in sorted(values.items())]


def script(group: Group, name: str, body: list[str], after: str) -> Path:
    """The window's script. The values of the environment are not in it: they are in NAME.env (0600),
    which the script reads and removes as it starts. A running tmux server keeps the environment it
    started with (perhaps inside an old allocation), so its Slurm variables are dropped first. The
    whole script is one function, read before anything runs."""
    group.windows.mkdir(exist_ok=True, mode=0o700)
    path = group.windows / f"{name}.sh"
    environment = group.windows / f"{name}.env"
    create_new(environment, "\n".join(environment_lines({})) + "\n", 0o600)
    lines = ["#!/usr/bin/env bash", "agentrun_group_window() {",
             "for _name in $(compgen -e); do case \"$_name\" in SLURM_*|SRUN_*|SBATCH_*|SALLOC_*) unset \"$_name\" ;; esac; done",
             f"_agentrun_env={shlex.quote(str(environment))}",
             'if [ -f "$_agentrun_env" ]; then . "$_agentrun_env"; rm -f "$_agentrun_env"; fi',
             "unset _agentrun_env _name",
             f"export AGENTRUN_GROUP={shlex.quote(str(group.folder))}",
             *body,
             f"printf '\\n%s\\n' {shlex.quote(after)}", 'exec "${SHELL:-/bin/bash}"', "}",
             "agentrun_group_window", "exit", ""]
    create_new(path, "\n".join(lines), 0o700)
    return path


def remove_environments(group: Group) -> None:
    """The environment files a window never read (it did not start)."""
    try:
        for path in group.windows.glob("*.env"):
            path.unlink()
    except OSError:
        pass


def member_script(group: Group, agent: str, job: str, delay: int, resume_run: Path | None) -> Path:
    # In this window itself: agentrun would otherwise open the session in a window of its own tmux session.
    command = "AGENTRUN_TMUX=off " + shlex.quote(launcher())
    if resume_run is not None:
        start = f"_AGENTRUN_RESUME_CONFIRMED=1 {command} overseer resume {shlex.quote(resume_run.name)} --overlap {job}"
    else:
        # An overseer has no repository to push: the GitHub broker would only add a container.
        start = f"{command} overseer --agent {agent} --overlap {job} --no-gh-broker"
    body = [f"export AGENTRUN_RUN_DIR_FILE={shlex.quote(str(group.run_file(agent)))}",
            "export AGENTRUN_INBOX_QUIET=2",  # nobody types here as a rule: type the chat's turns soon
            f"sleep {delay}", start]
    return script(group, agent, body, "このセッションは終わりました。窓を閉じるには exit を入力します。")


def moderator_step_name(group: Group) -> str:
    """The Slurm step name of the group's moderator: `stop` checks it before cancelling the step."""
    return f"agentrun-group-{group.name}"[:120]


def moderator_script(group: Group, job: str) -> Path:
    body = [f"srun --jobid={job} --overlap --nodes=1 --ntasks=1 --cpus-per-task=1 "
            f"--job-name={shlex.quote(moderator_step_name(group))} "
            f"{shlex.quote(str(TOOL))} moderate {shlex.quote(str(group.folder))} </dev/null"]
    return script(group, "moderator", body, "司会が止まりました。続けるには agentrun group resume を実行します。")


def input_script(group: Group) -> Path:
    body = [f"{shlex.quote(str(TOOL))} say {shlex.quote(str(group.folder))}"]
    return script(group, "input", body, "入力欄を閉じました。")


def tmux(*args: str) -> str:
    result = subprocess.run(["tmux", *args], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"tmux {' '.join(args[:2])} に失敗しました: {result.stderr.strip()}")
    return result.stdout


def session_name() -> str:
    result = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True)
    taken = set(result.stdout.split()) if result.returncode == 0 else set()
    name, number = "agentrun-group", 1
    while name in taken:
        number += 1
        name = f"agentrun-group-{number}"
    return name


def session_alive(name: str) -> bool:
    return bool(name) and subprocess.run(["tmux", "has-session", "-t", f"={name}"], capture_output=True).returncode == 0


SESSION_MARK = "@agentrun_group"  # the tmux session option open_windows sets: which group it is


def session_mark(group: Group) -> str:
    """What open_windows marks the group's tmux session with: a digest of the group's folder (resolved).
    A digest, as tmux shows option values escaped (and non-ASCII letters as _ in a C locale)."""
    return hashlib.sha256(os.path.realpath(str(group.folder)).encode("utf-8", "surrogateescape")).hexdigest()


def owns_session(group: Group, name: str) -> bool:
    """NAME is a running tmux session whose windows run this group's scripts. group.json keeps the
    name of the session the group last ran in, and session_name() gives a free name out again: once
    that session is gone, another group's session may have the name.

    open_windows marks the session it makes (SESSION_MARK); a session made by an earlier version has
    no mark, and is known by the start commands of its panes (which tmux shows escaped: a folder
    with $ or, in a C locale, non-ASCII letters is not found that way)."""
    if not name or not shutil.which("tmux") or not session_alive(name):
        return False
    marked = subprocess.run(["tmux", "show-options", "-q", "-v", "-t", f"={name}:", SESSION_MARK],
                            capture_output=True, text=True)
    if marked.returncode == 0 and marked.stdout.strip():
        return marked.stdout.strip() == session_mark(group)
    result = subprocess.run(["tmux", "list-panes", "-s", "-t", f"={name}", "-F", "#{pane_start_command}"],
                            capture_output=True, text=True)
    if result.returncode:
        return False
    # The windows were opened with the folder as the group had it then (the shared folder as given,
    # or resolved): every spelling of this group's windows/ is looked for.
    folders = {str(group.windows), os.path.realpath(str(group.windows))}
    try:
        for parent in group_parents():
            if os.path.realpath(str(parent / group.name)) == os.path.realpath(str(group.folder)):
                folders.add(str(parent / group.name / "windows"))
    except (ValueError, ImportError, SystemExit):
        pass
    return any(f"{folder}/" in result.stdout for folder in folders)


WINDOW_MARK = "@agentrun_group_window"  # the window option on a group's chat window: which group (session_mark)
LINK_INTO = "agentrun"  # the tmux session of agentrun's own windows, where --link shows the chat window too


def chat_windows(group: Group) -> list[str]:
    """The IDs of the chat windows of this group on the tmux server, in any session (a window linked
    into agentrun's session as well appears once). Known by the window option open_windows sets."""
    if not shutil.which("tmux"):
        return []
    result = subprocess.run(["tmux", "list-windows", "-a", "-F", f"#{{window_id}}\t#{{{WINDOW_MARK}}}"],
                            capture_output=True, text=True)
    if result.returncode:
        return []
    mark, found = session_mark(group), []
    for line in result.stdout.splitlines():
        window, _, value = line.partition("\t")
        if value == mark and window not in found:
            found.append(window)
    return found


def close_chat_windows(group: Group) -> int:
    """Kill this group's chat windows, wherever they are. tmux kill-session leaves a window that is
    linked into another session (agentrun's, by --link) running there, with the moderator's window
    and the input pane: kill-window removes it from every session. Returns how many were closed."""
    closed = 0
    for window in chat_windows(group):
        if subprocess.run(["tmux", "kill-window", "-t", window], capture_output=True).returncode == 0:
            closed += 1
    return closed


def window_ids(name: str) -> list[tuple[str, str, str]]:
    """(window id, WINDOW_MARK value, window name) of each window of the tmux session NAME."""
    result = subprocess.run(["tmux", "list-windows", "-t", f"={name}", "-F",
                             f"#{{window_id}}\t#{{{WINDOW_MARK}}}\t#{{window_name}}"], capture_output=True, text=True)
    if result.returncode:
        return []
    return [tuple(line.split("\t", 2)) for line in result.stdout.splitlines() if line.count("\t") >= 2]


def link_chat(group: Group) -> str:
    """Show the group's chat window in agentrun's tmux session too (tmux link-window: the same window,
    not a copy; it stays in the group's own session), as the tab "group·chat" with agentrun's colour
    for it. Nothing is linked twice. Returns the window's ID."""
    tmux_windows = agentrun_module("tmux_windows")
    name = group.settings().get("tmux", "")
    if not owns_session(group, name):
        raise RuntimeError("このグループの tmux のセッションが見つかりません")
    mark = session_mark(group)
    windows = window_ids(name)
    found = [window for window, value, _ in windows if value == mark]
    if not found:
        # Opened by an earlier version (no mark): its first window, named chat.
        found = [window for window, _, title in windows if title == "chat"]
        if not found:
            raise RuntimeError(f"tmux のセッション {name} にチャットの窓がありません")
        tmux("set-option", "-w", "-t", found[0], WINDOW_MARK, mark)
    window = found[0]
    tmux_windows.ensure_session(Path.cwd())
    present = subprocess.run(["tmux", "list-windows", "-t", f"={LINK_INTO}", "-F", "#{window_id}"],
                             capture_output=True, text=True).stdout.split()
    if window not in present:
        tmux("link-window", "-d", "-s", window, "-t", f"={LINK_INTO}:")
    # The window's own name and options: the group's session shows the same tab.
    tmux("rename-window", "-t", window, tmux_windows.GROUP_WINDOW)
    tmux_windows.set_kind(window, "group")
    group.update_settings(link=True)
    return window


def link_quietly(group: Group) -> None:
    """link_chat for start and resume: a link that cannot be made does not stop the group."""
    try:
        link_chat(group)
        print(f"チャットの窓を tmux のセッション {LINK_INTO} にもつなぎました（タブ「group·chat」）。")
    except (RuntimeError, ValueError, OSError, ImportError, SystemExit) as error:
        print(f"チャットの窓を tmux のセッション {LINK_INTO} につなげませんでした: {error}")


def open_windows(group: Group, job: str, resume: bool) -> str:
    # A chat window of this group left from before (linked into agentrun's session, whose own
    # session was closed by hand) would show a group that no longer runs there.
    close_chat_windows(group)
    name = session_name()
    chat = moderator_script(group, job)
    window = tmux("new-session", "-d", "-P", "-F", "#{window_id}", "-s", name, "-n", "chat",
                  "bash " + shlex.quote(str(chat))).strip()
    tmux("set-option", "-t", f"={name}:", SESSION_MARK, session_mark(group))
    tmux("set-option", "-w", "-t", window, WINDOW_MARK, session_mark(group))
    pane = tmux("split-window", "-v", "-P", "-F", "#{pane_id}", "-t", f"{name}:chat", "-l", str(INPUT_LINES),
                "bash " + shlex.quote(str(input_script(group)))).strip()
    for index, agent in enumerate(group.members):
        run = group.resume_run(agent) if resume else None
        # Staggered: each launch stages files and calls Slurm.
        path = member_script(group, agent, job, index * 3, run)
        tmux("new-window", "-d", "-t", f"{name}:", "-n", agent, "bash " + shlex.quote(str(path)))
    tmux("select-window", "-t", f"{name}:chat")
    tmux("select-pane", "-t", pane)
    group.update_settings(tmux=name, job=job)
    return name


def attach(name: str, attach_now: bool) -> int:
    print(f"tmux のセッション {name} を作りました（窓の切り替えは Ctrl-b n / Ctrl-b w、抜けるのは Ctrl-b d、"
          f"戻るのは tmux attach -t {name}）。")
    if not attach_now or not sys.stdin.isatty():
        print(f"tmux attach -t {name} で開きます。")
        return 0
    if os.environ.get("TMUX"):
        return subprocess.run(["tmux", "switch-client", "-t", name]).returncode
    os.execvp("tmux", ["tmux", "attach", "-t", name])
    return 1  # not reached


def require_tmux() -> None:
    if not shutil.which("tmux"):
        raise ValueError("tmux が見つかりません。ログインノードに tmux が必要です")


# ---------------------------------------------------------------------------
# start / resume / stop
# ---------------------------------------------------------------------------

def start(members: list[str], lead: str, rounds: int, overlap: str, partition: str, yes: bool, attach_now: bool,
          link: bool = False) -> int:
    require_tmux()
    parent = groups_parent()
    job = choose_job(overlap, partition, yes)
    group = Group.create(parent, members, lead, rounds)
    print(f"グループのフォルダ: {group.folder}")
    name = open_windows(group, job, resume=False)
    if link:
        link_quietly(group)
    return attach(name, attach_now)


def _live_id(run: Path, name: str) -> str | None:
    """The Slurm id the run's session wrote in live/slurm_NAME_id.txt (job or step); None when unread."""
    try:
        return (run / f"live/slurm_{name}_id.txt").read_text().strip()
    except OSError:
        return None


def step_of(run: Path, job: str = "") -> str:
    """JOB.STEP of a run's session, or "" while it is not known. The session can write these files
    (its live/ folder), so with JOB given only a step of that job (the group's) is taken."""
    found, step = _live_id(run, "job"), _live_id(run, "step")
    if found is None or step is None:
        return ""
    if job and found != job:
        return ""
    return f"{found}.{step}" if found.isdigit() and step.isdigit() else ""


def other_job(run: Path, job: str) -> bool:
    """The run says it runs in a job other than the group's (its live/ is the session's to write)."""
    found = _live_id(run, "job")
    return bool(found) and found != job


def moderator_step(group: Group) -> str:
    """The moderator's JOB.STEP, checked against the group's job."""
    path = group.folder / "moderator.step"
    try:
        text = path.read_text().strip() if not path.is_symlink() else ""
    except OSError:
        return ""
    job = str(group.settings().get("job") or "")
    if re.fullmatch(r"\d+\.\d+", text):
        return text if not job or text.split(".")[0] == job else ""
    return ""


def step_name(step: str) -> str | None:
    """The name Slurm gives the running step JOB.STEP, or None when it is not listed (or squeue fails).
    The step ids come from files a container can write; the name comes from Slurm."""
    if not re.fullmatch(r"\d+\.\d+", step) or not shutil.which("squeue"):
        return None
    result = subprocess.run(["squeue", "-h", "--steps", "-j", step.split(".")[0], "-o", "%i|%j"],
                            capture_output=True, text=True)
    if result.returncode:
        return None
    for line in result.stdout.splitlines():
        found, _, name = line.partition("|")
        if found.strip() == step:
            return name.strip()
    return None


def session_step_name(run: Path) -> str:
    """What agentrun names a session's step (srun --job-name, hold.py's dispatch)."""
    return f"agentrun-{run.name}"[:120]


def step_gone(run: Path) -> bool:
    """The run's Slurm step has ended, even if its launcher never cleaned up (its terminal was closed)."""
    job, step = _live_id(run, "job"), _live_id(run, "step")
    if job is None or step is None:
        return False
    if not (job.isdigit() and step.isdigit()) or not shutil.which("squeue"):
        return False
    result = subprocess.run(["squeue", "-h", "--steps", "-j", job, "-o", "%i"], capture_output=True, text=True)
    if result.returncode:
        return "Invalid job id" in result.stderr  # the job itself has ended; other failures prove nothing
    return f"{job}.{step}" not in result.stdout.split()


def running_members(group: Group) -> list[str]:
    from common_util import live

    return [agent for agent in group.members
            if (run := group.member_run(agent)) is not None and live(run) and not step_gone(run)]


def resume(group: Group, overlap: str, partition: str, yes: bool, attach_now: bool, link: bool = False) -> int:
    """LINK: link the chat window into agentrun's tmux session (link_chat); a group linked before is
    linked again when it is resumed (group.json "link"). A group still running is only linked, and
    only when --link was given (exit 0); without it, the answer stays as before: exit 1."""
    require_tmux()
    settings = group.settings()
    asked = link
    link = link or settings.get("link") is True
    # The tmux session alone does not say the group runs (its name may be another group's by now).
    if owns_session(group, settings.get("tmux", "")) and (group.moderated() or running_members(group)):
        print(f"このグループはまだ動いています。tmux attach -t {settings['tmux']} で開きます。")
        if asked:
            link_quietly(group)
            return 0
        return 1
    if group.moderated():
        raise ValueError("このグループの司会がまだ動いています（別の端末の tmux かもしれません）。止めてから再開してください")
    alive = running_members(group)
    if alive:
        raise ValueError(f"このグループのセッションがまだ動いています: {', '.join(alive)}。"
                         "agentrun group stop で止めてから再開してください")
    missing = [agent for agent in group.members if group.resume_run(agent) is None]
    if missing:
        print(f"前の会話がないので、新しく起動します: {', '.join(missing)}")
    job = choose_job(overlap, partition, yes)
    if is_legacy(group):
        group = move_legacy(group)
    state = group.state()
    state["absent"] = []
    group.save_state(state)
    group.retire_runs()
    name = open_windows(group, job, resume=True)
    if link:
        link_quietly(group)
    return attach(name, attach_now)


MODERATOR_WAIT = 15  # seconds for the moderator to leave after SIGTERM, before the sessions are stopped


def moderator_names(group: Group) -> set[str]:
    """The step names a moderator of this group has: its own, or (started by v1.0.0, so only for a
    group still in overseer/groups/) the name every group's moderator had."""
    return {moderator_step_name(group)} | ({"agentrun-group"} if is_legacy(group) else set())


def stop_moderator(group: Group, moderator: str) -> None:
    """End the moderator before the sessions: stopped while it waits for a model, it leaves the talk
    active (to be summed up on resume). Ending a session first would make the moderator mark that
    model absent, run the talk to its end with nobody left, and mark the question answered."""
    if not group.moderated():
        return
    if not moderator:
        print("このグループの司会を確かめられなかったので、司会は止めていません（tmux の chat の窓で確かめてください）。")
        return
    name = step_name(moderator)
    if name not in moderator_names(group):
        print(f"司会のステップ {moderator} は、Slurm 上の名前（{name or 'なし'}）がこのグループの司会のものではないので、"
              "止めませんでした（tmux の chat の窓で確かめてください）。")
        return
    subprocess.run(["scancel", "--signal=TERM", moderator], capture_output=True)
    deadline = time.monotonic() + MODERATOR_WAIT
    while time.monotonic() < deadline and group.moderated():
        time.sleep(0.2)
    if group.moderated():
        print("司会がまだ止まっていませんが、セッションを止めます。")


def forget_session(group: Group, name: str) -> None:
    """Clear the tmux name in group.json once the group's session is closed (or was never this
    group's any more), so a later stop of this group cannot close a session another group has under
    that name. A session of that name still there runs no window of this group: say so."""
    if close_chat_windows(group):
        print(f"このグループのチャットの窓（tmux のセッション {LINK_INTO} につないだもの）を閉じました。")
    if not name:
        return
    if shutil.which("tmux") and session_alive(name):
        print(f"tmux のセッション {name} にはこのグループの窓がないので閉じませんでした（別のグループのものかもしれません）。")
    group.update_settings(tmux="")


def stop(group: Group, yes: bool, wait: float = 120) -> int:
    """End the group's moderator, then its sessions the way `agentrun hold cancel` does (their step
    ends and each launcher cleans up in its window), then close the tmux session. What a session's
    live/ says about its step is checked with Slurm (the step's job and name) before anything is
    cancelled: the session can write those files. Only a tmux session whose windows run this
    group's scripts is closed: group.json keeps the name of the last one, which another group may
    have by now; the name is cleared once the group has stopped."""
    from common_util import live

    hold = hold_module()
    settings = group.settings()
    name = settings.get("tmux", "")
    job = str(settings.get("job") or "")
    alive = running_members(group)
    moderator = moderator_step(group)
    own = owns_session(group, name)
    if not alive and not group.moderated() and not own:
        forget_session(group, name)
        print("このグループは動いていません。")
        return 0
    if not yes:
        if not sys.stdin.isatty():
            raise ValueError("確認のため端末から実行するか、--yes を付けてください")
        shown = name if own else "（なし）"
        answer = input(f"グループ {group.name} のセッション（{', '.join(alive) or 'なし'}）と司会を止めて、tmux の {shown} を"
                       "閉じますか？ 会話は残り、agentrun group resume で続けられます [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("止めませんでした。")
            return 0
    stop_moderator(group, moderator)
    runs = [group.member_run(agent) for agent in alive]
    if is_legacy(group):
        # Made by v1.0.0 inside the overseer's workspace: members/*.run may have been rewritten
        # from a session, so only a run in the overseer's own run folder is stopped.
        shared = shared_folder()
        for run in [run for run in runs if not is_overseer_run(run, shared)]:
            print(f"{run} は監督セッションの run の置き場所の外なので止めませんでした（tmux の窓で確かめてください）")
            runs.remove(run)
    targets = []
    steps = {}
    for run in runs:
        if job and other_job(run, job):
            print(f"{run.name} は、このグループのジョブ {job} の step として動いていないので止めませんでした（tmux の窓で確かめてください）")
            continue
        step = step_of(run, job)
        if step:
            found = step_name(step)
            if found is None and step_gone(run):
                continue  # it has ended; its launcher cleans up
            if found != session_step_name(run):
                print(f"{run.name} の step {step} は、Slurm 上の名前（{found or 'なし'}）がこのセッションのものではないので"
                      "止めませんでした（tmux の窓で確かめてください）")
                continue
            steps[run] = step
        targets.append(run)  # without a step yet, `hold cancel` takes it back from the hold job
    # SIGTERM first: each session ends through its own traps (the overseer's reader service removes its
    # folder in /tmp). A plain scancel of a step kills at once; it is only the fallback.
    for run, step in steps.items():
        subprocess.run(["scancel", "--signal=TERM", step], capture_output=True)
    gentle = time.monotonic() + 10
    while time.monotonic() < gentle and any(live(run) and not step_gone(run) for run in targets):
        time.sleep(1)
    for run in targets:
        if live(run) and not step_gone(run):
            try:
                hold.cancel(run)
            except (ValueError, RuntimeError) as error:  # RuntimeError: squeue or scancel failed
                print(f"止められませんでした: {error}")
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline and any(live(run) and not step_gone(run) for run in targets):
        time.sleep(1)
    while time.monotonic() < deadline and any(live(run) for run in targets):
        time.sleep(1)  # each launcher saves the conversation and removes its home
    left = [run.name for run in targets if live(run)]
    if left:
        print(f"後片付けが終わっていないセッションがあります: {', '.join(left)}（tmux の窓で確かめてください）")
    if left and owns_session(group, name):
        # Closing the session now would hang up those launchers half-way through their clean-up
        # (saving the conversation, removing the home with the credentials). group.json keeps the
        # name: `agentrun group stop` again closes the session once nothing of the group runs.
        close_chat_windows(group)
        print(f"tmux のセッション {name} は、後片付けが終わるまで閉じません（終わった窓は Enter で閉じます。"
              "agentrun group stop をもう一度実行しても閉じます）。")
    else:
        if owns_session(group, name):
            # The chat window first: one linked into agentrun's session would outlive kill-session there.
            close_chat_windows(group)
            if session_alive(name):
                tmux("kill-session", "-t", f"={name}")
            print(f"tmux のセッション {name} を閉じました。")
        forget_session(group, name)
    remove_environments(group)
    print("グループを止めました。続けるには agentrun group resume を実行します。")
    return 0
