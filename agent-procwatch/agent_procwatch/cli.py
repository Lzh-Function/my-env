"""procwatch: start long-running processes detached, and know for sure when and how they ended.

  procwatch start NAME [--log FILE] -- COMMAND [ARGS...]
  procwatch run [--name NAME] [--detach-after SECONDS] -- COMMAND [ARGS...]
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

from . import store
from .store import describe, finished, status

GUIDE = Path(__file__).with_name("AGENT_GUIDE.md")
TIMEOUT_EXIT = 124  # like timeout(1): the wait ended before the process did
PACKAGE_ROOT = str(Path(__file__).resolve().parent.parent)


def out(text: str = "") -> None:
    print(text, flush=True)


# ---------------------------------------------------------------------------
# start and the detached supervisor
# ---------------------------------------------------------------------------

def start(name: str, command: list[str], log: str | None) -> int:
    record = launch(name, command, log)
    if record.get("error"):
        out(f"{name} を起動できませんでした: {record['error']}")
        return 1
    out(f"開始しました: {name}（pid {record['pid']}）")
    out(f"ログ: {record['log']}")
    out(f"確認: procwatch status {name} ／ 待つ: procwatch wait {name} --timeout 540")
    return 0


def launch(name: str | None, command: list[str], log: str | None) -> dict:
    """Start the detached supervisor and return the record once the command has a pid (or failed).
    Without a name, one is made from the command (`run`)."""
    if name is not None:
        store.check_name(name)
    if not command:
        raise ValueError("実行するコマンドを -- のあとに書いてください（例: procwatch start train -- python train.py）")
    directory = store.state_dir()
    with store.names_locked():  # the check and the new record are one step for concurrent launches
        name = name or auto_name(command)
        previous = store.read(name)
        if previous is None and store.record_path(name).exists():
            set_broken_aside(name)  # a record that cannot be read was overwritten before as well
        if previous:
            state = status(previous)
            if not finished(state):
                raise ValueError(f"{name} は既に使われています（{describe(previous, state)}）。別の名前にするか、"
                                 f"procwatch stop {name} で止めてください。")
        log_path = Path(log).expanduser().resolve() if log else (directory / f"{name}.log").resolve()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        same_log = bool(previous) and Path(previous.get("log") or "") == log_path
        set_aside = keep_log(log_path, previous if same_log else None) if log else None
        if previous:
            keep_old(previous, log_path, set_aside)
        log_path.write_bytes(b"")
        record = {"name": name, "command": command, "cwd": os.getcwd(), "log": str(log_path),
                  "host": socket.gethostname(), "started_at": store.now_text(), "started_epoch": time.time(),
                  "seen": False}
        if not store.create(record):
            raise ValueError(f"{name} は既に使われています。別の名前にしてください。")
    if set_aside:
        out(f"procwatch: 前のログを {set_aside} に移しました")
    env = dict(os.environ, PROCWATCH_DIR=str(directory.resolve()),
               PYTHONPATH=os.pathsep.join(filter(None, [PACKAGE_ROOT, os.environ.get("PYTHONPATH")])))
    subprocess.Popen([sys.executable, "-m", "agent_procwatch", "_supervise", name], env=env,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)
    deadline = time.time() + 10
    record = store.read(name) or {}
    while record.get("pid") is None and record.get("exit_code") is None and time.time() < deadline:
        time.sleep(0.05)
        record = store.read(name) or {}
    if record.get("pid") is None and record.get("exit_code") is None:
        raise RuntimeError(f"{name} を起動できたか確認できません（10 秒待ちました）。procwatch status {name} で確かめてください。")
    return record


def auto_name(command: list[str]) -> str:
    """A readable unused name from the command: `uv run python eval.py --x` gives eval-HHMMSS."""
    skip = {"python", "python3", "uv", "run", "bash", "sh", "env", "exec", "time", "nice", "srun"}
    tokens = [t for word in command for t in word.split()]
    base = next((Path(t).stem for t in tokens if not t.startswith("-") and "=" not in t and Path(t).stem not in skip), "run")
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-._")[:40] or "run"  # a name starts with a letter or digit
    name = f"{base}-{time.strftime('%H%M%S')}"
    candidate, number = name, 2
    while store.record_path(candidate).exists():
        candidate, number = f"{name}-{number}", number + 1
    return candidate


def run(name: str | None, command: list[str], log: str | None, detach_after: float) -> int:
    """Run in the foreground, showing the output; still running after DETACH_AFTER seconds, leave it to procwatch."""
    if not command:
        raise ValueError("実行するコマンドを -- のあとに書いてください（例: procwatch run -- python eval.py）")
    record = launch(name, command, log)
    name = record["name"]
    if record.get("error"):
        out(f"起動できませんでした: {record['error']}")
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
            out(f"procwatch: 待つ: procwatch wait {name} --timeout 540 ／ 状態: procwatch status {name} ／ ログ: {record['log']}")
            return TIMEOUT_EXIT
        time.sleep(0.5)


def keep_old(record: dict, log: Path | None = None, moved_to: Path | None = None) -> None:
    """Move a finished record (and its default log) aside so a name can be reused. When its log was
    a --log file that was moved aside (LOG to MOVED_TO), the record kept in old/ points there."""
    directory = store.state_dir() / store.OLD
    directory.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(record.get("started_epoch") or time.time()))
    path = store.record_path(record["name"])
    default_log = store.state_dir() / f"{record['name']}.log"
    if record.get("log") and Path(record["log"]) == default_log.resolve() and default_log.exists():
        moved = directory / f"{record['name']}-{stamp}.log"
        default_log.replace(moved)
        record = dict(record, log=str(moved.resolve()))
    elif moved_to is not None and record.get("log") and Path(record["log"]) == log:
        record = dict(record, log=str(moved_to))
    (directory / f"{record['name']}-{stamp}.json").write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n")
    path.unlink(missing_ok=True)


def set_broken_aside(name: str) -> None:
    directory = store.state_dir() / store.OLD
    directory.mkdir(parents=True, exist_ok=True)
    try:
        store.record_path(name).replace(directory / f"{name}-unreadable-{time.strftime('%Y%m%d-%H%M%S')}.json")
    except OSError:
        pass


def keep_log(log: Path, record: dict | None) -> Path | None:
    """A log given with --log that already has something in it: moved aside next to itself
    (NAME.STAMP.log), so starting again does not empty it. Returns where it went."""
    try:
        if not log.is_file() or log.is_symlink() or log.stat().st_size == 0:
            return None
        when = (record or {}).get("started_epoch") or log.stat().st_mtime
    except OSError:
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(when))
    target, number = log.with_name(f"{log.stem}.{stamp}{log.suffix}"), 2
    while target.exists():
        target, number = log.with_name(f"{log.stem}.{stamp}-{number}{log.suffix}"), number + 1
    log.replace(target)
    return target


def supervise(name: str) -> int:
    """Run the command, then record how it ended. Runs detached from the agent's tool call."""
    record = store.read(name)
    if not record:
        return 1
    me = os.getpid()
    store.update(name, supervisor_pid=me, supervisor_ticks=store.start_ticks(me))
    child = None

    def forward(signum, _frame):
        # agentrun's cleanup or a plain kill of the supervisor: pass it on, keep waiting to record it.
        if child is not None:
            try:
                os.killpg(child.pid, signum)
            except ProcessLookupError:
                pass

    signal.signal(signal.SIGTERM, forward)
    signal.signal(signal.SIGINT, forward)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)

    def default_hangup():  # the supervisor ignores SIGHUP; the command must not inherit that
        signal.signal(signal.SIGHUP, signal.SIG_DFL)

    with open(record["log"], "ab", buffering=0) as log:
        try:
            child = subprocess.Popen(record["command"], cwd=record.get("cwd") or None, stdin=subprocess.DEVNULL,
                                     stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                                     preexec_fn=default_hangup)
        except OSError as error:
            log.write(f"procwatch: 起動できませんでした: {error}\n".encode())
            store.update(name, exit_code=127, error=str(error), ended_at=store.now_text(), ended_epoch=time.time())
            return 0
        store.update(name, pid=child.pid, pgid=child.pid, pid_ticks=store.start_ticks(child.pid))
        while True:
            try:
                code = child.wait()
                break
            except InterruptedError:
                continue
    ended = {"ended_at": store.now_text(), "ended_epoch": time.time()}
    store.update(name, **({"signal": -code} if code < 0 else {"exit_code": code}), **ended)
    notify(name)
    return 0


NOTIFY_GRACE = 3.0  # `procwatch run` marks a result seen within half a second, `procwatch wait` within two


def notify(name: str) -> None:
    """Tell the agent's session that a process ended (PROCWATCH_NOTIFY_INBOX: an agentrun run's inbox).

    Skipped when the agent already saw the result (`run` in the foreground, `wait`, `status`). The
    message is one JSON file, written as agentrun's runtime/agentrun/inbox.py expects; agentrun hands
    it to the agent at its next tool call or stop, or types it in once the idle session is quiet.
    """
    box = os.environ.get("PROCWATCH_NOTIFY_INBOX")
    if not box:
        return
    time.sleep(NOTIFY_GRACE)
    record = store.read(name)
    if not record or record.get("seen"):
        return
    if record.get("error"):
        how = f"起動できませんでした（{record['error']}）"
    elif record.get("signal") is not None:
        how = f"シグナル {record['signal']} で停止しました"
    else:
        how = f"終了しました（exit {record.get('exit_code')}）"
    text = f"プロセス {name} が{how}。ログ: {record.get('log')}"
    directory = Path(box)
    try:
        if directory.is_symlink() or not directory.parent.is_dir() or directory.parent.is_symlink():
            return
        directory.mkdir(exist_ok=True)
        now = time.time()
        ident = time.strftime("%Y%m%dT%H%M%S", time.localtime(now)) + f"{int(now % 1 * 1e6):06d}-" + os.urandom(3).hex()
        message = {"id": ident, "kind": "process", "text": text, "created_at": now, "from": "procwatch", "process": name}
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
    deadline = None if timeout is None else time.time() + timeout
    while True:
        current = [(store.read(name) or {"name": name}) for name in targets]
        states = [status(r) for r in current]
        if all(finished(s) or s == "elsewhere" for s in states):
            break
        if deadline is not None and time.time() >= deadline:
            for record, state in zip(current, states):
                out(describe(record, state))
                if finished(state):
                    mark_seen(record, state)
            out(f"待ち時間（{timeout:g} 秒）が過ぎました。まだ実行中のものがあります。続けて待つなら、同じ wait をもう一度実行してください。")
            return TIMEOUT_EXIT
        time.sleep(2 if deadline is None else max(0.05, min(2, deadline - time.time())))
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


# Ways to leave a process running after the tool call returns. The command is read the way a shell
# splits it (quotes, comments, operators), so an "&" inside quotes or a comment does not count,
# `2>&1`, `&>` and `&&` are not backgrounding, and `bash -c '...'` is read inside as well.
SHELLS = {"bash", "sh", "dash", "zsh", "ksh"}
OPERATOR_CHARS = set(";&|()<>\n")
NOT_BACKGROUND = ("&&", "&>>", "&>", ">&", "<&", "|&")  # and-list, redirections, pipe with stderr
DETACHERS = {"nohup": "nohup", "setsid": "setsid", "disown": "disown"}
TMUX_ARG_OPTIONS = set("cefFnstxy")  # options of tmux new-session that take a value
SCREEN_ARG_OPTIONS = set("ScptehL")
MAX_DEPTH = 4  # bash -c inside bash -c ...
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)  # VAR=value before a command


class Word(str):
    """A shell word with its quotes removed; quoted says whether any part of it was quoted, and
    assignment whether it starts with an unquoted NAME= (VAR=value, VAR="a b")."""
    quoted = False
    assignment = False


def shell_tokens(command: str) -> list:
    """Words (Word) and operators (plain str runs of ;&|()<> and newlines) of a shell command."""
    tokens: list = []
    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if c in " \t":
            i += 1
            continue
        if c == "#":  # a comment, up to the end of the line
            while i < n and command[i] != "\n":
                i += 1
            continue
        if c in OPERATOR_CHARS:
            j = i
            while j < n and command[j] in OPERATOR_CHARS:
                j += 1
            tokens.append(command[i:j])
            i = j
            continue
        text, quoted, start = [], False, i
        while i < n and command[i] not in " \t" and command[i] not in OPERATOR_CHARS:
            c = command[i]
            if c == "\\" and i + 1 < n:
                text.append(command[i + 1])
                quoted = True
                i += 2
            elif c == "'":
                end = command.find("'", i + 1)
                end = n if end < 0 else end
                text.append(command[i + 1:end])
                quoted, i = True, end + 1
            elif c == '"':
                j, part = i + 1, []
                while j < n and command[j] != '"':
                    if command[j] == "\\" and j + 1 < n and command[j + 1] in '"\\$`':
                        part.append(command[j + 1])
                        j += 2
                    else:
                        part.append(command[j])
                        j += 1
                text.append("".join(part))
                quoted, i = True, j + 1
            else:
                text.append(c)
                i += 1
        word = Word("".join(text))
        word.quoted = quoted
        word.assignment = bool(re.match(r"[A-Za-z_][A-Za-z0-9_]*=", command[start:i]))
        tokens.append(word)
    return tokens


def simple_commands(tokens: list) -> list:
    """[(words, operator after them, paren depth)] for each simple command."""
    found, words, depth = [], [], 0
    for token in tokens:
        if isinstance(token, Word):
            words.append(token)
            continue
        if words and token.rstrip("(") in ("<", ">", ">>", "<<", "<<<", "<>", "&>", "&>>", ">&", "<&", ">|"):
            depth += token.count("(")  # <(...) and >(...) open a command of their own
            continue  # a redirection: its target is the next word, the command goes on
        found.append((words, token, depth))
        words = []
        depth += token.count("(") - token.count(")")
    if words:
        found.append((words, "", depth))
    return found


def command_word(words: list) -> str:
    """The program a simple command runs (after VAR=value assignments)."""
    for word in words:
        if word.assignment:
            continue
        return Path(word).name
    return ""


def is_procwatch(words: list) -> bool:
    return command_word(words) == "procwatch"


def backgrounds(operator: str) -> bool:
    for allowed in NOT_BACKGROUND:
        operator = operator.replace(allowed, "")
    return "&" in operator


def options_letters(words: list, start: int, takes_value: set) -> set:
    """The single-letter options from words[start:] (stopping at the first word that is not one)."""
    letters, index = set(), start
    while index < len(words) and words[index].startswith("-") and not words[index].startswith("--"):
        for letter in words[index][1:]:
            letters.add(letter)
            if letter in takes_value:
                if words[index].endswith(letter):
                    index += 1  # the value is the next word
                break
        index += 1
    return letters


# Programs that run the command after their own options: what follows them is a command too.
# The value is the options that take a value as the next word.
WRAPPERS = {"env": set("uCS"), "command": set(), "exec": set("a"), "builtin": set(), "nice": set("n"),
            "ionice": set("cnp"), "time": set("fo"), "timeout": set("sk"), "stdbuf": set("ioe"),
            "sudo": set("ugpCDhrtU"), "chrt": set(), "taskset": set(), "nohup": set(), "setsid": set()}


def command_positions(words: list) -> set:
    """Indexes of the words a shell runs as a program: the first after VAR=value assignments, and
    the one after a wrapper such as env, command, nice or timeout and its options. Quotes or a
    backslash do not change which program runs there ("tmux", 'bash', \\nohup)."""
    positions, index = set(), 0
    while index < len(words):
        word = words[index]
        if word.assignment:
            index += 1
            continue
        positions.add(index)
        name = Path(word).name
        if name not in WRAPPERS:
            break
        takes_value = WRAPPERS[name]
        index += 1
        while index < len(words):
            option = words[index]
            if name == "env" and ASSIGNMENT.fullmatch(option):
                index += 1
            elif option == "--":
                index += 1
                break
            elif option.startswith("-") and len(option) > 1:
                index += 1
                if not option.startswith("--") and option[-1] in takes_value:
                    index += 1  # its value is the next word
            else:
                break
        if name == "timeout" and index < len(words):
            index += 1  # the duration
        if name == "chrt" and index < len(words):
            index += 1  # the priority
        if name == "taskset" and index < len(words):
            index += 1  # the CPU mask
    return positions


def detached_by(words: list, depth: int) -> str | None:
    """nohup, setsid, tmux new -d, screen -dm, or a background launch inside bash -c '...'. A quoted
    word counts only where it is run as a program: elsewhere it is an argument ("use nohup")."""
    programs = command_positions(words)
    for index, word in enumerate(words):
        if word.quoted and index not in programs:
            continue
        name = Path(word).name
        if name in DETACHERS:
            return DETACHERS[name]
        if name == "tmux":
            rest = words[index + 1:]
            for position, item in enumerate(rest):
                if item in ("new", "new-session"):
                    if "d" in options_letters(rest, position + 1, TMUX_ARG_OPTIONS):
                        return "tmux new -d"
                    break
        if name == "screen" and {"d", "m"} <= options_letters(words, index + 1, SCREEN_ARG_OPTIONS):
            return "screen -dm"
        if name in SHELLS and depth < MAX_DEPTH:
            for position in range(index + 1, len(words)):
                option = words[position]
                if option.startswith("--") and option != "--":
                    continue  # --login, --norc ...
                if not option.startswith("-") or option == "--":
                    break
                if "c" in option[1:] and position + 1 < len(words):
                    inner = backgrounding(words[position + 1], depth + 1)
                    if inner:
                        return inner
                    break
        if name == "eval" and depth < MAX_DEPTH:
            inner = backgrounding(" ".join(words[index + 1:]), depth + 1)
            if inner:
                return inner
    return None


def backgrounding(command: str, depth: int = 0) -> str | None:
    """Which background launch a shell command uses, or None. procwatch's own commands are fine
    (`procwatch start t -- bash -c 'a &'`), and so are jobs started with & and waited for by a
    plain `wait` later in the same command."""
    commands = simple_commands(shell_tokens(command))
    for index, (words, operator, level) in enumerate(commands):
        if is_procwatch(words):
            if backgrounds(operator):
                return "&"
            continue
        found = detached_by(words, depth)
        if found:
            return found
        if backgrounds(operator):
            # The background job ends with the command if a later `wait` at this level waits for it.
            waited = False
            for later, _operator, later_level in commands[index + 1:]:
                if later_level < level:
                    break
                if later_level == level and command_word(later) == "wait":
                    waited = True
                    break
            if not waited:
                return "&"
    return None


def only_procwatch(command: str) -> bool:
    """Every command in it is procwatch's own (run_in_background is fine for `procwatch wait`)."""
    commands = [words for words, _operator, _depth in simple_commands(shell_tokens(command)) if words]
    return bool(commands) and all(is_procwatch(words) for words in commands)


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
        command = str(args.get("CommandLine", args.get("command", ""))) if call.get("name") == "run_command" else ""
        background_flag = False
    else:
        tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        command = str(tool_input.get("command") or "")
        background_flag = bool(tool_input.get("run_in_background"))
    reason = None
    if os.environ.get("PROCWATCH_GUARD", "deny") != "off" and command:
        found = "run_in_background" if background_flag and not only_procwatch(command) else backgrounding(command)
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
    if argv[:1] == ["_supervise"] and len(argv) == 2:
        return supervise(argv[1])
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
    p = sub.add_parser("run", help="前面で実行し、長引いたら止めずに記録へ引き継ぐ（コマンドは -- のあと）")
    p.add_argument("--name", help="記録の名前（既定: コマンドから作る）")
    p.add_argument("--log", help="ログの書き出し先（既定: 記録フォルダの NAME.log）")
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
    p.add_argument("--timeout", type=float, help="最長の待ち時間（秒）。過ぎたら終了コード 124")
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
    if options.action == "start":
        return start(options.name, command, options.log)
    if options.action == "run":
        if options.detach_after <= 0:
            parser.error("--detach-after は 0 より大きくしてください")
        return run(options.name, command, options.log, options.detach_after)
    if options.action == "list":
        return show_list(options.running)
    if options.action == "status":
        return show_status(options.name)
    if options.action == "tail":
        return show_tail(options.name, options.lines)
    if options.action == "wait":
        if options.timeout is not None and options.timeout < 0:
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
