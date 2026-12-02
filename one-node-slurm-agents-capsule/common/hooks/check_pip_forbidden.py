#!/usr/bin/env python3
"""Block direct pip invocations; use uv instead.

Checked twice. First the whole text the v1.0 way (_DIRECT_PIP_RE, _UV_PIP_MUTATE_RE), then every
command of the line (shell_words.py splits it, so a second line, a pipeline, $( ), `bash -c`,
env/timeout prefixes and /usr/bin/pip are all seen): pip, pip3, pip3.12 ...; `python -m pip`;
`uv pip` except list/show/freeze/check; and any of these after `uv run`. When a quote or $( ) is
left open, or the line cannot be split, the whole text is also searched at the start of any line
(FALLBACK_RE).
"""

from __future__ import annotations

import json
import re
import sys

sys.dont_write_bytecode = True  # no __pycache__ beside the hooks (the folder is shared, often read-only)
from shell_words import COMMAND_START, commands, name, unclosed

# Direct pip invocations are forbidden entirely
_DIRECT_PIP_RE = re.compile(r"(^|[|;&]\s*)pip[0-9.]*\s", re.IGNORECASE)
# uv pip install/uninstall/sync/compile are forbidden; uv pip list/show/freeze are OK
_UV_PIP_MUTATE_RE = re.compile(
    r"(^|[|;&]\s*)uv\s+pip\s+(?!list\b|show\b|freeze\b|check\b)",
    re.IGNORECASE,
)

PIP = re.compile(r"pip[0-9.]*", re.IGNORECASE)
PYTHON = re.compile(r"python[0-9.]*", re.IGNORECASE)
# uv pip subcommands that only read
UV_PIP_READ_ONLY = {"list", "show", "freeze", "check"}
# For a line the splitter could not close: the v1 search, at any command start of any line.
FALLBACK_RE = re.compile(
    COMMAND_START + r"(pip[0-9.]*(\s|$)|uv\s+(run\s+(\S+\s+)*)?pip\s+(?!(list|show|freeze|check)\b)"
    r"|python[0-9.]*\s+(-\S+\s+)*-m\s*pip\b)",
    re.IGNORECASE | re.MULTILINE,
)
# uv options that take a value (as the next word); the command of `uv run` comes after them.
UV_VALUE_OPTIONS = {
    "--directory", "--project", "--config-file", "--cache-dir", "--color", "--python", "-p", "--with",
    "--with-editable", "--with-requirements", "--package", "--extra", "--group", "--only-group", "--no-group",
    "--env-file", "--index", "--index-url", "-i", "--extra-index-url", "--default-index", "--find-links", "-f",
    "--python-platform", "--index-strategy", "--keyring-provider", "--resolution", "--prerelease",
    "--exclude-newer", "--link-mode", "--refresh-package", "--reinstall-package", "--upgrade-package", "-P",
    "--no-binary-package", "--no-build-package", "--config-setting", "-C", "--fork-strategy",
    "--allow-insecure-host", "--no-sources-package",
}


def python_runs_pip(argv: list[str]) -> bool:
    """`python -m pip ...`, also as -mpip or with options before -m."""
    i = 1
    while i < len(argv):
        arg = argv[i]
        i += 1
        if arg == "--" or not arg.startswith("-") or arg == "-":
            return False  # a script, or stdin: not -m
        if arg.startswith("--"):
            continue
        letters = arg[1:]
        for j, letter in enumerate(letters):
            if letter in "mcWX":
                value = letters[j + 1:]
                if not value:
                    value = argv[i] if i < len(argv) else ""
                    i += 1
                if letter in "mc":
                    return letter == "m" and bool(PIP.fullmatch(value))
                break  # -W / -X and their value
    return False


def uv_runs_pip(argv: list[str]) -> bool:
    i, subcommand = 1, []
    while i < len(argv) and len(subcommand) < 2:
        arg = argv[i]
        if subcommand == ["run"]:
            if arg in ("-m", "--module"):
                return i + 1 < len(argv) and bool(PIP.fullmatch(argv[i + 1]))
            if arg.startswith("--module="):
                return bool(PIP.fullmatch(arg.split("=", 1)[1]))
            if arg == "--":
                return forbidden(argv[i + 1:])
            if not arg.startswith("-"):
                return forbidden(argv[i:])  # the command uv runs
        if arg in UV_VALUE_OPTIONS:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        subcommand.append(arg)
        i += 1
    if subcommand[:1] == ["pip"]:
        return len(subcommand) < 2 or subcommand[1] not in UV_PIP_READ_ONLY
    return False


def forbidden(argv: list[str]) -> bool:
    if not argv:
        return False
    program = name(argv[0])
    if PIP.fullmatch(program):
        return True
    if PYTHON.fullmatch(program):
        return python_runs_pip(argv)
    if program == "uv":
        return uv_runs_pip(argv)
    return False


def _is_forbidden(command: str) -> bool:
    if _DIRECT_PIP_RE.search(command) or _UV_PIP_MUTATE_RE.search(command):
        return True
    try:
        if any(forbidden(argv) for argv in commands(command)):
            return True
        plain = unclosed(command)
    except Exception:  # noqa: BLE001 - fall back to the plain-text search, never let it through
        plain = True
    return plain and bool(FALLBACK_RE.search(command))


def main() -> int:
    raw = sys.stdin.read()
    command = ""
    try:
        payload = json.loads(raw)
        command = payload.get("tool_input", {}).get("command", raw)
    except json.JSONDecodeError:
        command = raw
    if isinstance(command, list):
        command = " ".join(map(str, command))
    if _is_forbidden(command):
        print(json.dumps({"decision": "block", "reason": "pip is forbidden. Use uv instead (uv add / uv sync / uv run). uv pip install is also forbidden."}))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
