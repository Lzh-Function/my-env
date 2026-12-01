"""Open a group chat: a job to run in, then one tmux session with the chat window and one window per model.

Runs on the login node (`agentrun group start` / `resume`). The three models are overseer sessions
started with agentrun itself (`agentrun overseer --overlap JOB`), each in its own tmux window, so
they keep a terminal like any interactive session. The moderator is a step of the same job; the
user's input pane is a plain process on the login node. They share the group folder.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from .chat import Group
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


def groups_parent() -> Path:
    agentrun_modules()
    import overseer  # agentrun's, on sys.path now

    shared = overseer.shared_dir()
    if shared is None:
        raise ValueError("グループチャットには共有フォルダが必要です。agentrun shared set DIR で設定してください"
                         "（parent と計算ノードから同じパスで見えるフォルダ）")
    return overseer.workspace(shared) / "groups"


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
    """This terminal's environment for a window: a running tmux server keeps the environment it
    started with (perhaps inside an old allocation), so its Slurm variables are dropped first."""
    lines = ["for _name in $(compgen -e); do case \"$_name\" in SLURM_*|SRUN_*|SBATCH_*|SALLOC_*) unset \"$_name\" ;; esac; done"]
    values = {k: v for k, v in os.environ.items() if k not in LOCAL_ENV and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k)}
    values.update(extra)
    lines += [f"export {key}={shlex.quote(value)}" for key, value in sorted(values.items())]
    return lines


def script(group: Group, name: str, body: list[str], after: str) -> Path:
    path = group.windows / f"{name}.sh"
    lines = ["#!/usr/bin/env bash", *environment_lines({"AGENTRUN_GROUP": str(group.folder)}), *body,
             f"printf '\\n%s\\n' {shlex.quote(after)}", 'exec "${SHELL:-/bin/bash}"', ""]
    path.write_text("\n".join(lines))
    path.chmod(0o700)
    return path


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


def moderator_script(group: Group, job: str) -> Path:
    moderate = f"{shlex.quote(str(TOOL))} moderate {shlex.quote(str(group.folder))} </dev/null"
    if job:
        body = [f"srun --jobid={job} --overlap --nodes=1 --ntasks=1 --cpus-per-task=1 --job-name=agentrun-group {moderate}"]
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


def open_windows(group: Group, job: str, resume: bool) -> str:
    name = session_name()
    chat = moderator_script(group, job)
    tmux("new-session", "-d", "-s", name, "-n", "chat", "bash " + shlex.quote(str(chat)))
    pane = tmux("split-window", "-v", "-P", "-F", "#{pane_id}", "-t", f"{name}:chat", "-l", str(INPUT_LINES),
                "bash " + shlex.quote(str(input_script(group)))).strip()
    for index, agent in enumerate(group.members):
        run = group.member_run(agent) if resume else None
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


def step_of(run: Path) -> str:
    """JOB.STEP of a run's session, or "" while it is not known."""
    try:
        job = (run / "live/slurm_job_id.txt").read_text().strip()
        step = (run / "live/slurm_step_id.txt").read_text().strip()
    except OSError:
        return ""
    return f"{job}.{step}" if job.isdigit() and step.isdigit() else ""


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
    from common_util import live

    return [agent for agent in group.members
            if (run := group.member_run(agent)) is not None and live(run) and not step_gone(run)]


def resume(group: Group, overlap: str, partition: str, yes: bool, attach_now: bool) -> int:
    require_tmux()
    settings = group.settings()
    if session_alive(settings.get("tmux", "")) and (group.moderated() or running_members(group)):
        print(f"このグループはまだ動いています。tmux attach -t {settings['tmux']} で開きます。")
        return 1
    if group.moderated():
        raise ValueError("このグループの司会がまだ動いています（別の端末の tmux かもしれません）。止めてから再開してください")
    alive = running_members(group)
    if alive:
        raise ValueError(f"このグループのセッションがまだ動いています: {', '.join(alive)}。"
                         "agentrun group stop で止めてから再開してください")
    missing = [agent for agent in group.members if group.member_run(agent) is None]
    if missing:
        print(f"前の会話がないので、新しく起動します: {', '.join(missing)}")
    job = choose_job(overlap, partition, yes)
    state = group.state()
    state["absent"] = []
    group.save_state(state)
    name = open_windows(group, job, resume=True)
    return attach(name, attach_now)


def stop(group: Group, yes: bool, wait: float = 120) -> int:
    """End the group's sessions the way `agentrun hold cancel` does (their step ends and each launcher
    cleans up in its window), end the moderator's step, then close the tmux session."""
    import time

    from common_util import live

    hold = None if local_backend() else hold_module()
    settings = group.settings()
    name = settings.get("tmux", "")
    alive = running_members(group)
    moderator = (group.folder / "moderator.step").read_text().strip() if (group.folder / "moderator.step").exists() else ""
    if not alive and not group.moderated() and not session_alive(name):
        print("このグループは動いていません。")
        return 0
    if not yes:
        if not sys.stdin.isatty():
            raise ValueError("確認のため端末から実行するか、--yes を付けてください")
        answer = input(f"グループ {group.name} のセッション（{', '.join(alive) or 'なし'}）と司会を止めて、tmux の {name or '（なし）'} を"
                       "閉じますか？ 会話は残り、agentrun group resume で続けられます [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("止めませんでした。")
            return 0
    runs = [group.member_run(agent) for agent in alive]
    local_runs = [run for run in runs if (run / "live/local_job.json").is_file()]
    runs_on_slurm = [run for run in runs if run not in local_runs]
    # Local sessions: their runner stops the whole session (TERM, then KILL after 30 s).
    for run in local_runs:
        subprocess.run([launcher(), "stop", str(run)], capture_output=True)
    if moderator.startswith("local:") and moderator[6:].isdigit() and group.moderated():
        try:
            os.kill(int(moderator[6:]), 15)
        except ProcessLookupError:
            pass
    # SIGTERM first: each session ends through its own traps (the overseer's reader service removes its
    # folder in /tmp). A plain scancel of a step kills at once; it is only the fallback.
    for run in runs_on_slurm:
        step = step_of(run)
        if step:
            subprocess.run(["scancel", "--signal=TERM", step], capture_output=True)
    if re.fullmatch(r"\d+\.\d+", moderator) and group.moderated():
        subprocess.run(["scancel", "--signal=TERM", moderator], capture_output=True)
    gentle = time.monotonic() + 10
    while time.monotonic() < gentle and any(live(run) and not step_gone(run) for run in runs):
        time.sleep(1)
    for run in runs_on_slurm:
        if live(run) and not step_gone(run):
            try:
                hold.cancel(run)
            except ValueError as error:
                print(f"止められませんでした: {error}")
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline and any(live(run) and not step_gone(run) for run in runs):
        time.sleep(1)
    while time.monotonic() < deadline and any(live(run) for run in runs):
        time.sleep(1)  # each launcher saves the conversation and removes its home
    left = [run.name for run in runs if live(run)]
    if left:
        print(f"後片付けが終わっていないセッションがあります: {', '.join(left)}（tmux の窓で確かめてください）")
    if session_alive(name):
        tmux("kill-session", "-t", f"={name}")
        print(f"tmux のセッション {name} を閉じました。")
    print("グループを止めました。続けるには agentrun group resume を実行します。")
    return 0
