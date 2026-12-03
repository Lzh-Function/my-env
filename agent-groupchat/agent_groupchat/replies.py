"""Reading the models' replies and the user's lines: passes, conclusions, errors, mentions, memos."""

from __future__ import annotations

import re

from .texts import CONCLUSION, FRAME, HEADINGS, MEMO

ENTRY_LIMIT = 6000  # characters of one entry in a turn's message: a longer one keeps its start and its end
ENTRY_TAIL = 1500
ERROR_REPLY = 600  # a reply this short that reads like a CLI's error message is one
PASS = re.compile(r"^\s*PASS\s*[。.!！]?\s*$", re.IGNORECASE)

# What a CLI writes as its whole reply when the turn failed: its own error line, at the start of a
# short reply. Words like "429" or "rate limit" inside an answer do not count (a talk may be about them).
ERRORS = (
    ("limit", re.compile(r"^\s*(API Error: (429|529)\b|Claude AI usage limit reached|"
                         r"You've (hit|reached) your (usage |weekly |5-hour )?limit|"
                         r"(5-hour|weekly|session|usage) limit reached|Rate limit reached for|"
                         r"Quota exceeded|RESOURCE_EXHAUSTED)", re.IGNORECASE)),
    ("login", re.compile(r"^\s*(API Error: 40[13]\b|Invalid API key|Please run /login|"
                         r"OAuth token (has )?expired|Not logged in|Your access token could not be refreshed|"
                         r"Your refresh token)", re.IGNORECASE)),
    ("error", re.compile(r"^\s*(API Error\b|stream error\b|stream disconnected before completion)", re.IGNORECASE)),
)
ACKS = {"ok", "okay", "おk", "おけ", "了解", "了解です", "了解しました", "りょ", "りょうかい", "承知", "承知しました",
        "ありがとう", "ありがと", "ありがとうございます", "ありがとうございました", "thanks", "thank you", "thx", "ty",
        "サンキュー", "サンクス", "どうも", "なるほど", "はい", "うん", "👍", "🙏", "🙇", "👌"}
MENTION = re.compile(r"(?<![A-Za-z0-9_.@/])@(claude|codex|antigravity|all)(?![A-Za-z0-9_])", re.IGNORECASE)
NOMINATION = re.compile(r"^\s*(?:→|->|⇒)\s*(なし|none|(?:claude|codex|antigravity)"
                        r"(?:\s*[,、，]\s*(?:claude|codex|antigravity))*)\s*[。.]?\s*$", re.IGNORECASE)


def shorten(text: str, limit: int = ENTRY_LIMIT, tail: int = ENTRY_TAIL) -> str:
    """One entry cut to about LIMIT characters: its start and its end, with how much was left out."""
    if len(text) <= limit:
        return text
    head = limit - tail - 40
    return f"{text[:head]}\n（…長すぎるため、途中の {len(text) - head - tail} 字を省きました…）\n{text[-tail:]}"


def is_pass(text: str) -> bool:
    return bool(PASS.match(text or ""))


def is_conclusion(text: str) -> bool:
    return (text or "").lstrip().startswith(CONCLUSION)


def framed(text: str) -> str:
    """Every line of one speaker's words starts with the frame: no line of it reads as a speaker's line."""
    return "\n".join(FRAME + line for line in (text.splitlines() or [""]))


def framed_entry(text: str) -> str:
    """One entry as passed on: blank-line runs cut to two, shortened, framed, and kept within about
    ENTRY_LIMIT characters with its frame (each line adds two)."""
    text = re.sub(r"\n[ \t]*(?:\n[ \t]*){2,}", "\n\n\n", str(text))
    limit = ENTRY_LIMIT
    while True:
        result = framed(shorten(text, limit, min(ENTRY_TAIL, limit // 4)))
        if len(result) <= ENTRY_LIMIT + 1000 or limit <= 600:
            return result
        limit = limit * 2 // 3


def error_kind(reply: str) -> str | None:
    """Why a reply is no reply: empty, or a short text that starts with the CLI's own error line."""
    if not reply.strip():
        return "empty"
    if len(reply) > ERROR_REPLY or is_conclusion(reply) or is_pass(reply):
        return None
    for kind, pattern in ERRORS:
        if pattern.search(reply):
            return kind
    return None


def without_code(text: str) -> str:
    text = re.sub(r"```.*?(```|$)", " ", text, flags=re.DOTALL)
    return re.sub(r"`[^`\n]*`", " ", text)


def mentions(lines: list[str], members: list[str]) -> list[str] | None:
    """The models the user named (@codex), in order; None when no one (or @all) was named."""
    named = []
    for line in lines:
        for name in MENTION.findall(without_code(line)):
            name = name.lower()
            if name == "all":
                return None
            if name in members and name not in named:
                named.append(name)
    return named or None


def acknowledgement(text: str) -> bool:
    """A bare "ok", "了解", "ありがとう": the user is not asking anything."""
    word = re.sub(r"[\s。、．，.,!！?？〜~ー…・wｗ笑]+$", "", text.strip()).strip().lower()
    return word in ACKS


def nomination(reply: str) -> list[str] | None:
    """The lead's choice of who speaks next, from its reply's last line: [] for no one, None when
    it chose nothing."""
    lines = [line for line in reply.splitlines() if line.strip()]
    if not lines:
        return None
    found = NOMINATION.match(lines[-1])
    if not found:
        return None
    names = found.group(1).lower()
    if names in ("なし", "none"):
        return []
    chosen = []
    for name in re.split(r"\s*[,、，]\s*", names):
        if name not in chosen:
            chosen.append(name)
    return chosen


def split_memo(text: str) -> tuple[str, str]:
    """(the reply, its memo): the memo is what follows the last line that starts with 【メモ】."""
    lines = text.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].lstrip().startswith(MEMO):
            first = lines[index].lstrip()[len(MEMO):].strip()
            memo = "\n".join([first] + lines[index + 1:]).strip()
            return "\n".join(lines[:index]).strip(), memo
    return text, ""


def fields_of(text: str) -> dict:
    """The conclusion's headed lines (反対意見：…), each up to the next heading."""
    found = {}
    pattern = re.compile(r"^[\s#*>\-・]*(" + "|".join(HEADINGS) + r")[\s*]*[:：]\s*(.*)$")
    current = None
    for line in text.splitlines():
        match = pattern.match(line)
        if match:
            current = match.group(1)
            found[current] = match.group(2).strip()
        elif current is not None:
            found[current] = (found[current] + "\n" + line).strip() if line.strip() else found[current]
    return found


def number(text: str) -> bool:
    """Digits 0-9 only (str.isdigit also takes "²" and "①", which int() refuses)."""
    return bool(re.fullmatch(r"[0-9]{1,6}", text))
