#!/usr/bin/env python3
"""Interactive sessions in the windows of agentrun's tmux session (`agentrun`).

When an interactive session (assist, resume, overseer) is launched from a terminal, the launcher
first prepares everything as before (menus, confirmations, the run folder) in that terminal, then
asks `want` whether to hand the session to a tmux window. If so, `session` opens a new window in
the tmux session `agentrun` that runs the rest of the launch (agentrun __window-session: the lock,
srun and the clean-up), and brings that window to the front:

- outside tmux, the session `agentrun` is made if needed (window 0 is a plain shell where the
  person typed the command) and the terminal attaches to it;
- inside tmux (in `agentrun` or any other session of the same server), the window is added to
  `agentrun` and the client switches to it.

A pane that tmux started with a command of its own (hold resume's and the group chat's windows,
`tmux new 'agentrun resume X'`) keeps running agentrun in place: the window would otherwise open
another window. agentrun's own shell window is told apart by the window option @agentrun_shell.

Each window learns which run it shows from the window option @agentrun_run (set by the launcher on
the host), never from the run folder, which the session's container can write: `agentrun attach
RUN` and `agentrun ps` read it.

Whether to use windows: --no-tmux (one launch) > AGENTRUN_TMUX=on|off > `agentrun tmux on|off`
(saved in ~/.agentrun/tmux.json) > on. Without tmux or a terminal, sessions start in place.

A window's script carries this terminal's environment (a running tmux server keeps the one it
started with, perhaps inside an old allocation), so it is written under ~/.agentrun/tmux-windows/
(only this user can read it) and removes itself as it starts.
"""

import argparse
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import safe_files

SESSION = "agentrun"
TARGET = f"={SESSION}"  # exact: `agentrun` would also match a session named agentrun-group
RUN_OPTION = "@agentrun_run"
SHELL_OPTION = "@agentrun_shell"
SHELLS = {"bash", "sh", "zsh", "fish", "tcsh", "csh", "ksh", "dash", "mksh", "yash"}
ON = {"on", "1", "yes", "true"}
OFF = {"off", "0", "no", "false"}
# Not carried into a window: they belong to this terminal, or tmux sets them itself. Variables
# starting with _AGENTRUN_ are one launch's internal markers.
LOCAL_ENV = {"TMUX", "TMUX_PANE", "TERM", "TERM_PROGRAM", "TERM_PROGRAM_VERSION", "COLORTERM", "SHLVL", "PWD",
             "OLDPWD", "_", "COLUMNS", "LINES"}
DROP_SLURM = ("for _name in $(compgen -e); do case \"$_name\" in SLURM_*|SRUN_*|SBATCH_*|SALLOC_*) "
              "unset \"$_name\" ;; esac; done")


class TmuxError(RuntimeError):
    pass


def tmux(*args):
    try:
        result = subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise TmuxError(f"tmux {' '.join(args[:1])}: {error}") from None
    if result.returncode:
        raise TmuxError(f"tmux {' '.join(args[:1])}: {result.stderr.strip() or 'exit ' + str(result.returncode)}")
    return result.stdout


def available():
    return shutil.which("tmux") is not None


def inside():
    return bool(os.environ.get("TMUX"))


# ---------------------------------------------------------------------------
# On or off
# ---------------------------------------------------------------------------

def setting_path():
    return Path.home() / ".agentrun/tmux.json"


def saved():
    """The saved choice ("on" or "off"), or None when nothing was saved."""
    try:
        value = json.loads(setting_path().read_text(encoding="utf-8")).get("windows")
    except (OSError, ValueError, AttributeError, UnicodeError):
        return None
    return value if value in ("on", "off") else None


def save(value):
    directory = setting_path().parent
    directory.mkdir(exist_ok=True, mode=0o700)
    safe_files.write(setting_path(), json.dumps({"windows": value}) + "\n", directory, mode=0o600)


def choice(no_tmux=False):
    """(on or off, where it came from)."""
    if no_tmux:
        return "off", "--no-tmux"
    value = os.environ.get("AGENTRUN_TMUX", "").strip().lower()
    if value in OFF:
        return "off", "AGENTRUN_TMUX"
    if value in ON:
        return "on", "AGENTRUN_TMUX"
    if value:
        print(f"[WARN] AGENTRUN_TMUX={value} は使えない値なので無視します（on か off）", file=sys.stderr)
    value = saved()
    if value:
        return value, "agentrun tmux"
    return "on", "既定"


def shell_command(command):
    """True when a pane's start command is an interactive shell (tmux's default, or `bash -l`)."""
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    if not words:
        return True
    name = os.path.basename(words[0]).lstrip("-")
    return name in SHELLS and all(word.startswith("-") for word in words[1:])


def pane_is_shell():
    """Inside tmux: True for a pane where a person types commands, False for one tmux started with a
    command of its own (a script's window), None when tmux cannot tell."""
    pane = os.environ.get("TMUX_PANE", "")
    try:
        args = ["display-message", "-p"] + (["-t", pane] if pane else []) + \
               [f"#{{{SHELL_OPTION}}}\t#{{pane_start_command}}"]
        mark, _, command = tmux(*args).rstrip("\n").partition("\t")
    except TmuxError:
        return None
    return mark == "1" or shell_command(command)


def want(no_tmux=False):
    """Whether to start this launch's session in a tmux window. Says why not when that may surprise."""
    value, _ = choice(no_tmux)
    if value == "off":
        return False
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    if not available():
        print("tmux が見つからないので、この端末でそのまま起動します"
              "（tmux の窓で起動しないようにするには agentrun tmux off）", file=sys.stderr)
        return False
    if inside():
        kind = pane_is_shell()
        if kind is None:
            print("tmux に問い合わせられなかったので、この端末でそのまま起動します", file=sys.stderr)
            return False
        if not kind:
            return False  # a window started with a command (hold resume, group chat, a script of yours)
    return True


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------

def private_dir():
    """~/.agentrun/tmux-windows/: only this user can open it, and no container sees it."""
    path = Path.home() / ".agentrun"
    for part in (path, path / "tmux-windows"):
        part.mkdir(exist_ok=True, mode=0o700)
    return path / "tmux-windows"


def environment_lines():
    """This terminal's environment, as export lines for a window's script."""
    return [f"export {key}={shlex.quote(value)}" for key, value in sorted(os.environ.items())
            if key not in LOCAL_ENV and not key.startswith("_AGENTRUN_")
            and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)]


def script_text(body):
    """A window's script: removes itself, drops Slurm variables, takes this terminal's environment,
    then runs BODY (lines of bash)."""
    return "\n".join(["#!/usr/bin/env bash", 'rm -f -- "$0"', DROP_SLURM, "unset _name",
                      *environment_lines(), *body, ""])


def write_script(body, directory=None, name=""):
    """Write script_text(BODY) to a new file only this user can read. Returns its path."""
    directory = directory or private_dir()
    path = Path(directory) / f"{name or 'window'}-{secrets.token_hex(6)}.sh"
    safe_files.write(path, script_text(body), directory, mode=0o700)
    return path


def has_session():
    try:
        tmux("has-session", "-t", TARGET)
        return True
    except TmuxError:
        return False


def ensure_session(cwd):
    """Make the tmux session `agentrun` if it is not there; its window 0 is a shell in CWD.
    Returns True when it was made now."""
    if has_session():
        return False
    script = write_script([f"cd {shlex.quote(str(cwd))} 2>/dev/null || true", 'exec "${SHELL:-/bin/bash}" -l'],
                          name="shell")
    try:
        window = tmux("new-session", "-d", "-P", "-F", "#{window_id}", "-s", SESSION, "-n", "shell",
                      "-c", str(cwd), "bash " + shlex.quote(str(script))).strip()
    except TmuxError:
        remove(script)
        raise
    # Commands typed in this window open new windows (its pane was started with the script above).
    tmux("set-option", "-w", "-t", window, SHELL_OPTION, "1")
    # Tabs can be clicked. Only this session's option: ~/.tmux.conf stays as it is.
    try:
        tmux("set-option", "-t", f"{TARGET}:", "mouse", "on")
    except TmuxError:
        pass
    return True


def remove(path):
    try:
        Path(path).unlink()
    except OSError:
        pass


def clean_name(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:40] or "session"


def taken_names():
    try:
        return set(tmux("list-windows", "-t", TARGET, "-F", "#{window_name}").split())
    except TmuxError:
        return set()


def unique_name(base, taken):
    base = clean_name(base)
    name, number = base, 1
    while name in taken:
        number += 1
        name = f"{base}-{number}"
    taken.add(name)
    return name


def add_window(name, cwd, script, run=None):
    """A new window (in the background) running SCRIPT; returns its window id."""
    try:
        window = tmux("new-window", "-d", "-P", "-F", "#{window_id}", "-t", f"{TARGET}:", "-n", name,
                      "-c", str(cwd), "bash " + shlex.quote(str(script))).strip()
    except TmuxError:
        remove(script)
        raise
    if run is not None:
        mark(window, run)
    return window


def mark(window, run):
    try:
        tmux("set-option", "-w", "-t", window, RUN_OPTION, os.path.realpath(str(run)))
    except TmuxError:
        pass  # only attach and ps use it


def enter(window=None):
    """Bring WINDOW (or the session) to the front: switch this tmux client to it, or attach."""
    if window:
        tmux("select-window", "-t", window)
    if inside():
        return switch(TARGET)
    if not sys.stdin.isatty():
        print(f"tmux attach -t {SESSION} で開きます。")
        return 0
    rc = subprocess.run(["tmux", "attach-session", "-t", TARGET]).returncode
    if rc == 0:
        print(f"tmux から抜けました。セッションは動いたままです（戻るには agentrun attach）。")
    return rc


def switch(target):
    """Inside tmux: show TARGET in this client. A pane no client shows (a detached session) has no
    client to switch: the window is there all the same."""
    try:
        tmux("switch-client", "-t", target)
    except TmuxError:
        print(f"この tmux の画面を切り替えられませんでした。agentrun attach で開けます。", file=sys.stderr)
    return 0


def session_body(cwd, argv, banner=""):
    """The window's script body: run the launch in place (after printing BANNER, if given), then
    wait for Enter."""
    command = " ".join(shlex.quote(word) for word in argv)
    lines = [f"cd {shlex.quote(str(cwd))} || exit 1"]
    if banner:
        lines.append(f"printf '%s\\n' {shlex.quote(banner)}")
    return lines + [f"_AGENTRUN_IN_WINDOW=1 {command}",
                    "_rc=$?",
                    "printf '\\n\\033[1m%s（exit=%s）。Enter で窓を閉じます。\\033[0m' 'この窓のセッションは終わりました' \"$_rc\"",
                    "read -r _ || true"]


def open_session(run, cwd, name, argv):
    """Open a window running ARGV for RUN and bring it to the front. Exit code 3: no window was made
    (the caller starts the session in place)."""
    try:
        ensure_session(cwd)
        name = unique_name(name, taken_names())
        window = add_window(name, cwd, write_script(session_body(cwd, argv), name="session"), run)
    except (TmuxError, OSError, ValueError) as error:  # ValueError: safe_files.UnsafePath (a link in ~/.agentrun)
        print(f"tmux の窓を作れませんでした: {error}", file=sys.stderr)
        return 3
    print(f"tmux の窓 {SESSION}:{name} でセッションを起動しました"
          f"（窓の切り替えは Ctrl-b n / Ctrl-b p / Ctrl-b w かタブのクリック、抜けるのは Ctrl-b d）。", file=sys.stderr)
    try:
        return enter(window)
    except TmuxError as error:
        print(f"tmux の窓に移れませんでした（agentrun attach で開けます）: {error}", file=sys.stderr)
        return 0


# ---------------------------------------------------------------------------
# Finding a run's window (attach, ps)
# ---------------------------------------------------------------------------

def windows():
    """{run folder (resolved): (window id, "session:index", window name)} for every marked window."""
    if not available():
        return {}
    try:
        output = tmux("list-windows", "-a", "-F",
                      f"#{{window_id}}\t#{{session_name}}:#{{window_index}}\t#{{window_name}}\t#{{{RUN_OPTION}}}")
    except TmuxError:
        return {}
    found = {}
    for line in output.splitlines():
        parts = line.split("\t", 3)
        if len(parts) == 4 and parts[3]:
            found[parts[3]] = (parts[0], parts[1], parts[2])
    return found


def find(target):
    marked = windows()
    path = Path(target).expanduser()
    if path.exists():
        found = marked.get(os.path.realpath(str(path)))
        if found:
            return found
    matches = [value for run, value in marked.items() if os.path.basename(run) == target]
    return matches[0] if len(matches) == 1 else None


def attach(target=""):
    if not available():
        print("tmux が見つかりません", file=sys.stderr)
        return 2
    if target:
        found = find(target)
        if not found:
            print(f"{target} の tmux の窓が見つかりません（tmux の外で起動したか、窓が閉じています。"
                  "agentrun ps で窓のあるセッションを確かめられます）", file=sys.stderr)
            return 1
        window, place, _ = found
        if not place.startswith(SESSION + ":"):
            # A session that runs in another tmux session (a window of yours, or the group chat).
            tmux("select-window", "-t", window)
            session = place.rsplit(":", 1)[0]
            if inside():
                return switch(f"={session}")
            return subprocess.run(["tmux", "attach-session", "-t", f"={session}"]).returncode
        return enter(window)
    if not has_session():
        print(f"tmux のセッション {SESSION} はありません（対話セッションを起動すると作ります）", file=sys.stderr)
        return 1
    return enter()


def status():
    value, source = choice()
    print(f"対話セッションを tmux の窓で起動するか: {value}（{source}）")
    if not available():
        print("tmux: 見つかりません（この端末でそのまま起動します）")
        return 0
    if has_session():
        try:
            listing = tmux("list-windows", "-t", TARGET, "-F", "  #{window_index}: #{window_name}")
        except TmuxError:
            listing = ""
        print(f"tmux のセッション {SESSION}: あり（agentrun attach で入れます）")
        sys.stdout.write(listing)
    else:
        print(f"tmux のセッション {SESSION}: なし")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)
    p = sub.add_parser("want")
    p.add_argument("--no-tmux", action="store_true")
    p = sub.add_parser("session")
    p.add_argument("--run", required=True)
    p.add_argument("--cwd", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("argv", nargs=argparse.REMAINDER)
    p = sub.add_parser("attach")
    p.add_argument("run", nargs="?", default="")
    sub.add_parser("on")
    sub.add_parser("off")
    sub.add_parser("status")
    options = parser.parse_args(argv)
    if options.action == "want":
        return 0 if want(options.no_tmux) else 1
    if options.action == "session":
        command = options.argv[1:] if options.argv[:1] == ["--"] else options.argv
        if not command:
            parser.error("session needs a command after --")
        return open_session(options.run, options.cwd, options.name, command)
    if options.action == "attach":
        try:
            return attach(options.run)
        except TmuxError as error:
            print(f"tmux に入れませんでした: {error}", file=sys.stderr)
            return 1
    if options.action in ("on", "off"):
        save(options.action)
        print("対話セッションを tmux の窓で起動します" if options.action == "on" else
              "対話セッションを、起動した端末でそのまま動かします（今までの動き）")
        if os.environ.get("AGENTRUN_TMUX", "").strip():
            print(f"（環境変数 AGENTRUN_TMUX={os.environ['AGENTRUN_TMUX']} が設定されているので、そちらが優先されます）")
        return 0
    return status()


if __name__ == "__main__":
    sys.exit(main())
