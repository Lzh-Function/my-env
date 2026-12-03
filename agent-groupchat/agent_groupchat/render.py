"""The chat record on the terminal, and Codex's usage figures in words."""

from __future__ import annotations

from datetime import datetime

from .chat import NAMES, printable

COLORS = {"user": "1;36", "claude": "1;33", "codex": "1;32", "antigravity": "1;34", "moderator": "2"}


def clock(seconds: float) -> str:
    return datetime.fromtimestamp(seconds).strftime("%H:%M")


def is_hidden(entry: dict, state: dict) -> bool:
    """A proposal whose author is not revealed yet (the user has not picked)."""
    proposal = state.get("proposal") or {}
    return (entry.get("kind") in ("proposal", "memo") and (entry.get("kind") == "proposal" or "label" in entry)
            and proposal.get("open") is True
            and (entry.get("n") in (proposal.get("entries") or []) or entry.get("n", 0) > proposal.get("since", 10 ** 9)))


def show(entry: dict, lead: str = "", color: bool = True, anonymous: bool = False) -> str:
    """One entry for the terminal. anonymous: a proposal whose author is not revealed yet."""
    who = entry["who"]
    name = "あなた" if who == "user" else NAMES.get(who, who)
    if who == lead:
        name += "（代表）"
    if entry["kind"] == "memo" and anonymous:
        name = f"案 {str(entry.get('label') or '?')[:2]}"
        who = "moderator"
    if entry["kind"] == "proposal":
        label = str(entry.get("label") or "?")[:2]
        name = f"案 {label}" if anonymous else f"案 {label}（{NAMES.get(who, who)}）"
        who = "moderator" if anonymous else who
    if entry["kind"] == "whisper":
        to = entry.get("to") if isinstance(entry.get("to"), str) else "?"
        name = f"あなた → {NAMES.get(to, to)}（耳打ち）"
    label = {"pass": "（パス）", "conclusion": "【結論】", "late": "（遅れて届いた返事）"}.get(entry["kind"], "")
    head = f"{clock(entry['at'])} {printable(name)}"
    if color:
        head = f"\033[{COLORS.get(who, '1')}m{head}\033[0m"
    text = printable(entry.get("text", ""))
    if entry["kind"] == "note":
        line = f"{clock(entry['at'])} ── {text}"
        return f"\033[2m{line}\033[0m" if color else line
    if entry["kind"] == "memo":
        lines = [f"{clock(entry['at'])} {printable(name)} のメモ（ほかのモデルには渡していません）"]
        lines += ["  " + part for part in text.splitlines()]
        return "\n".join(f"\033[2m{line}\033[0m" for line in lines) if color else "\n".join(lines)
    if entry["kind"] == "missing":
        line = f"{head} （返事なし：{text}）"
        reply = printable(entry.get("reply") or "") if isinstance(entry.get("reply"), str) else ""
        return line + ("\n" + "\n".join("  " + part for part in reply.splitlines()) if reply.strip() else "")
    if entry["kind"] == "pass":
        return f"{head} {label}"
    return head + (" " + label if label else "") + "\n" + "\n".join("  " + line for line in text.splitlines())


def new_lines(group, after: int, color: bool):
    """The entries after entry AFTER, each as (its lines for the terminal, its number), one at a time:
    what the moderator's chat window and `agentrun group show` print."""
    state = group.state()
    lead = state.get("lead", "")
    for entry in group.entries():
        if entry["n"] > after:
            yield show(entry, lead, color, anonymous=is_hidden(entry, state)), entry["n"]
            after = entry["n"]


def percent(value: float) -> str:
    return f"{value:.0f}%"


def quota_text(limits: dict | None) -> str:
    if not limits:
        return "codex の利用枠は分かりません（codex の記録に残量の情報がありません）"
    parts = []
    for window, label in (("primary", "短い枠"), ("secondary", "長い枠")):
        value = limits.get(window)
        if not value:
            continue
        minutes = value.get("window_minutes")
        if minutes == 300:
            label = "5時間枠"
        elif minutes == 10080:
            label = "週の枠"
        when = stamp(value.get("resets_at"))
        reset = f"、{when} に戻る" if when else ""
        parts.append(f"{label} {percent(value['used_percent'])} 使用{reset}")
    at = stamp(limits.get("at"))
    seen = f"（{at} 時点）" if at else ""
    return "codex の利用枠：" + "、".join(parts) + seen


def stamp(value) -> str:
    """A time for the screen, or "" for a value that is not one (Codex's record is the model's to write)."""
    try:
        return datetime.fromtimestamp(float(value)).strftime("%m/%d %H:%M") if value else ""
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def used_now(limits: dict | None, now: float) -> float:
    """The highest share of a Codex window still in force (a window whose reset time has passed
    no longer counts: the figure is from before the reset)."""
    used = 0.0
    for window in ("primary", "secondary"):
        value = (limits or {}).get(window)
        if not isinstance(value, dict):
            continue
        resets = value.get("resets_at")
        if isinstance(resets, (int, float)) and resets <= now:
            continue
        try:
            used = max(used, float(value.get("used_percent") or 0.0))
        except (TypeError, ValueError):
            continue
    return used
