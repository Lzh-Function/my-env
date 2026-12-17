"""Find background launches in a shell command, for procwatch's PreToolUse hook.

The command is read the way a shell splits it; nothing here reads stdin, the environment or the
process store.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from pathlib import Path

# Ways to leave a process running after the tool call returns. The command is read the way a shell
# splits it (quotes, comments, operators), so an "&" inside quotes or a comment does not count,
# `2>&1`, `&>` and `&&` are not backgrounding, and `bash -c '...'` is read inside as well.
SHELLS = {"bash", "sh", "dash", "zsh", "ksh"}
STDIN_PATHS = {"/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"}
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


@dataclass
class HereDocument:
    delimiter: Word
    strip_tabs: bool
    body: str = ""
    closed: bool = False


def here_bodies(text: str, start: int, pending: list[HereDocument]) -> int:
    """Each << on the line consumes one body, in order, after the command newline."""
    for doc in pending:
        i, lines, parts = start, [], []
        while i < len(text):
            end = text.find("\n", i)
            end = len(text) if end < 0 else end
            line = text[i:end]
            i = min(end + 1, len(text))
            # Before matching an unquoted delimiter, the shell joins lines
            # ending with an unescaped backslash. Preserve paired TeX slashes.
            if not doc.delimiter.quoted and end < len(text) and (len(line) - len(line.rstrip("\\"))) % 2:
                parts.append(line[:-1])
                continue
            if parts:
                parts.append(line)
                line = "".join(parts)
                parts.clear()
            if (line.lstrip("\t") if doc.strip_tabs else line) == doc.delimiter:
                doc.body, doc.closed = "".join(lines), True
                start = i
                break
            lines.append(line + "\n")
        else:
            # An incomplete redirect or an ambiguous << (e.g. a bit shift)
            # must not hide subsequent commands from the background check.
            doc.body = text[start:]
            return len(text)
    return start


def shell_tokens(command: str) -> list:
    """Shell words, operators and here-documents. Never tokenize document text as outer commands."""
    tokens: list = []
    pending = []
    heredoc = None
    arithmetic = 0
    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if command.startswith("\\\n", i):
            i += 2
            continue
        if c in " \t":
            i += 1
            continue
        if c == "#":  # a comment, up to the end of the line
            while i < n and command[i] != "\n":
                i += 1
            continue
        if c == "\n":
            tokens.append(c)
            i = here_bodies(command, i + 1, pending)
            pending, heredoc = [], None
            continue
        if command.startswith("<<<", i):
            tokens.append("<<<")
            i += 3
            continue
        if not arithmetic and command.startswith("<<", i):
            heredoc = command.startswith("<<-", i)
            i += 3 if heredoc else 2
            continue
        if c in OPERATOR_CHARS:
            j = i + 1
            while (j < n and command[j] in OPERATOR_CHARS and command[j] != "\n"
                   and not command.startswith("<<", j)):
                j += 1
            operator = command[i:j]
            # A shift in ((...)) / $((...)) must never consume the next
            # lines as data, even if the shift count appears on its own.
            if arithmetic or "((" in operator:
                arithmetic = max(0, arithmetic + operator.count("(") - operator.count(")"))
            tokens.append(operator)
            i = j
            continue
        text, quoted, start = [], False, i
        while i < n and command[i] not in " \t" and command[i] not in OPERATOR_CHARS:
            c = command[i]
            if command.startswith("\\\n", i):
                i += 2
            elif heredoc is not None and c == "$" and i + 1 < n and command[i + 1] in "'\"":
                i += 1  # $'END' and $"END" introduce a quoted delimiter
            elif c == "\\" and i + 1 < n:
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
        if heredoc is None:
            if not quoted and word.isdecimal() and i < n and command[i] in "<>":
                continue  # an explicit file descriptor, as in 0<<END sh
            tokens.append(word)
        else:
            doc = HereDocument(word, heredoc)
            pending.append(doc)
            tokens.append(doc)
            heredoc = None
    return tokens


def simple_commands(tokens: list) -> list:
    """Group redirects with their command, even for <<END cmd or cmd <<END | other."""
    found, words, docs, depth = [], [], [], 0
    redirect = False
    for token in tokens:
        if isinstance(token, HereDocument):
            docs.append(token)
            continue
        if isinstance(token, Word):
            if not redirect:
                words.append(token)
            redirect = False
            continue
        redirect = token in ("<", ">", ">>", "<<<", "<>", "&>", "&>>", ">&", "<&", ">|")
        if redirect or token in ("<(", ">("):
            depth += token.count("(")  # <(...) and >(...) open a command of their own
            continue
        found.append((words, token, depth, docs))
        words, docs = [], []
        depth += token.count("(") - token.count(")")
    if words or docs:
        found.append((words, "", depth, docs))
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
        if word.assignment or (not word.quoted and word in
                               ("if", "then", "elif", "else", "while", "until", "do", "!", "{")):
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


def shell_source(words: list, index: int) -> tuple[str | None, bool]:
    """Return the shell's -c program, if any, and whether stdin supplies the script."""
    pos, stdin = index + 1, False
    while pos < len(words):
        option = words[pos]
        pos += 1
        if option == "--":
            break
        if option in ("--rcfile", "--init-file", "-o", "-O"):
            pos += 1
        elif option.startswith("--"):
            continue
        elif not option.startswith("-") or option == "-":
            return None, stdin or option == "-" or option in STDIN_PATHS
        elif "c" in option:
            return (words[pos] if pos < len(words) else None), False
        elif "s" in option:
            stdin = True
    return None, stdin or pos >= len(words) or words[pos] in STDIN_PATHS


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
            program, _ = shell_source(words, index)
            if program:
                inner = backgrounding(program, depth + 1)
                if inner:
                    return inner
        if name == "eval" and depth < MAX_DEPTH:
            inner = backgrounding(" ".join(words[index + 1:]), depth + 1)
            if inner:
                return inner
    return None


def substitutions(body: str, depth: int):
    """Unquoted here-documents expand command substitutions, even inside literal quote marks."""
    i = 0
    while i < len(body):
        if body[i] == "\\":
            i += 2
            continue
        backtick = body[i] == "`"
        if not backtick and not body.startswith("$(", i):
            i += 1
            continue
        start = i = i + (1 if backtick else 2)
        level, quote, quoted_start = 1, "", 0
        while i < len(body):
            c = body[i]
            if c == "\\" and quote != "'":
                i += 2
                continue
            if backtick:
                if c == "`":
                    break
            elif quote:
                if c == quote:
                    if quote == '"' and depth < MAX_DEPTH:
                        yield from substitutions(body[quoted_start:i], depth + 1)
                    quote = ""
            elif c in "'\"`":
                quote, quoted_start = c, i + 1
            elif c == "(":
                level += 1
            elif c == ")":
                level -= 1
                if not level:
                    break
            i += 1
        inner = body[start:i]
        if not backtick and inner.startswith("(") and inner.endswith(")") and depth < MAX_DEPTH:
            # Arithmetic uses & as an operator. Only commands inside it can launch work.
            yield from substitutions(inner[1:-1], depth + 1)
        else:
            yield inner
        i += 1


def reads_script(words: list, depth: int) -> bool:
    """'bash -c cat' reads data, while 'bash -c sh' passes it on as a script."""
    for position in command_positions(words):
        if words[position] in ("source", ".") and any(w in STDIN_PATHS for w in words):
            return True
        if Path(words[position]).name in SHELLS:
            program, stdin = shell_source(words, position)
            if stdin or depth >= MAX_DEPTH:
                return True
            if program:
                inner = simple_commands(shell_tokens(program))
                if any(reads_script(part, depth + 1) for part, *_ in inner):
                    return True
    return False


def script_input(commands: list, index: int, depth: int) -> bool:
    """Check the redirect's own command and the rest of its pipeline."""
    while index < len(commands):
        words, operator, _, _ = commands[index]
        if reads_script(words, depth):
            return True
        if operator not in ("|", "|&"):
            break
        index += 1
        while index < len(commands) and not commands[index][0] and commands[index][1] == "\n":
            index += 1
    return False


def backgrounding(command: str, depth: int = 0) -> str | None:
    """Which background launch a shell command uses, or None. procwatch's own commands are fine
    (`procwatch start t -- bash -c 'a &'`), and so are jobs started with & and waited for by a
    plain `wait` later in the same command."""
    commands = simple_commands(shell_tokens(command))
    for index, (words, operator, level, docs) in enumerate(commands):
        if docs and depth < MAX_DEPTH:
            script = script_input(commands, index, depth)
            for doc in docs:
                if not doc.delimiter.quoted:
                    for inner in substitutions(doc.body, depth):
                        found = backgrounding(inner, depth + 1)
                        if found:
                            return found
                if script or not doc.closed:
                    found = backgrounding(doc.body, depth + 1)
                    if found:
                        return found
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
            for later, _operator, later_level, _docs in commands[index + 1:]:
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
    commands = [words for words, _operator, _depth, _docs in simple_commands(shell_tokens(command)) if words]
    return bool(commands) and all(is_procwatch(words) for words in commands)


def shell_command(command) -> str:
    """Preserve literal argv arguments and unwrap a shell's complete command string."""
    if isinstance(command, str):
        return command
    if isinstance(command, list) and command and all(isinstance(word, str) for word in command):
        if len(command) == 3 and Path(command[0]).name in SHELLS and command[1] in ("-c", "-lc"):
            return command[2]
        return shlex.join(command)
    return ""


def pretool_denial(command, run_in_background=False) -> str | None:
    """The independent hook and the parent preflight must agree before a lease is acquired."""
    text = shell_command(command)
    if text and run_in_background and not only_procwatch(text):
        return "run_in_background"
    return backgrounding(text)
