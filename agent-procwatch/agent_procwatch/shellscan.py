"""Find background launches in a shell command, for procwatch's PreToolUse hook.

The command is read the way a shell splits it; nothing here reads stdin, the environment or the
process store.
"""

from __future__ import annotations

import re
from pathlib import Path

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
