#!/usr/bin/env python3
"""The simple commands a shell command line runs, for the guard hooks to look at.

The guards import it from their own folder. Each hooks.manifest.json lists it under "ignored".

commands(text) splits the line at newlines, ; & | ( ) and backquotes, follows $( ), `...`,
<( ), `bash -c '...'` and `eval`, removes quotes and backslashes the way the shell does, and
drops what comes before the program that really runs: VAR=value, `!`, `if`/`then`/`do`/...,
and wrappers such as env, timeout, nice, nohup, command, exec, time, stdbuf, xargs, `uv run`. Each
command comes back as its words, the program first (`/usr/bin/ssh` stays a path: name()
gives `ssh`). words(text) gives every word and redirection target, for path checks.

The guards stop mistakes, not a determined agent: text built while the command runs
(variables, command output, a script file) is not seen. The isolation is the container.
"""

from __future__ import annotations

import json
import posixpath
import re
import shlex

ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\[[^\]]*\])?\+?=")
# Words that start a compound command or a pipeline; the command proper follows them.
RESERVED = {"!", "{", "}", "if", "then", "else", "elif", "fi", "do", "done", "while", "until",
            "case", "esac", "coproc", "[[", "]]"}
SHELLS = {"sh", "bash", "dash", "zsh", "ksh", "mksh", "ash", "busybox"}
MAX_DEPTH = 8
# uv options that take a value (as the next word); the command of `uv run` (and of `uvx`, `uv tool run`, whose
# --from takes one too) comes after them.
UV_VALUE_OPTIONS = {
    "--directory", "--project", "--config-file", "--cache-dir", "--color", "--python", "-p", "--with",
    "--with-editable", "--with-requirements", "--package", "--extra", "--group", "--only-group", "--no-group",
    "--env-file", "--index", "--index-url", "-i", "--extra-index-url", "--default-index", "--find-links", "-f",
    "--python-platform", "--index-strategy", "--keyring-provider", "--resolution", "--prerelease",
    "--exclude-newer", "--link-mode", "--refresh-package", "--reinstall-package", "--upgrade-package", "-P",
    "--no-binary-package", "--no-build-package", "--config-setting", "-C", "--fork-strategy",
    "--allow-insecure-host", "--no-sources-package", "--from", "-w", "--no-extra", "--no-editable-package",
    "--upgrade-group", "--prerelease-package", "--exclude-newer-package", "--config-settings-package",
    "--no-build-isolation-package", "-c", "--constraints", "-b", "--build-constraints", "--overrides",
    "--torch-backend",
}
# The uv subcommands that run a command: `uv run CMD`, `uv tool run CMD` (uvx CMD).
UV_RUNS = (["run"], ["tool", "run"])


def _join(parts) -> str:
    """shlex.join, which Python 3.7 does not have."""
    return " ".join(shlex.quote(part) for part in parts)


def name(word: str) -> str:
    """The program name of a command word: `/usr/bin/ssh` -> `ssh`."""
    return posixpath.basename(word)


class Word(str):
    """A word of the command line. `expands`: a * ? [ or { outside quotes, so the shell may
    turn it into file names (`cat .cred*`); `grep "auth.*"` or `find -name 'id*'` do not expand."""

    expands = False


def _word(value: str, expands: bool) -> Word:
    word = Word(value)
    word.expands = expands
    return word


class _State:
    """Shared by every split of one command line: whether a quote or bracket was left open."""

    def __init__(self) -> None:
        self.unclosed = False


def _heredoc_delimiter(text: str, i: int) -> tuple[str, int]:
    """The delimiter word after `<<` / `<<-` (quotes removed) and the index after it."""
    n = len(text)
    while i < n and text[i] in " \t":
        i += 1
    out = []
    while i < n and text[i] not in " \t\r\n;&|()<>":
        c = text[i]
        if c in "'\"":
            end = text.find(c, i + 1)
            end = n if end < 0 else end
            out.append(text[i + 1:end])
            i = end + 1
        elif c == "\\" and i + 1 < n:
            out.append(text[i + 1])
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out), i


def _skip_here_bodies(text: str, i: int, pending: list[tuple[str, bool]]) -> int:
    """From the start of the line after a `<<WORD`: the index after the last pending body."""
    n = len(text)
    for delimiter, strip_tabs in pending:
        while i < n:
            end = text.find("\n", i)
            end = n if end < 0 else end
            line = text[i:end]
            i = end + 1
            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                break
    return min(i, n)


def _closing(text: str, start: int, opening: str = "(", closing: str = ")") -> int:
    """Index of the bracket that closes the one before `start` (len(text) when it is not closed).

    Quotes, comments and here-document bodies are skipped, so the apostrophe of `don't` in
    `$(cat <<'EOF' ... EOF\n)` does not hide the rest of the line."""
    depth, i, n = 1, start, len(text)
    # `$((1 << 2))` is arithmetic: there `<<` is a shift, not a here-document.
    heredocs = opening == "(" and not text.startswith("(", start)
    pending: list[tuple[str, bool]] = []
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            end = text.find("'", i + 1)
            i = n if end < 0 else end + 1
            continue
        if c == "$" and text.startswith("$'", i):
            i += 2
            while i < n and text[i] != "'":
                i += 2 if text[i] == "\\" else 1
            i += 1
            continue
        if c == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            i += 1
            continue
        if heredocs and c == "#" and (i == start or text[i - 1] in " \t\n;&|("):
            end = text.find("\n", i)
            i = n if end < 0 else end
            continue
        if heredocs and c == "<" and text.startswith("<<", i):
            if text.startswith("<<<", i):
                i += 3
                continue
            strip = text.startswith("<<-", i)
            delimiter, i = _heredoc_delimiter(text, i + (3 if strip else 2))
            if delimiter:
                pending.append((delimiter, strip))
            continue
        if c == "\n" and pending:
            i = _skip_here_bodies(text, i + 1, pending)
            pending = []
            continue
        if c == opening:
            depth += 1
        elif c == closing:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return n


def _backquote_end(text: str, start: int) -> int:
    """Index of the closing backquote. Like bash, a backquote ends `...` even inside a here-document."""
    i, n = start, len(text)
    while i < n and text[i] != "`":
        i += 2 if text[i] == "\\" else 1
    return min(i, n)


class _Splitter:
    def __init__(self, text: str, depth: int, state: _State):
        self.text, self.depth, self.state = text, depth, state
        self.commands: list[tuple[list[str], list[str]]] = []  # (words, redirection targets)
        self.nested: list[tuple[list[str], list[str]]] = []  # already split: from $( ), bash <<EOF, ...
        self.words: list[str] = []
        self.targets: list[str] = []
        self.word: list[str] = []
        self.in_word = False
        self.expands = False  # the word so far has a glob or brace character outside quotes
        self.redirect = False  # the next word is a redirection target
        self.heredoc: bool | None = None  # the next word is a here-document delimiter (True: <<-)
        self.pending: list[tuple[str, bool, list[str]]] = []

    def substitute(self, inner: str) -> None:
        if self.depth < MAX_DEPTH:
            self.nested.extend(_split(inner, self.depth + 1, self.state))

    def closed(self, end: int) -> int:
        """`end` as found; a quote or bracket that runs to the end of the text is noted."""
        if end >= len(self.text):
            self.state.unclosed = True
        return end

    def end_word(self) -> None:
        if self.in_word:
            value = _word("".join(self.word), self.expands)
            if self.heredoc is not None:
                self.pending.append((value, self.heredoc, list(self.words)))
                self.heredoc = None
            elif self.redirect:
                self.targets.append(value)
                self.redirect = False
            else:
                self.words.append(value)
        self.word, self.in_word, self.expands = [], False, False

    def end_command(self) -> None:
        self.end_word()
        if self.words or self.targets:
            self.commands.append((self.words, self.targets))
        self.words, self.targets = [], []

    def here_documents(self, i: int) -> int:
        """Skip the bodies of the here-documents opened on the line that just ended."""
        text, n = self.text, len(self.text)
        for delimiter, strip_tabs, words in self.pending:
            start = body_end = i
            while i < n:
                end = text.find("\n", i)
                end = n if end < 0 else end
                line = text[i:end]
                body_end, i = i, end + 1
                if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                    break
                body_end = i
            # `bash <<EOF` runs its body; other programs only read it.
            if words and name(words[0]) in SHELLS and self.depth < MAX_DEPTH:
                self.nested.extend(_split(text[start:body_end], self.depth + 1, self.state))
        self.pending = []
        return min(i, n)

    def double_quoted(self, i: int) -> int:
        text, n = self.text, len(self.text)
        while i < n and text[i] != '"':
            c = text[i]
            if c == "\\" and i + 1 < n:
                following = text[i + 1]
                if following == "\n":
                    i += 2
                    continue
                self.word.append(following if following in '$`"\\' else c + following)
                i += 2
                continue
            if c == "$" and text.startswith("$(", i):
                end = self.closed(_closing(text, i + 2))
                self.substitute(text[i + 2:end])
                i = end + 1
                continue
            if c == "`":
                end = self.closed(_backquote_end(text, i + 1))
                self.substitute(text[i + 1:end])
                i = end + 1
                continue
            self.word.append(c)
            i += 1
        return self.closed(i) + 1

    def array(self, i: int) -> int:
        """`NAME=( ... )` with its `(` at i: the elements join the assignment word, and their $( ), `...`, <( )
        and >( ) are split as scripts of their own. The index after the `)`."""
        text = self.text
        end = self.closed(_closing(text, i + 1))
        j, quoted = i + 1, False
        while j < end:
            c = text[j]
            if c == "\\":
                j += 2
            elif c == "'" and not quoted:
                close = text.find("'", j + 1)
                j = end if close < 0 else close + 1
            elif c == "$" and not quoted and text.startswith("$'", j):
                j += 2
                while j < end and text[j] != "'":
                    j += 2 if text[j] == "\\" else 1
                j += 1
            elif c == '"':
                quoted = not quoted
                j += 1
            elif c == "$" and text.startswith("${", j):
                j = _closing(text, j + 2, "{", "}") + 1
            elif (c == "$" or (c in "<>" and not quoted)) and text.startswith("(", j + 1):
                close = _closing(text, j + 2)
                self.substitute(text[j + 2:close])
                j = close + 1
            elif c == "`":
                close = _backquote_end(text, j + 1)
                self.substitute(text[j + 1:close])
                j = close + 1
            else:
                self.expands = self.expands or (c in "*?[{" and not quoted)
                j += 1
        self.word.append(text[i:end + 1])
        return end + 1

    def run(self) -> list[tuple[list[str], list[str]]]:
        text, n, i = self.text, len(self.text), 0
        while i < n:
            c = text[i]
            if c == "\\":
                if i + 1 < n and text[i + 1] != "\n":
                    self.word.append(text[i + 1])
                    self.in_word = True
                i += 2
            elif c == "'":
                end = text.find("'", i + 1)
                end = self.closed(n if end < 0 else end)
                self.word.append(text[i + 1:end])
                self.in_word = True
                i = end + 1
            elif c == '"':
                self.in_word = True
                i = self.double_quoted(i + 1)
            elif c == "$" and text.startswith("$'", i):
                end = i + 2
                while end < n and text[end] != "'":
                    end += 2 if text[end] == "\\" else 1
                end = self.closed(end)
                self.word.append(text[i + 2:end])
                self.in_word = True
                i = end + 1
            elif c == "$" and text.startswith("$(", i):
                end = self.closed(_closing(text, i + 2))
                self.substitute(text[i + 2:end])
                self.in_word = True
                i = end + 1
            elif c == "$" and text.startswith("${", i):
                end = self.closed(_closing(text, i + 2, "{", "}"))
                self.word.append(text[i:end + 1])
                self.in_word = True
                i = end + 1
            elif c == "`":
                end = self.closed(_backquote_end(text, i + 1))
                self.substitute(text[i + 1:end])
                self.in_word = True
                i = end + 1
            elif c == "#" and not self.in_word:
                end = text.find("\n", i)
                i = n if end < 0 else end
            elif c in " \t\r":
                self.end_word()
                i += 1
            elif c == "\n":
                self.end_command()
                i = self.here_documents(i + 1) if self.pending else i + 1
            elif c in "<>" or (c == "&" and text.startswith("&>", i)):
                if c in "<>" and text.startswith("(", i + 1):  # <( ) and >( ): a command of its own
                    end = self.closed(_closing(text, i + 2))
                    self.substitute(text[i + 2:end])
                    self.in_word = True
                    i = end + 1
                    continue
                if self.in_word and ("".join(self.word).isdigit() or re.fullmatch(r"\{\w+\}", "".join(self.word))):
                    self.word, self.in_word, self.expands = [], False, False  # the file descriptor of 2>, {fd}>
                else:
                    self.end_word()
                if text.startswith("<<<", i):
                    self.redirect, i = True, i + 3
                elif text.startswith("<<", i):
                    strip = text.startswith("<<-", i)
                    self.heredoc, i = strip, i + (3 if strip else 2)
                else:
                    i += 1
                    while i < n and text[i] in "<>&|":
                        i += 1
                    self.redirect = True
                while i < n and text[i] in " \t":
                    i += 1
            elif c == "(" and self.in_word and ASSIGNMENT.fullmatch("".join(self.word)):
                i = self.array(i)  # NAME=( ... ): an array's elements, not a subshell
            elif c in ";&|()":
                self.end_command()
                i += 1
            else:
                self.word.append(c)
                self.in_word = True
                self.expands = self.expands or c in "*?[{"
                i += 1
        self.end_command()
        return self.commands


def _split(text: str, depth: int, state: _State) -> list[tuple[list[str], list[str]]]:
    """Each command as (words, other words to check as paths: redirection targets, dropped prefixes)."""
    splitter = _Splitter(text, depth, state)
    found = []
    for words, targets in splitter.run():
        for command, extra in _unwrap(words, depth, state):
            found.append((command, extra + targets))
    return found + splitter.nested


def _skip_options(args: list[str], with_value: set[str], start: int = 1) -> int:
    """Index of the first word after the options (and their values) of a wrapper."""
    i = start
    while i < len(args):
        arg = args[i]
        if arg == "--":
            return i + 1
        if not arg.startswith("-") or arg == "-":
            return i
        if arg in with_value:
            i += 2
            continue
        i += 1
    return i


def _shell_script(args: list[str]) -> str | None:
    """The script of `bash -c SCRIPT` (or -lc, -ec, ...); None when bash runs a file or reads stdin."""
    i = 1
    while i < len(args):
        arg = args[i]
        if arg == "--" or not arg.startswith("-") or arg == "-":
            return None
        if arg in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file"):
            i += 2
            continue
        if not arg.startswith("--") and "c" in arg[1:]:
            return args[i + 1] if i + 1 < len(args) else ""
        i += 1
    return None


def _unwrap(words: list[str], depth: int, state: _State) -> list[tuple[list[str], list[str]]]:
    """The command a simple command really runs, after assignments, keywords and wrappers,
    plus what `bash -c` and `eval` run; each as (words, extra words to check as paths)."""
    args = list(words)
    seen: list[str] = []  # dropped words (assignments, wrapper options): still checked as paths
    found: list[tuple[list[str], list[str]]] = []
    while args:
        while args and (ASSIGNMENT.match(args[0]) or args[0] in RESERVED):
            seen.append(args.pop(0))
        if not args:
            break
        program = name(args[0])
        if program == "env":
            i = 1
            while i < len(args):
                arg = args[i]
                if arg in ("-S", "--split-string") or arg.startswith(("--split-string=", "-S")):
                    if arg in ("-S", "--split-string"):  # env -S 'ssh host' splits its value into words
                        script, rest = (args[i + 1] if i + 1 < len(args) else ""), args[i + 2:]
                    else:
                        script, rest = arg.split("=", 1)[1] if arg.startswith("--") else arg[2:], args[i + 1:]
                    if depth < MAX_DEPTH:
                        found.extend(_split(script + " " + _join(rest), depth + 1, state))
                    return found
                if arg in ("-u", "--unset", "-C", "--chdir"):
                    i += 2
                elif (arg.startswith("-") and arg != "-") or ASSIGNMENT.match(arg):
                    i += 1
                else:
                    break
            seen += args[:i]
            args = args[i:]
        elif program == "timeout":
            i = _skip_options(args, {"-s", "--signal", "-k", "--kill-after"})
            seen += args[:i + 1]
            args = args[i + 1:]  # the duration
        elif program == "nice":
            i = _skip_options(args, {"-n", "--adjustment"})
            seen += args[:i]
            args = args[i:]
        elif program in ("nohup", "builtin", "setsid", "chronic", "unbuffer"):
            i = _skip_options(args, set())
            seen += args[:i]
            args = args[i:]
        elif program == "command":
            i = _skip_options(args, set())
            if any(a in ("-v", "-V") for a in args[1:i]):
                break  # `command -v NAME` only looks NAME up
            seen += args[:i]
            args = args[i:]
        elif program == "exec":
            i = _skip_options(args, {"-a"})
            seen += args[:i]
            args = args[i:]
        elif program == "time":
            i = _skip_options(args, {"-f", "--format", "-o", "--output"})
            seen += args[:i]
            args = args[i:]
        elif program == "stdbuf":
            i = _skip_options(args, {"-i", "-o", "-e"})
            seen += args[:i]
            args = args[i:]
        elif program == "ionice":
            i = _skip_options(args, {"-c", "-n", "-p", "-P", "-u", "--class", "--classdata"})
            seen += args[:i]
            args = args[i:]
        elif program == "xargs":
            i = _skip_options(args, {"-a", "-d", "-E", "-I", "-L", "-n", "-P", "-s", "--arg-file", "--delimiter",
                                     "--max-lines", "--max-args", "--max-procs", "--max-chars", "--process-slot-var"})
            seen += args[:i]
            args = args[i:]
        elif program == "watch":
            i = _skip_options(args, {"-n", "--interval", "-d"})
            if depth < MAX_DEPTH and i < len(args):
                found.extend(_split(" ".join(args[i:]), depth + 1, state))
            return found
        elif program in ("uv", "uvx"):
            i, sub = 1, ([] if program == "uv" else ["tool", "run"])
            while i < len(args):
                arg = args[i]
                if arg == "--" and sub in UV_RUNS:
                    i += 1
                    break
                if sub in UV_RUNS and (arg == "--module" or arg.startswith(("--module=", "-m"))):
                    i = len(args)  # `uv run -m MODULE`: no command word
                elif arg in UV_VALUE_OPTIONS:
                    i += 2
                elif arg.startswith("-"):
                    i += 1
                elif sub in UV_RUNS:
                    break  # the command uv runs
                elif sub + [arg] in (["run"], ["tool"], ["tool", "run"]):
                    sub.append(arg)
                    i += 1
                else:
                    break
            if sub not in UV_RUNS or i >= len(args):
                break  # another uv subcommand, or `uv run -m MODULE` / a script with no command word
            seen += args[:i]
            args = args[i:]
        elif program in SHELLS:
            script = _shell_script(args)
            if script is not None and depth < MAX_DEPTH:
                found.extend(_split(script, depth + 1, state))
            found.append((args, seen))
            return found
        elif program == "eval":
            if depth < MAX_DEPTH:
                found.extend(_split(" ".join(args[1:]), depth + 1, state))
            return found
        else:
            break
    if args or seen:
        found.append((args, seen))
    return found


def commands(text: str) -> list[list[str]]:
    """The commands a shell command line runs, each as its words (the program first)."""
    return [words for words, _ in _split(text or "", 0, _State()) if words]


def words(text: str) -> list[str]:
    """Every word of every command, with redirection targets and dropped prefixes."""
    return [word for command, extra in _split(text or "", 0, _State()) for word in command + extra]


def unclosed(text: str) -> bool:
    """A quote, $( ), ${ }, <( ) or backquote is left open somewhere in the line (or in what it runs).

    The split of such a line may have swallowed the rest of it into one word, so the guards then
    also search the whole text the plain way (COMMAND_START + the program name)."""
    state = _State()
    _split(text or "", 0, state)
    return state.unclosed


# Where a command may start, for that plain-text search: the start of a line, after ; & | ( or `
# or $( (use with re.MULTILINE). The program may be given as a path (`/usr/bin/ssh`).
COMMAND_START = r"(?:^|[;&|(`])\s*(?:\S*/)?"


def guard_command(raw: str, *, unwrap_shell=False, default=None):
    """The command a guard checks, from the hook's stdin: tool_input.command of the payload (a list
    of words is joined with spaces), or the raw text when it is not JSON. Guards that match
    a script directly can request the body of an exact shell -c or -lc argv."""
    try:
        payload = json.loads(raw)
        command = payload.get("tool_input", {}).get("command", raw if default is None else default)
    except json.JSONDecodeError:
        command = raw
    if isinstance(command, list):
        if (unwrap_shell and len(command) == 3 and command[0] in ("sh", "bash", "/bin/sh", "/bin/bash", "/usr/bin/bash")
                and command[1] in ("-c", "-lc") and isinstance(command[2], str)):
            return command[2]
        command = " ".join(map(str, command))
    return command


def refused(command: str, v1_patterns, refuses, fallback) -> bool:
    """The guards' two-stage check. First the whole text the v1.0 way (any of v1_patterns), then
    refuses(argv) for every command of the line. When a quote or $( ) is left open, or the line
    cannot be split, the whole text is also searched with fallback."""
    if any(pattern.search(command) for pattern in v1_patterns):
        return True
    try:
        if any(refuses(argv) for argv in commands(command)):
            return True
        plain = unclosed(command)
    except Exception:  # noqa: BLE001 - fall back to the plain-text search, never let it through
        plain = True
    return plain and bool(fallback.search(command))


if __name__ == "__main__":
    import sys

    print(json.dumps(commands(sys.stdin.read()), ensure_ascii=False))
