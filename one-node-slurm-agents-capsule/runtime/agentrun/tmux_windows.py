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
RUN` and `agentrun ps` read it. Window names are only for people (window_label): "<folder>·<agent>",
"<name>·<agent>" for a session given --name (run_names.py), "監督·<agent>" for an overseer. The
host also sets @agentrun_kind (session, overseer or group), which colours overseer and group tabs,
and @agentrun_repo (the repository's full path, for agentrun ps and agentrun tmux status).

Whether to use windows: --no-tmux (one launch) > AGENTRUN_TMUX=on|off > `agentrun tmux on|off`
(saved in ~/.agentrun/tmux.json) > on. Without tmux or a terminal, sessions start in place.

A window's script carries this terminal's environment (a running tmux server keeps the one it
started with, perhaps inside an old allocation), so it is written under ~/.agentrun/tmux-windows/
(only this user can read it) and removes itself as it starts.
"""

import argparse
import fcntl
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import unicodedata
from pathlib import Path

import run_names
import safe_files

SESSION = "agentrun"
TARGET = f"={SESSION}"  # exact: `agentrun` would also match a session named agentrun-group
RUN_OPTION = "@agentrun_run"
SHELL_OPTION = "@agentrun_shell"
KIND_OPTION = "@agentrun_kind"
REPO_OPTION = "@agentrun_repo"
KINDS = ("session", "overseer", "group", "editor")
# Tab colours of the kinds (only on those windows: ~/.tmux.conf and the other tabs stay as they are).
COLOURS = {"overseer": "yellow", "group": "cyan"}
DEFAULT_FORMATS = {"window-status-format": "#I:#W#{?window_flags,#{window_flags}, }",
                   "window-status-current-format": "#I:#W#{?window_flags,#{window_flags}, }"}
SEPARATOR = "\u00b7"
OVERSEER_LABEL = "監督"
GROUP_WINDOW = "group" + SEPARATOR + "chat"
WIDTH = 40  # columns of a window name (a wide character counts 2)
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
    """Prepare the shell and one editor window, including in an existing session."""
    with (private_dir().parent / "tmux.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        made = _ensure_session(cwd)
        ensure_editor(cwd)
        return made


def _ensure_session(cwd):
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


def ensure_editor(cwd):
    """Start the parent-side LazyVim once; an editor is not an agent run."""
    kinds = tmux("list-windows", "-t", TARGET, "-F", f"#{{{KIND_OPTION}}}").splitlines()
    if "editor" in kinds:
        return
    binary = Path.home() / ".agentrun/nvim/bin/nvim"
    if not os.access(binary, os.X_OK):
        print("nvim tab is not installed. Run bash " +
              shlex.quote(str(Path(__file__).with_name("setup-nvim.sh"))), file=sys.stderr)
        return
    config = Path(__file__).with_name("nvim") / "init.lua"
    script = write_script([
        "export NVIM_APPNAME=agentrun-nvim",
        f'export PATH={shlex.quote(str(binary.parent))}:"$PATH"',
        f"exec {shlex.quote(str(binary))} -u {shlex.quote(str(config))} .",
    ], name="nvim")
    add_window(unique_name("nvim", taken_names()), cwd, script, kind="editor", repo=cwd)


def remove(path):
    try:
        Path(path).unlink()
    except OSError:
        pass


def char_width(char):
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def display_width(text):
    return sum(char_width(char) for char in text)


def clip(text, width):
    """TEXT cut to WIDTH columns, ending with … when it was cut."""
    if display_width(text) <= width:
        return text
    kept, used = [], 0
    for char in text:
        if used + char_width(char) > width - 1:
            break
        kept.append(char)
        used += char_width(char)
    return "".join(kept) + "…"


def clean_name(name, width=WIDTH):
    """A window name: printable characters (Unicode included), whitespace as single spaces, no
    control characters and no '#' (tmux formats), at most WIDTH columns."""
    kept = []
    for char in str(name):
        if char.isspace():
            kept.append(" ")
        elif char != "#" and not unicodedata.category(char).startswith("C"):
            kept.append(char)
    return clip(" ".join("".join(kept).split()), width) or "session"


def printable(text):
    """TEXT on one line without control characters: what agentrun prints of a window's options and
    name (tmux -F output passes them through raw, and @agentrun_repo may come from an older run's
    session.json, which its container could write)."""
    return "".join(" " if char.isspace() else char for char in str(text)
                   if char.isspace() or not unicodedata.category(char).startswith("C"))


def file_stem(name):
    """NAME as a file name part (window scripts are named after their window)."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_")[:40] or "window"


def window_label(repo, agent, kind="session", name="", others=()):
    """The name of a session's window: "<folder>·<agent>" ("<parent>/<folder>·<agent>" when OTHERS,
    the repositories of the other session windows, hold another folder of the same name),
    "<name>·<agent>" for a named session, "監督·<agent>" or "監督·<name>" for an overseer."""
    agent = clean_name(agent or "agent", 16)
    if kind == "group":
        return GROUP_WINDOW
    if kind == "overseer":
        head = OVERSEER_LABEL + SEPARATOR
        return head + clean_name(name or agent, WIDTH - display_width(head))
    if not name:
        path = os.path.realpath(str(repo)) if repo else ""
        name = os.path.basename(path) or path or "session"
        if any(os.path.basename(other) == name and other != path for other in others):
            parent = os.path.basename(os.path.dirname(path))
            name = f"{parent}/{name}" if parent else name
    tail = SEPARATOR + agent
    return clean_name(name, max(8, WIDTH - display_width(tail))) + tail


def window_repos():
    """The repositories (full paths) of the session windows of agentrun's tmux session."""
    try:
        output = tmux("list-windows", "-t", TARGET, "-F", f"#{{{KIND_OPTION}}}\t#{{{REPO_OPTION}}}")
    except TmuxError:
        return []
    found = []
    for line in output.splitlines():
        kind, _, repo = line.partition("\t")
        if kind == "session" and repo:
            found.append(repo)
    return found


def taken_names():
    try:
        return set(tmux("list-windows", "-t", TARGET, "-F", "#{window_name}").splitlines())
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


def add_window(name, cwd, script, run=None, kind=None, repo=None):
    """A new window (in the background) running SCRIPT; returns its window id. KIND and REPO go to
    the window's options (set_kind)."""
    try:
        window = tmux("new-window", "-d", "-P", "-F", "#{window_id}", "-t", f"{TARGET}:", "-n", name,
                      "-c", str(cwd), "bash " + shlex.quote(str(script))).strip()
    except TmuxError:
        remove(script)
        raise
    if run is not None:
        mark(window, run)
    if kind:
        set_kind(window, kind, repo)
    return window


def global_format(option):
    """The window-status format the person's tmux uses (its global value), or tmux's default."""
    for args in (("show-options", "-gwv", option), ("show-options", "-gv", option)):
        try:
            value = tmux(*args).rstrip("\n")
        except TmuxError:
            continue
        if value:
            return value
    return DEFAULT_FORMATS[option]


def set_kind(window, kind, repo=None):
    """Mark WINDOW (an id) as a session, overseer or group window (@agentrun_kind), with its
    repository (@agentrun_repo); overseer and group tabs get their colour. Only these windows'
    own options change; a tmux too old for one of them just shows the tab as before."""
    if kind not in KINDS:
        raise ValueError(f"unknown window kind: {kind}")
    try:
        tmux("set-option", "-w", "-t", window, KIND_OPTION, kind)
        if repo:
            tmux("set-option", "-w", "-t", window, REPO_OPTION, printable(os.path.realpath(str(repo))))
    except TmuxError:
        return
    colour = COLOURS.get(kind)
    if not colour:
        return
    for option, style in (("window-status-format", f"#[fg=black,bg={colour}]"),
                          ("window-status-current-format", f"#[fg=black,bg={colour},bold]")):
        try:
            tmux("set-option", "-w", "-t", window, option, style + global_format(option) + "#[default]")
        except TmuxError:
            pass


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
        print("tmux から抜けました。セッションは動いたままです（戻るには agentrun attach）。")
    return rc


def switch(target):
    """Inside tmux: show TARGET in this client. A pane no client shows (a detached session) has no
    client to switch: the window is there all the same."""
    try:
        tmux("switch-client", "-t", target)
    except TmuxError:
        print("この tmux の画面を切り替えられませんでした。agentrun attach で開けます。", file=sys.stderr)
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
                    'if [ -n "${TMUX_PANE:-}" ]; then',
                    '    tmux set-option -pF -t "$TMUX_PANE" @agentrun_finished '
                    '"#{pane_pid}:#{@agentrun_last_run}" 2>/dev/null || true',
                    'fi',
                    "printf '\\n\\033[1m%s（exit=%s）。Enter で窓を閉じます。\\033[0m' 'この窓のセッションは終わりました' \"$_rc\"",
                    "read -r _ || true"]


def open_session(run, cwd, name, argv, kind="session", repo=None, agent=""):
    """Open a window running ARGV for RUN and bring it to the front. Exit code 3: no window was made
    (the caller starts the session in place). Without NAME the window is named by window_label
    (with the name the run was given, if any)."""
    try:
        ensure_session(cwd)
        if not name:
            name = window_label(repo or cwd, agent, kind, run_names.get(run), window_repos())
        name = unique_name(name, taken_names())
        window = add_window(name, cwd, write_script(session_body(cwd, argv), name="session"), run, kind, repo)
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
# Retiring the previous run's Enter prompt (resume-all only)
# ---------------------------------------------------------------------------

def legacy_finished_run(pane, command):
    """Older launchers cleared @agentrun_run. Require our private wrapper and
    both final lines, including the full run path, for these panes."""
    try:
        words = shlex.split(command)
        if len(words) == 1:  # tmux versions that quote the entire shell command
            words = shlex.split(words[0])
        if len(words) != 2 or words[0] != "bash":
            return ""
        script = Path(words[1]).relative_to(Path.home() / ".agentrun").as_posix()
    except ValueError:
        return ""
    if not re.fullmatch(r"tmux-windows/(?:session|overseer)-[0-9a-f]{12}\.sh|"
                        r"(?:hold-resume/[0-9a-f]{32}|stop-all/windows)/[^/]+-[0-9a-f]{8}\.sh", script):
        return ""
    tail = tmux("capture-pane", "-p", "-J", "-t", pane).rstrip()
    match = re.search(r"(?:^|\n)agentrun: 後片付けが終わりました。対話セッション終了（exit=(\d+)）。実行記録: (/[^\n]+)"
                      r"\n+この窓のセッションは終わりました（exit=\1）。Enter で窓を閉じます。$", tail)
    return match[2] if match else ""


# Only unlinked, single-pane windows of our own session. Never touch a shell,
# the editor, a group window, or a pane still running a launch.
IDLE_PANE = ("#{session_name}:#{window_panes}:#{window_linked}:#{pane_dead}:"
             "#{@agentrun_shell}:#{@agentrun_active}:#{@agentrun_run}:#{@agentrun_kind}:#{pane_pid}")


def finished_panes(runs):
    """Snapshot *before* creating replacements so even an instant failure stays visible."""
    wanted = {os.path.realpath(run) for run in runs}
    found = {}
    try:
        rows = tmux("list-panes", "-s", "-t", TARGET, "-F",
                    "#{pane_id}\t" + IDLE_PANE + "\t#{@agentrun_finished}\t#{window_name}\t#{pane_start_command}")
    except (TmuxError, UnicodeError):
        return found
    for line in rows.splitlines():
        parts = line.split("\t", 4)
        if len(parts) != 5:
            continue
        pane, state, finished, name, command = parts
        idle = re.fullmatch(SESSION + r":1:0:0::::(?:session|overseer):(\d+)", state)
        if not idle or not re.fullmatch(r"%\d+", pane):
            continue
        if finished:
            pid, _, run = finished.partition(":")
            if pid != idle[1]:  # respawn-pane keeps the pane id and its options
                continue
        else:
            try:
                run = legacy_finished_run(pane, command)
            except (TmuxError, UnicodeError):
                continue
        if run in wanted:
            found.setdefault(run, []).append((pane, state, name))
    return found


def close_finished(panes):
    for pane, state, _ in panes:
        try:
            # Check again in tmux, targeting the original pane id, never a name or index.
            tmux("if-shell", "-F", "-t", pane, "#{==:" + IDLE_PANE + "," + state + "}",
                 "kill-pane -t " + pane)
        except TmuxError:
            pass  # the old tab may already be gone, and the new one is up


# ---------------------------------------------------------------------------
# Finding a run's window (attach, ps)
# ---------------------------------------------------------------------------

def windows():
    """{run folder (resolved): (window id, "session:index", window name, repository or "")} for
    every marked window."""
    if not available():
        return {}
    try:
        output = tmux("list-windows", "-a", "-F",
                      f"#{{window_id}}\t#{{session_name}}:#{{window_index}}\t#{{{RUN_OPTION}}}\t"
                      f"#{{{REPO_OPTION}}}\t#{{window_name}}")
    except TmuxError:
        return {}
    found = {}
    for line in output.splitlines():
        parts = line.split("\t", 4)
        if len(parts) == 5 and parts[2]:
            found[parts[2]] = (parts[0], parts[1], parts[4], parts[3])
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
        window, place = found[0], found[1]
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
            listing = tmux("list-windows", "-t", TARGET, "-F",
                           f"#{{window_index}}\t#{{{REPO_OPTION}}}\t#{{window_name}}")
        except TmuxError:
            listing = ""
        print(f"tmux のセッション {SESSION}: あり（agentrun attach で入れます）")
        for line in listing.splitlines():
            index, _, rest = line.partition("\t")
            repo, _, name = rest.partition("\t")
            name, repo = printable(name), printable(repo)
            print(f"  {printable(index)}: {name}" + (f"  （{repo}）" if repo else ""))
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
    p.add_argument("--name", default="", help="the window's name (default: window_label)")
    p.add_argument("--kind", default="session", choices=("session", "overseer"))
    p.add_argument("--repo", default="")
    p.add_argument("--agent", default="")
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
        return open_session(options.run, options.cwd, options.name, command, options.kind, options.repo or None,
                            options.agent)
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
