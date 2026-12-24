"""procwatch: start long-running processes detached, and know for sure when and how they ended.

  procwatch start NAME [--log FILE] [--ram 8G | --ram-limit 8G] [--gpu auto|N] -- COMMAND [ARGS...]
  procwatch run [--name NAME] [--detach-after SECONDS] [--ram 8G | --ram-limit 8G] [--gpu auto|N] -- COMMAND [ARGS...]
  procwatch list [--running]
  procwatch status NAME
  procwatch tail NAME [-n LINES]
  procwatch wait [NAME...] [--timeout SECONDS]
  procwatch stop NAME [--signal TERM] [--grace SECONDS]
  procwatch hook stop [--on-stop block|off]   # Stop hook for Claude Code, Codex and Antigravity
  procwatch hook pretool                      # PreToolUse hook: refuse background launches
  procwatch hooks show [AGENT]                # hook settings to add to an agent CLI
  procwatch prompt                            # the instructions for agents
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import resources, store
from .shellscan import backgrounding, only_procwatch, pretool_denial  # noqa: F401 - keep the original CLI imports
from .store import describe, finished, status

GUIDE = Path(__file__).with_name("AGENT_GUIDE.md")
TIMEOUT_EXIT = 124  # like timeout(1): the wait ended before the process did
LIMIT_EXIT = 125  # an intercepted TERM must not turn a memory stop into a successful run
PACKAGE_ROOT = str(Path(__file__).resolve().parent.parent)


def out(text: str = "") -> None:
    print(text, flush=True)


# ---------------------------------------------------------------------------
# start and the detached supervisor
# ---------------------------------------------------------------------------

def interactive_parent() -> bool:
    return (os.environ.get("AGENTRUN_ROLE") in ("orchestrator", "worker")
            and bool(os.environ.get("PROCWATCH_NOTIFY_INBOX")))


def next_step(name: str) -> str:
    if interactive_parent():
        check = "agent-delegate process" if os.environ["AGENTRUN_ROLE"] == "orchestrator" else "procwatch status"
        return f"確認は {check} {name} ／ 独立作業がなければ応答を終えて通知を待ちます。通知経路の不調時のみ agent-delegate wait-any --timeout 300 を単独で前面実行"
    return f"確認は procwatch status {name} ／ 待つ場合は procwatch wait {name} --timeout 540"


def start(name: str, command: list[str], log: str | None, request: resources.Request = resources.Request()) -> int:
    record = launch(name, command, log, request)
    if record.get("error"):
        out(f"{name} を起動できませんでした: {record['error']}")
        mark_seen(record, status(record))
        return 1
    out(f"開始しました: {name}（pid {record['pid']}）")
    out(f"ログ: {record['log']}")
    out(next_step(name))
    return 0


def launch(name: str, command: list[str], log: str | None, request: resources.Request = resources.Request()) -> dict:
    """Start the detached supervisor and return the record once the command has a pid (or failed)."""
    store.check_name(name)
    if not command:
        raise ValueError("実行するコマンドを -- のあとに書いてください（例: procwatch start train -- python train.py）")
    if request.ram_limit:
        resources.check_monitor()
    # A denied launch must leave earlier runs and custom logs untouched. In a shared
    # allocation even an undeclared request checks whether new work can start.
    with resources.reserve(request.ram_limit or request.ram, request.gpu) as (fds, overrides):
        _spawn(name, command, log, request, fds, overrides)
    deadline = time.time() + 10
    record = store.read(name) or {}
    while record.get("pid") is None and record.get("exit_code") is None and time.time() < deadline:
        time.sleep(0.05)
        record = store.read(name) or {}
    if record.get("pid") is None and record.get("exit_code") is None:
        raise RuntimeError(f"{name} を起動できたか確認できません（10 秒待ちました）。procwatch status {name} で確かめてください。")
    return record


def _spawn(name: str, command: list[str], log: str | None, request: resources.Request,
           fds: tuple[int, ...], overrides: dict[str, str]) -> None:
    previous = store.read(name)
    if previous:
        state = status(previous)
        if not finished(state):
            raise ValueError(f"{name} は既に使われています（{describe(previous, state)}）。別の名前にするか、"
                             f"procwatch stop {name} で止めてください。")
        keep_old(previous)
    directory = store.state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    log_path = Path(log).expanduser().resolve() if log else (directory / f"{name}.log").resolve()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_bytes(b"")
    record = {"name": name, "command": command, "cwd": os.getcwd(), "log": str(log_path),
              "host": socket.gethostname(), "started_at": store.now_text(), "started_epoch": time.time(),
              "seen": False}
    if request.ram or request.ram_limit:
        record["ram_bytes"] = request.ram_limit or request.ram
    if request.ram_limit:
        record["ram_limit_bytes"] = request.ram_limit
    if request.gpu is not None:
        record["gpu"] = request.gpu
    store.write(record)
    env = dict(os.environ, PROCWATCH_DIR=str(directory.resolve()),
               PYTHONPATH=os.pathsep.join(filter(None, [PACKAGE_ROOT, os.environ.get("PYTHONPATH")])))
    env.update(overrides)
    monitor = "report" if request.ram or request.ram_limit else "idle"
    try:
        subprocess.Popen([sys.executable, "-m", "agent_procwatch", "_supervise", name,
                          str(request.ram_limit or 0), monitor, *map(str, fds)], env=env, pass_fds=fds,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)
    except (OSError, ValueError) as error:
        store.update(name, exit_code=127, error=str(error), ended_at=store.now_text(), ended_epoch=time.time())
        raise


def auto_name(command: list[str]) -> str:
    """A readable unused name from the command: `uv run python eval.py --x` gives eval-HHMMSS."""
    skip = {"python", "python3", "uv", "run", "bash", "sh", "env", "exec", "time", "nice", "srun"}
    tokens = [t for word in command for t in word.split()]
    base = next((Path(t).stem for t in tokens if not t.startswith("-") and "=" not in t and Path(t).stem not in skip), "run")
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-.")[:40] or "run"
    name = f"{base}-{time.strftime('%H%M%S')}"
    candidate, number = name, 2
    while store.read(candidate):
        candidate, number = f"{name}-{number}", number + 1
    return candidate


def run(name: str | None, command: list[str], log: str | None, detach_after: float,
        request: resources.Request = resources.Request()) -> int:
    """Run in the foreground, showing the output; still running after DETACH_AFTER seconds, leave it to procwatch."""
    if not command:
        raise ValueError("実行するコマンドを -- のあとに書いてください（例: procwatch run -- python eval.py）")
    name = name or auto_name(command)
    record = launch(name, command, log, request)
    if record.get("error"):
        out(f"起動できませんでした: {record['error']}")
        mark_seen(record, status(record))
        return 127
    deadline = time.time() + detach_after
    position = 0

    def follow():
        nonlocal position
        try:
            with open(record["log"], "rb") as stream:
                stream.seek(position)
                chunk = stream.read()
        except OSError:
            return
        if chunk:
            position += len(chunk)
            sys.stdout.write(chunk.decode("utf-8", errors="replace"))
            sys.stdout.flush()

    while True:
        follow()
        current = store.read(name) or record
        state = status(current)
        if finished(state):
            time.sleep(0.1)
            follow()
            store.update(name, seen=True)
            if state == "exited":
                return int(current["exit_code"])
            if state == "killed":
                out(f"procwatch: シグナル {current['signal']} で停止しました")
                return 128 + int(current["signal"])
            out("procwatch: 終了の記録がないまま、プロセスが見つからなくなりました")
            return 1
        if time.time() >= deadline:
            out()
            out(f"procwatch: {detach_after:g} 秒たってもまだ実行中なので、止めずに記録に引き継ぎました: {name}")
            out(f"procwatch: {next_step(name)} ／ ログ: {record['log']}")
            return TIMEOUT_EXIT
        time.sleep(0.5)


def keep_old(record: dict) -> None:
    """Move a finished record (and its default log) aside so a name can be reused."""
    directory = store.state_dir() / store.OLD
    directory.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(record.get("started_epoch") or time.time()))
    path = store.record_path(record["name"])
    default_log = store.state_dir() / f"{record['name']}.log"
    if record.get("log") and Path(record["log"]) == default_log.resolve() and default_log.exists():
        moved = directory / f"{record['name']}-{stamp}.log"
        default_log.replace(moved)
        record = dict(record, log=str(moved.resolve()))
    (directory / f"{record['name']}-{stamp}.json").write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n")
    path.unlink(missing_ok=True)


def supervise(name: str, ram_limit: int = 0, fds: tuple[int, ...] = (), report: bool = False) -> int:
    """Run the command, then record how it ended. Runs detached from the agent's tool call."""
    try:
        outcome = _execute(name, ram_limit, fds[0] if report and fds else None)
    finally:
        # Release before publishing the result or waiting for notification delivery.
        for fd in fds:
            os.close(fd)
    if outcome is None:
        return 1
    finish(name, **outcome)
    return 0


def _execute(name: str, ram_limit: int, report_fd: int | None) -> dict | None:
    record = store.read(name)
    if not record:
        return None
    me = os.getpid()
    store.update(name, supervisor_pid=me, supervisor_ticks=store.start_ticks(me))
    child = None

    def forward(signum, _frame):
        # agentrun's cleanup or a plain kill of the supervisor: pass it on, keep waiting to record it.
        if child is not None and child.returncode is None:
            try:
                os.killpg(child.pid, signum)
            except ProcessLookupError:
                pass

    signal.signal(signal.SIGTERM, forward)
    signal.signal(signal.SIGINT, forward)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    with open(record["log"], "ab", buffering=0) as log:
        try:
            child = subprocess.Popen(record["command"], cwd=record.get("cwd") or None, stdin=subprocess.DEVNULL,
                                     stdout=log, stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
        except OSError as error:
            log.write(f"procwatch: 起動できませんでした: {error}\n".encode())
            return {"exit_code": 127, "error": str(error)}
        store.update(name, pid=child.pid, pgid=child.pid, pid_ticks=store.start_ticks(child.pid))
        code, exceeded = resources.wait(child, ram_limit, report_fd)
        outcome = {"signal": -code} if code < 0 else {"exit_code": code}
        if exceeded is not None:
            outcome.update(ram_limit_exceeded=True, ram_observed_bytes=exceeded)
            if code == 0:
                outcome.update(exit_code=LIMIT_EXIT, command_exit_code=code)
            log.write(f"\nprocwatch: --ram-limit 超過で停止（PSS {exceeded} > {ram_limit} bytes）\n".encode())
        return outcome


NOTIFY_GRACE = 3.0  # `procwatch run` marks a result seen within half a second, `procwatch wait` within two


def finish(name: str, **outcome) -> None:
    """Record the exit, then tell the agent's session (PROCWATCH_NOTIFY_INBOX: an agentrun run's inbox).

    Skipped when the agent already saw the result (`run` in the foreground, `wait`, `status`). The
    message is one JSON file, written as agentrun's runtime/agentrun/inbox.py expects; agentrun hands
    it to the agent through a hook or the idle session's relay.
    """
    # Reserve the ID in the exit record, before any delivery attempt. The session can check this
    # exact message even if a hook immediately moves it, without searching every past notification.
    stamp = time.time()
    box = os.environ.get("PROCWATCH_NOTIFY_INBOX")
    ident = None
    if box:
        try:
            ident = (time.strftime("%Y%m%dT%H%M%S", time.localtime(stamp)) + f"{int(stamp % 1 * 1e6):06d}-"
                     + os.urandom(3).hex())
        except OSError:
            pass  # still record the exit, the parent can recover a missing notice
    ended = store.update(name, **outcome, ended_at=store.now_text(), ended_epoch=stamp, notification_id=ident)
    if not ident:
        return
    time.sleep(NOTIFY_GRACE)
    record = store.read(name)
    if (not record or record.get("seen") or record.get("started_epoch") != ended.get("started_epoch")
            or record.get("ended_epoch") != ended.get("ended_epoch")):
        # Reusing the name during the grace period must not announce the new job as finished.
        return
    if record.get("error"):
        how = f"起動できませんでした（{record['error']}）"
    elif record.get("signal") is not None:
        how = f"シグナル {record['signal']} で停止しました"
    else:
        how = f"終了しました（exit {record.get('exit_code')}）"
    if record.get("ram_limit_exceeded"):
        how += "（--ram-limit 超過）"
    text = f"プロセス {name} が{how}。ログ: {record.get('log')}"
    directory = Path(box)
    try:
        if directory.is_symlink() or not directory.parent.is_dir() or directory.parent.is_symlink():
            return
        directory.mkdir(exist_ok=True)
        now = time.time()
        message = {"id": ident, "kind": "process", "text": text, "created_at": now, "from": "procwatch", "process": name}
        message.update({key: record[key] for key in ("exit_code", "signal", "started_epoch", "ended_epoch") if key in record})
        temporary = directory / f".tmp-{os.getpid()}-{ident}.json"
        temporary.write_text(json.dumps(message, ensure_ascii=False), encoding="utf-8")
        temporary.replace(directory / f"{ident}.json")
    except OSError:
        pass  # a notice is a convenience; the record above is what counts


# ---------------------------------------------------------------------------
# looking at processes
# ---------------------------------------------------------------------------

def need(name: str) -> dict:
    record = store.read(name)
    if not record:
        known = ", ".join(r["name"] for r in store.records()) or "なし"
        raise ValueError(f"{name} という記録はありません（記録: {known}。場所: {store.state_dir()}）")
    return record


def mark_seen(record: dict, state: str) -> None:
    if finished(state) and not record.get("seen"):
        store.update(record["name"], seen=True)


def show_list(running_only: bool) -> int:
    found = [(r, status(r)) for r in store.records()]
    if running_only:
        found = [(r, s) for r, s in found if s == "running"]
    if not found:
        out("記録されたプロセスはありません。" if not running_only else "実行中のプロセスはありません。")
        return 0
    for record, state in found:
        out(describe(record, state))
    return 0


def show_status(name: str) -> int:
    record = need(name)
    state = status(record)
    out(describe(record, state))
    out(f"コマンド: {shlex.join(record.get('command') or [])}")
    out(f"作業フォルダ: {record.get('cwd')}")
    out(f"開始: {record.get('started_at')}" + (f" ／ 終了: {record['ended_at']}" if record.get("ended_at") else ""))
    if record.get("pid"):
        out(f"pid: {record['pid']}（ホスト {record.get('host')}）")
    last = store.tail(record.get("log"), 10)
    if last:
        out("ログの最後の 10 行:")
        out(last)
    mark_seen(record, state)
    return 0


def show_tail(name: str, lines: int) -> int:
    record = need(name)
    state = status(record)
    text = store.tail(record.get("log"), lines)
    out(text if text else "（ログはまだ空です）")
    out(f"-- {describe(record, state)}")
    mark_seen(record, state)
    return 0


def wait(names: list[str], timeout: float | None) -> int:
    if names:
        targets = [need(name)["name"] for name in names]
    else:
        targets = [r["name"] for r in store.records() if status(r) == "running"]
        if not targets:
            out("実行中のプロセスはありません。")
            return 0
    if timeout is None and interactive_parent():
        timeout = 300
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        current = [(store.read(name) or {"name": name}) for name in targets]
        states = [status(r) for r in current]
        if all(finished(s) or s == "elsewhere" for s in states):
            break
        if deadline is not None and time.monotonic() >= deadline:
            for record, state in zip(current, states):
                out(describe(record, state))
                if finished(state):
                    mark_seen(record, state)
            again = ("応答を終えて通知を待てます。通知経路の不調時のみ agent-delegate wait-any --timeout 300 を単独で前面実行してください。"
                     if interactive_parent() else "続けて待つなら、同じ wait をもう一度実行してください。")
            out(f"待ち時間（{timeout:g} 秒）が過ぎました。まだ実行中のものがあります。" + again)
            return TIMEOUT_EXIT
        time.sleep(2 if deadline is None else max(0.05, min(2, deadline - time.monotonic())))
    for record, state in zip(current, states):
        out(describe(record, state))
        last = store.tail(record.get("log"), 15)
        if last:
            out(last)
        mark_seen(record, state)
    return 0


def stop(name: str, signame: str, grace: float) -> int:
    record = need(name)
    state = status(record)
    if state != "running":
        out(describe(record, state))
        return 0
    signum = getattr(signal, "SIG" + signame.upper().removeprefix("SIG"), None)
    if not isinstance(signum, int):
        raise ValueError(f"知らないシグナルです: {signame}")
    target = record.get("pgid") or record.get("pid")
    if target is None:
        raise ValueError(f"{name} はまだ起動の途中です。少し待ってからもう一度実行してください。")
    try:
        os.killpg(target, signum)
    except ProcessLookupError:
        pass
    deadline = time.time() + grace
    while time.time() < deadline and status(store.read(name) or record) == "running":
        time.sleep(0.2)
    if status(store.read(name) or record) == "running":
        try:
            os.killpg(target, signal.SIGKILL)
        except ProcessLookupError:
            pass
        deadline = time.time() + 5
        while time.time() < deadline and status(store.read(name) or record) == "running":
            time.sleep(0.2)
    record = store.read(name) or record
    out(describe(record))
    mark_seen(record, status(record))
    return 0


# ---------------------------------------------------------------------------
# agent integration
# ---------------------------------------------------------------------------

def in_scope(record: dict, cwd: str) -> bool:
    """PROCWATCH_SCOPE=all: every record; otherwise processes started in or under the agent's folder."""
    if os.environ.get("PROCWATCH_SCOPE", "cwd") == "all":
        return True
    started = record.get("cwd") or ""
    try:
        here, there = Path(cwd).resolve(), Path(started).resolve()
    except (OSError, ValueError):
        return False
    return there == here or here in there.parents


def stop_hook(on_stop: str | None) -> int:
    """Keep an unattended agent working while its processes run, or before it read their results."""
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        payload = {}
    payload = payload if isinstance(payload, dict) else {}
    antigravity = "hookEventName" in payload  # agy's camelCase payload and answer
    mode = on_stop or os.environ.get("PROCWATCH_ON_STOP") or "off"
    reason = None
    if mode == "block":
        cwd = payload.get("cwd") or os.getcwd()
        found = [(r, status(r)) for r in store.records() if in_scope(r, cwd)]
        running = [r for r, s in found if s == "running"]
        unseen = [(r, s) for r, s in found if finished(s) and not r.get("seen") and not r.get("reminded")]
        if running:
            names = " ".join(r["name"] for r in running)
            reason = ("Processes you started with procwatch are still running: "
                      + "; ".join(describe(r, "running") for r in running)
                      + ". This session is set up to wait for its processes, so it cannot end while they run, "
                        "whatever earlier instructions said about when to stop"
                      + f". Run `procwatch wait {names} --timeout 540` now (repeat while it reports "
                        "they are still running), then check the results and continue your task. If a process is "
                        "no longer needed, stop it with `procwatch stop NAME`.")
        elif unseen:
            for record, _state in unseen:
                store.update(record["name"], reminded=True)  # asked once; never hold the agent over it again
            reason = ("These processes ended but you have not looked at their results: "
                      + "; ".join(describe(r, s) for r, s in unseen)
                      + ". Check them with `procwatch status NAME` (the exit code decides success) before you finish.")
    if antigravity:
        print(json.dumps({"decision": "continue", "reason": reason}, ensure_ascii=False) if reason else "{}")
    elif reason:
        print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
    return 0


def pretool_hook() -> int:
    """Refuse commands that leave a process running behind the tool call; point to procwatch start."""
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        payload = {}
    payload = payload if isinstance(payload, dict) else {}
    antigravity = "hookEventName" in payload
    if antigravity:
        call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        args = call.get("args") if isinstance(call.get("args"), dict) else {}
        command = args.get("CommandLine", args.get("command", "")) if call.get("name") == "run_command" else ""
        background_flag = False
    else:
        tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        command = tool_input.get("command")
        background_flag = bool(tool_input.get("run_in_background"))
    reason = None
    if os.environ.get("PROCWATCH_GUARD", "deny") != "off" and command:
        found = pretool_denial(command, background_flag)
        if found:
            reason = (f"Background launches ({found}) are not allowed here: the process would run with no record of "
                      "its log, pid or exit code. Start it with `procwatch start NAME -- COMMAND` instead (wrap "
                      "pipes or && in bash -c '...'), then check it with `procwatch status NAME` or wait with "
                      "`procwatch wait NAME --timeout 540`. If you only wanted to avoid your tool's time limit, use "
                      "`procwatch run -- COMMAND`: it runs in the foreground and hands the process over to procwatch "
                      "if it is still running after 100 seconds.")
    if antigravity:
        print(json.dumps({"decision": "deny", "reason": reason} if reason else {"decision": "allow"}, ensure_ascii=False))
        return 0
    if reason:
        print(reason, file=sys.stderr)
        return 2  # Claude Code and Codex: exit status 2 blocks the call and shows stderr to the model
    return 0


def hooks_show(agent: str | None) -> int:
    command = shutil.which("procwatch") or shlex.quote(str(Path(PACKAGE_ROOT) / "bin/procwatch"))
    hook = f"{command} hook stop --on-stop block"
    guard = f"{command} hook pretool"
    snippets = {
        "claude": ("Claude Code: ~/.claude/settings.json（またはプロジェクトの .claude/settings.json）の \"hooks\" に足す",
                   {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": guard}]}],
                              "Stop": [{"hooks": [{"type": "command", "command": hook}]}]}}),
        "codex": ("Codex: ~/.codex/hooks.json に足す（初回に信頼を確認されます）",
                  {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": guard, "timeout": 30}]}],
                             "Stop": [{"hooks": [{"type": "command", "command": hook, "timeout": 30}]}]}}),
        "antigravity": ("Antigravity: ~/.gemini/config/hooks.json に足す",
                        {"procwatch": {"PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": guard, "timeout": 30}]}],
                                       "Stop": [{"type": "command", "command": hook, "timeout": 30}]}}),
    }
    if agent and agent not in snippets:
        raise ValueError(f"エージェントは claude / codex / antigravity のどれかです: {agent}")
    for key in [agent] if agent else list(snippets):
        title, value = snippets[key]
        out(f"# {title}")
        out(json.dumps(value, ensure_ascii=False, indent=2))
        out()
    out("# PreToolUse（hook pretool）は、nohup や末尾の & などのバックグラウンド起動を拒み、procwatch start を案内します（PROCWATCH_GUARD=off で無効）。対話でも使えます。")
    out("# Stop（hook stop --on-stop block）は、実行中のプロセスがある間はエージェントを終わらせずに待たせます。人が見ていない実行（claude -p、codex exec など）向けです。")
    out("# 対話で使うセッションに Stop を入れると、プロセスが終わるまで返答が返ってこなくなるので、PreToolUse だけにしてください。")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["_supervise"] and len(argv) >= 2:
        return supervise(argv[1], int(argv[2]) if len(argv) > 2 else 0, tuple(map(int, argv[4:])),
                         report=argv[3:4] == ["report"])
    command: list[str] = []
    if "--" in argv:
        index = argv.index("--")
        argv, command = argv[:index], argv[index + 1:]
    parser = argparse.ArgumentParser(prog="procwatch", description=__doc__.split("\n")[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    p = sub.add_parser("start", help="コマンドを切り離して起動し、記録する（コマンドは -- のあと）")
    p.add_argument("name")
    p.add_argument("--log", help="ログの書き出し先（既定: 記録フォルダの NAME.log）")
    resources.add_arguments(p)
    p = sub.add_parser("run", help="前面で実行し、長引いたら止めずに記録へ引き継ぐ（コマンドは -- のあと）")
    p.add_argument("--name", help="記録の名前（既定: コマンドから作る）")
    p.add_argument("--log", help="ログの書き出し先（既定: 記録フォルダの NAME.log）")
    resources.add_arguments(p)
    p.add_argument("--detach-after", type=float, default=float(os.environ.get("PROCWATCH_DETACH_AFTER", "100")),
                   help="この秒数を過ぎても終わらなければ引き継ぐ（既定 100。終了コード 124）")
    p = sub.add_parser("list", help="記録したプロセスの一覧")
    p.add_argument("--running", action="store_true", help="実行中のものだけ")
    p = sub.add_parser("status", help="1 つのプロセスの詳しい状態")
    p.add_argument("name")
    p = sub.add_parser("tail", help="ログの最後")
    p.add_argument("name")
    p.add_argument("-n", "--lines", type=int, default=40)
    p = sub.add_parser("wait", help="終わるまで待つ（名前を省くと、実行中のすべて）")
    p.add_argument("names", nargs="*")
    p.add_argument("--timeout", type=float, help="最長の待ち時間（秒）。agentrun の対話中の親は既定300秒。過ぎたら終了コード 124")
    p = sub.add_parser("stop", help="止める（プロセスグループにシグナルを送る）")
    p.add_argument("name")
    p.add_argument("--signal", default="TERM")
    p.add_argument("--grace", type=float, default=10, help="この秒数で終わらなければ SIGKILL")
    p = sub.add_parser("hook", help="エージェントの CLI から呼ばれるフック")
    p.add_argument("event", choices=("stop", "pretool"))
    p.add_argument("--on-stop", choices=("block", "off"), help="既定は環境変数 PROCWATCH_ON_STOP、なければ off")
    p = sub.add_parser("hooks", help="エージェントの CLI に足すフックの設定を表示")
    p.add_argument("what", choices=("show",))
    p.add_argument("agent", nargs="?")
    sub.add_parser("prompt", help="エージェント向けの使い方（AGENTS.md などに貼る文）")
    options = parser.parse_args(argv)
    if command and options.action not in ("start", "run"):
        parser.error("-- のあとのコマンドは start と run だけで使います")
    if options.action in ("start", "run"):
        request = resources.Request(options.ram, options.gpu, options.ram_limit)
        if options.action == "start":
            return start(options.name, command, options.log, request)
        if not math.isfinite(options.detach_after) or options.detach_after <= 0:
            parser.error("--detach-after は 0 より大きくしてください")
        return run(options.name, command, options.log, options.detach_after, request)
    if options.action == "list":
        return show_list(options.running)
    if options.action == "status":
        return show_status(options.name)
    if options.action == "tail":
        return show_tail(options.name, options.lines)
    if options.action == "wait":
        if options.timeout is not None and (not math.isfinite(options.timeout) or options.timeout < 0):
            parser.error("--timeout は 0 以上です")
        return wait(options.names, options.timeout)
    if options.action == "stop":
        return stop(options.name, options.signal, options.grace)
    if options.action == "hook":
        try:
            return stop_hook(options.on_stop) if options.event == "stop" else pretool_hook()
        except Exception as error:  # noqa: BLE001 - a broken record must never stop the agent's turn
            print(f"procwatch hook: {error}", file=sys.stderr)
            return 0
    if options.action == "hooks":
        return hooks_show(options.agent)
    out(GUIDE.read_text(encoding="utf-8").rstrip())
    return 0


def entry() -> None:
    try:
        sys.exit(main())
    except (ValueError, RuntimeError, OSError) as error:
        print(f"procwatch: {error}", file=sys.stderr)
        sys.exit(2)
