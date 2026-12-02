"""Open a group chat: a job to run in, then one tmux session with the chat window and one window per model.

Runs on the login node (`agentrun group start` / `resume`). The three models are overseer sessions
started with agentrun itself (`agentrun overseer --overlap JOB`), each in its own tmux window, so
they keep a terminal like any interactive session. The moderator is a step of the same job; the
user's input pane is a plain process on the login node. They share the group folder, which is in the
shared folder but outside the overseer's workspace, so no session's container can reach it: the
windows' scripts run on the login node, and what `stop` cancels is read from it.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from . import chat
from .chat import Group, write_text
from .moderator import agentrun_modules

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
    agentrun_modules()
    import overseer  # agentrun's, on sys.path now

    shared = overseer.shared_dir()
    if shared is None:
        raise ValueError("グループチャットには共有フォルダが必要です。agentrun shared set DIR で設定してください"
                         "（parent と計算ノードから同じパスで見えるフォルダ）")
    return shared


def groups_parent() -> Path:
    """Where groups are made: the shared folder's groups/, which no container sees."""
    return chat.groups_parent(shared_folder())


def group_parents() -> list[Path]:
    """Where groups are found: groups/, then where earlier versions made them (overseer/groups/)."""
    shared = shared_folder()
    return [chat.groups_parent(shared), chat.legacy_parent(shared)]


def is_legacy(group: Group) -> bool:
    """A group made by an earlier version inside the overseer's workspace (writable from its sessions)."""
    try:
        return group.folder.resolve().parent == chat.legacy_parent(shared_folder()).resolve()
    except ValueError:
        return False


def open_folder(name: str, parent_fd: int) -> int:
    """A folder under PARENT_FD, refusing a link at its name (a container may have put one there)."""
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent_fd)


LEFT_SCRIPTS = (".sh", ".env")


def clear_legacy_scripts(shared: Path | None = None) -> int:
    """Remove the windows' scripts of the groups in overseer/groups/ (also .moved-NAME): versions up to
    v1.0.0 wrote the terminal's whole environment (tokens too) into them, inside the overseer's
    workspace, where every overseer session reads it. Running windows keep the script they opened.
    Each folder is opened without following links, so nothing outside overseer/groups/ is removed.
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
    """Clear the scripts left by earlier versions, and tell the user once (at the first command that finds them)."""
    try:
        removed = clear_legacy_scripts()
    except (ValueError, ImportError, SystemExit):
        return  # no shared folder (or agentrun is not loaded): no group to clear
    if removed:
        print(f"注意: 以前の版（v1.0.0 まで）で作ったグループの窓のスクリプト {removed} 個を消しました。"
              "これらには起動した端末の環境変数（GH_TOKEN などのトークンも）がそのまま書かれていて、"
              "監督セッションから読める場所（overseer/groups/*/windows/）にありました。"
              "そこにあったトークンや鍵は入れ替えてください。", file=sys.stderr)


def overseer_runs(shared: Path) -> Path:
    agentrun_modules()
    import overseer

    return overseer.workspace(shared) / ".agent-runs"


def is_overseer_run(run: Path, shared: Path) -> bool:
    """RUN is written as a run folder of the overseer (directly in its .agent-runs), as a launch writes it."""
    text = str(run)
    return (os.path.normpath(text) == text and run.parent == overseer_runs(shared)
            and not run.name.startswith(".") and run.name not in ("latest",))


def move_legacy(group: Group) -> Group:
    """Copy a group from overseer/groups/ to groups/ before running it again, taking only what checks
    out: the overseer sessions could write that folder, so the windows' scripts, the step files and
    the lines waiting in said/ are not carried over, a member's run is taken only from the overseer's
    run folder, and no line of the old record starts a new talk by itself. The old folder is renamed
    .moved-NAME, without the scripts."""
    settings = group.settings()  # checks the members
    state = group.state()  # normalised
    shared = shared_folder()
    parent = groups_parent()
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = parent / group.name
    number = 1
    while target.exists():
        number += 1
        target = parent / f"{group.name}-{number}"
    target.mkdir(mode=0o700)
    for sub in ("said", "members", "windows"):
        (target / sub).mkdir(mode=0o700)
    moved = Group(target)
    kept = {k: settings[k] for k in ("version", "members", "created_at") if k in settings}
    chat.write_json(target / "group.json", kept)
    moved.save_state(state)
    record = group.record
    entries = group.entries() if record.is_file() and not record.is_symlink() else []
    entries = [e for e in entries if e.get("who") in (*chat.AGENTS, "user", "moderator")
               and e.get("kind") in chat.KINDS and isinstance(e.get("text"), str)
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
    agentrun_modules()
    import hold

    return hold


# ---------------------------------------------------------------------------
# The job everything runs in
# ---------------------------------------------------------------------------

def local_backend() -> bool:
    """agentrun's local backend: the sessions and the moderator run on this machine, without Slurm."""
    return os.environ.get("AGENTRUN_BACKEND") == "local"


def choose_job(overlap: str, partition: str, yes: bool) -> str:
    """The job to run in: --overlap, else the hold job (made after asking when there is none).
    On the local backend there is none ("")."""
    if local_backend():
        if overlap or partition:
            raise ValueError("--overlap と --partition は Slurm 用です（ローカル版ではこのマシンで動かします）")
        return ""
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


def create_new(path: Path, text: str, mode: int) -> None:
    """Write a file that did not exist (whatever was at the name, link or file, is removed first)."""
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(text)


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
    command = shlex.quote(launcher())
    place = f" --overlap {job}" if job else ""  # no job on the local backend: this machine
    if resume_run is not None:
        start = f"_AGENTRUN_RESUME_CONFIRMED=1 {command} overseer resume {shlex.quote(resume_run.name)}{place}"
    else:
        # An overseer has no repository to push: the GitHub broker would only add a container.
        start = f"{command} overseer --agent {agent}{place} --no-gh-broker"
    body = [f"export AGENTRUN_RUN_DIR_FILE={shlex.quote(str(group.run_file(agent)))}",
            "export AGENTRUN_INBOX_QUIET=2",  # nobody types here as a rule: type the chat's turns soon
            f"sleep {delay}", start]
    return script(group, agent, body, "このセッションは終わりました。窓を閉じるには exit を入力します。")


def moderator_step_name(group: Group) -> str:
    """The Slurm step name of the group's moderator: `stop` checks it before cancelling the step."""
    return f"agentrun-group-{group.name}"[:120]


def moderator_script(group: Group, job: str) -> Path:
    moderate = f"{shlex.quote(str(TOOL))} moderate {shlex.quote(str(group.folder))} </dev/null"
    if job:
        body = [f"srun --jobid={job} --overlap --nodes=1 --ntasks=1 --cpus-per-task=1 "
                f"--job-name={shlex.quote(moderator_step_name(group))} {moderate}"]
    else:
        body = [moderate]  # local backend: a process on this machine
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


SESSION_MARK = "AGENTRUN_GROUP"  # in the tmux session's environment: the group folder it was opened for


def session_group(name: str) -> str | None:
    """The group folder a live tmux session was opened for; None when it has no mark (an earlier version)."""
    result = subprocess.run(["tmux", "show-environment", "-t", f"={name}", SESSION_MARK], capture_output=True, text=True)
    line = result.stdout.strip()
    if result.returncode or not line.startswith(SESSION_MARK + "="):
        return None
    return line[len(SESSION_MARK) + 1:]


def own_session(group: Group, name: str) -> bool:
    """The tmux session NAME is alive and is this group's. Names are reused (the first free one is
    taken), so a session of another group may have it now. An unmarked session counts only for a
    group made before the mark (still in overseer/groups/)."""
    if not session_alive(name):
        return False
    mark = session_group(name)
    if mark is None:
        return is_legacy(group)
    return mark == str(group.folder)


def open_windows(group: Group, job: str, resume: bool) -> str:
    name = session_name()
    chat = moderator_script(group, job)
    tmux("new-session", "-d", "-s", name, "-n", "chat", "bash " + shlex.quote(str(chat)))
    tmux("set-environment", "-t", f"={name}", SESSION_MARK, str(group.folder))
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

def start(members: list[str], lead: str, rounds: int, overlap: str, partition: str, yes: bool, attach_now: bool) -> int:
    require_tmux()
    parent = groups_parent()
    job = choose_job(overlap, partition, yes)
    group = Group.create(parent, members, lead, rounds)
    print(f"グループのフォルダ: {group.folder}")
    name = open_windows(group, job, resume=False)
    return attach(name, attach_now)


def step_of(run: Path, job: str = "") -> str:
    """JOB.STEP of a run's session, or "" while it is not known. The session can write these files
    (its live/ folder), so with JOB given only a step of that job (the group's) is taken."""
    try:
        found = (run / "live/slurm_job_id.txt").read_text().strip()
        step = (run / "live/slurm_step_id.txt").read_text().strip()
    except OSError:
        return ""
    if job and found != job:
        return ""
    return f"{found}.{step}" if found.isdigit() and step.isdigit() else ""


def other_job(run: Path, job: str) -> bool:
    """The run says it runs in a job other than the group's (its live/ is the session's to write)."""
    try:
        found = (run / "live/slurm_job_id.txt").read_text().strip()
    except OSError:
        return False
    return bool(found) and found != job


def moderator_step(group: Group) -> str:
    """The moderator's JOB.STEP (Slurm) or local:PID (local backend), checked against the group: a
    step of the group's job, or a process that is this group's moderator."""
    path = group.folder / "moderator.step"
    try:
        text = path.read_text().strip() if not path.is_symlink() else ""
    except OSError:
        return ""
    job = str(group.settings().get("job") or "")
    if re.fullmatch(r"\d+\.\d+", text):
        return text if not job or text.split(".")[0] == job else ""
    if text.startswith("local:") and text[6:].isdigit():
        try:
            words = Path(f"/proc/{text[6:]}/cmdline").read_bytes().split(b"\0")
        except OSError:
            return ""
        folder = group.folder.resolve()
        if b"moderate" in words and any(word.startswith(b"/") and Path(os.fsdecode(word)).resolve() == folder
                                        for word in words):
            return text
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
    """The run's Slurm step has ended, even if its launcher never cleaned up (its terminal was closed).
    A run of the local backend says itself whether it still runs on this machine."""
    if (run / "live/local_job.json").is_file():
        from common_util import local_state

        return local_state(run) != "running"
    try:
        job = (run / "live/slurm_job_id.txt").read_text().strip()
        step = (run / "live/slurm_step_id.txt").read_text().strip()
    except OSError:
        return False
    if not (job.isdigit() and step.isdigit()) or not shutil.which("squeue"):
        return False
    result = subprocess.run(["squeue", "-h", "--steps", "-j", job, "-o", "%i"], capture_output=True, text=True)
    if result.returncode:
        return "Invalid job id" in result.stderr  # the job itself has ended; other failures prove nothing
    return f"{job}.{step}" not in result.stdout.split()


def running_members(group: Group) -> list[str]:
    agentrun_modules()  # a group given by its folder has not loaded them yet
    from common_util import live

    return [agent for agent in group.members
            if (run := group.member_run(agent)) is not None and live(run) and not step_gone(run)]


def resume(group: Group, overlap: str, partition: str, yes: bool, attach_now: bool) -> int:
    require_tmux()
    settings = group.settings()
    if own_session(group, settings.get("tmux", "")) and (group.moderated() or running_members(group)):
        print(f"このグループはまだ動いています。tmux attach -t {settings['tmux']} で開きます。")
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
    return attach(name, attach_now)


MODERATOR_WAIT = 15  # seconds for the moderator to leave after SIGTERM, before the sessions are stopped


def moderator_names(group: Group) -> set[str]:
    """The step names a moderator of this group has: its own, or (started by an earlier version, so
    only for a group still in overseer/groups/) the name every group's moderator had."""
    return {moderator_step_name(group)} | ({"agentrun-group"} if is_legacy(group) else set())


def local_process_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def stop_moderator(group: Group, moderator: str) -> None:
    """End the moderator before the sessions: stopped while it waits for a model, it leaves the talk
    active (to be summed up on resume). Ending a session first would make the moderator mark that
    model absent, run the talk to its end with nobody left, and mark the question answered."""
    import time

    if not group.moderated():
        return
    pid = 0
    if moderator.startswith("local:"):
        pid = int(moderator[6:])
        try:
            os.kill(pid, 15)
        except ProcessLookupError:
            return
    elif moderator:
        name = step_name(moderator)
        if name not in moderator_names(group):
            print(f"司会のステップ {moderator} は、Slurm 上の名前（{name or 'なし'}）がこのグループの司会のものではないので、"
                  "止めませんでした（tmux の chat の窓で確かめてください）。")
            return
        subprocess.run(["scancel", "--signal=TERM", moderator], capture_output=True)
    else:
        print("このグループの司会を確かめられなかったので、司会は止めていません（tmux の chat の窓で確かめてください）。")
        return
    deadline = time.monotonic() + MODERATOR_WAIT
    while time.monotonic() < deadline and group.moderated() and not (pid and local_process_gone(pid)):
        time.sleep(0.2)
    if group.moderated() and not (pid and local_process_gone(pid)):
        print("司会がまだ止まっていませんが、セッションを止めます。")


def stop(group: Group, yes: bool, wait: float = 120) -> int:
    """End the group's moderator, then its sessions the way `agentrun hold cancel` does (their step
    ends and each launcher cleans up in its window), then close the tmux session. What a session's
    live/ says about its step is checked with Slurm (the step's job and name) before anything is
    cancelled: the session can write those files."""
    import time

    agentrun_modules()
    from common_util import live

    hold = None if local_backend() else hold_module()
    settings = group.settings()
    name = settings.get("tmux", "")
    job = str(settings.get("job") or "")
    alive = running_members(group)
    moderator = moderator_step(group)
    mine = own_session(group, name)
    if not alive and not group.moderated() and not mine:
        print("このグループは動いていません。")
        return 0
    if not yes:
        if not sys.stdin.isatty():
            raise ValueError("確認のため端末から実行するか、--yes を付けてください")
        answer = input(f"グループ {group.name} のセッション（{', '.join(alive) or 'なし'}）と司会を止めて、tmux の {name if mine else '（なし）'} を"
                       "閉じますか？ 会話は残り、agentrun group resume で続けられます [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("止めませんでした。")
            return 0
    stop_moderator(group, moderator)
    runs = [group.member_run(agent) for agent in alive]
    if is_legacy(group):
        # Made by an earlier version inside the overseer's workspace: members/*.run may have been
        # rewritten from a session, so only a run in the overseer's own run folder is stopped.
        shared = shared_folder()
        for run in [run for run in runs if not is_overseer_run(run, shared)]:
            print(f"{run} は監督セッションの run の置き場所の外なので止めませんでした（tmux の窓で確かめてください）")
            runs.remove(run)
    local_runs = [run for run in runs if (run / "live/local_job.json").is_file()]
    runs_on_slurm = []
    steps = {}
    for run in runs:
        if run in local_runs:
            continue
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
        runs_on_slurm.append(run)  # without a step yet, `hold cancel` takes it back from the hold job
    targets = local_runs + runs_on_slurm
    # Local sessions: their runner stops the whole session (TERM, then KILL after 30 s).
    for run in local_runs:
        subprocess.run([launcher(), "stop", str(run)], capture_output=True)
    # SIGTERM first: each session ends through its own traps (the overseer's reader service removes its
    # folder in /tmp). A plain scancel of a step kills at once; it is only the fallback.
    for run, step in steps.items():
        subprocess.run(["scancel", "--signal=TERM", step], capture_output=True)
    gentle = time.monotonic() + 10
    while time.monotonic() < gentle and any(live(run) and not step_gone(run) for run in targets):
        time.sleep(1)
    for run in runs_on_slurm:
        if live(run) and not step_gone(run):
            try:
                hold.cancel(run)
            except ValueError as error:
                print(f"止められませんでした: {error}")
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline and any(live(run) and not step_gone(run) for run in targets):
        time.sleep(1)
    while time.monotonic() < deadline and any(live(run) for run in targets):
        time.sleep(1)  # each launcher saves the conversation and removes its home
    left = [run.name for run in targets if live(run)]
    if left:
        print(f"後片付けが終わっていないセッションがあります: {', '.join(left)}（tmux の窓で確かめてください）")
    if own_session(group, name):
        tmux("kill-session", "-t", f"={name}")
        print(f"tmux のセッション {name} を閉じました。")
    elif session_alive(name):
        print(f"tmux のセッション {name} はこのグループのものではないので、閉じませんでした（名前は空いたものを使い回すため）。")
    remove_environments(group)
    print("グループを止めました。続けるには agentrun group resume を実行します。")
    return 0
