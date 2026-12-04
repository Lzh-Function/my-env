#!/usr/bin/env python3
"""Draw the READMEs' tmux screens (SVG) from a real tmux.

    python3 docs/images/screens.py            # writes docs/images/tmux-windows.svg and
                                              # ../agent-groupchat/docs/images/group-chat.svg

Nothing of yours is touched: a tmux server of its own (TMUX_TMPDIR and HOME in a temporary folder)
and no Slurm, no container, no agent. The windows are opened by the real code:

- agentrun's session `agentrun`: tmux_windows.py `session` (the window names and colours are those
  the launcher gives, by window_label and the window's kind: `<repository>·<agent>`, and
  `監督·<agent>` with the overseer's yellow tab);
- the group chat: agent_groupchat.launch.open_windows (the chat window split with the input pane,
  one window per model); the input pane runs the real `agentgroup say`, and the chat pane prints a
  sample record with the moderator's own printing (render.new_lines, Moderator.status).

What the agents themselves draw (Claude Code's, Codex's, agy's screens) is not drawn: no agent
runs here. Those panes show a short placeholder text. The status line's right part (host name and
clock) is set to a fixed text so that no real host name ends up in the picture.

A second tmux attaches to the first inside one of its panes; capturing that pane (with colours)
gives the whole screen as you see it: tabs, pane borders and all. The capture is drawn as SVG cell
by cell (wide characters take two cells, as in tmux).
"""

import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
CAPSULE = HERE.parent.parent
GROUPCHAT = CAPSULE.parent / "agent-groupchat"
COLS = 108  # the screen's width; its height is given per screen

# ---------------------------------------------------------------------------
# Running tmux
# ---------------------------------------------------------------------------


class Screens:
    def __init__(self, root, rows):
        self.root = Path(root)
        self.rows = rows
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = dict(os.environ)
        for name in ("TMUX", "TMUX_PANE"):
            self.env.pop(name, None)
        self.env.update(HOME=str(self.home), TMUX_TMPDIR=str(self.root), LANG="C.UTF-8", LC_ALL="C.UTF-8",
                        TERM="xterm-256color", TZ="Asia/Tokyo", SHELL="/bin/bash",
                        PS1="$ ", AGENTRUN_LAUNCHER="agentrun")
        os.environ.clear()
        os.environ.update(self.env)  # the modules run here (tmux_windows, launch) call plain `tmux`
        time.tzset()  # the sample talk's clock times are made here and printed in the chat pane
        # A session nobody looks at keeps the server up while the options are set.
        self.tmux("-f", "/dev/null", "new-session", "-d", "-x", str(COLS), "-y", str(self.rows), "-s", "keep")
        # Sessions made later (by agentrun's code, without a size) get the screen's size from the start.
        self.tmux("set-option", "-g", "default-size", f"{COLS}x{self.rows}")
        self.tmux("set-option", "-g", "default-terminal", "tmux-256color")
        self.tmux("set-option", "-g", "status-right", '"login01" 14:05 04-Dec-26')

    def tmux(self, *args, check=True):
        result = subprocess.run(["tmux", "-u", *args], capture_output=True, text=True, env=self.env)
        if check and result.returncode:
            raise RuntimeError(f"tmux {' '.join(args)}: {result.stderr.strip()}")
        return result.stdout

    def wait_for(self, target, text, seconds=10):
        end = time.time() + seconds
        while time.time() < end:
            if text in self.tmux("capture-pane", "-p", "-t", target):
                return
            time.sleep(0.1)
        raise RuntimeError(f"{target} never showed {text!r}:\n" + self.tmux("capture-pane", "-p", "-t", target))

    def screen(self, session):
        """The whole screen of a client attached to SESSION, with colours: attach inside a pane of
        a second tmux server (its own socket, no status line) and capture that pane."""
        outer = ["-L", "outer", "-f", "/dev/null"]
        self.tmux(*outer, "new-session", "-d", "-x", str(COLS), "-y", str(self.rows), "-s", "view",
                  f"env -u TMUX tmux -u attach-session -t ={session}")
        self.tmux(*outer, "set-option", "-g", "status", "off")
        self.tmux(*outer, "set-option", "-g", "default-terminal", "tmux-256color")
        time.sleep(1.5)
        text = self.tmux(*outer, "capture-pane", "-e", "-p", "-t", "view")
        self.tmux(*outer, "kill-server", check=False)
        return text

    def close(self):
        self.tmux("kill-server", check=False)


def write_script(path, lines):
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o700)
    return path


PLACEHOLDER = """\
import sys
lines = sys.argv[1:]
print()
for line in lines:
    print("  \\033[2m" + line + "\\033[0m" if line else "")
sys.stdout.flush()
import time
while True:
    time.sleep(3600)
"""


def placeholder(root, name, lines):
    program = root / "placeholder.py"
    if not program.exists():
        program.write_text(PLACEHOLDER, encoding="utf-8")
    words = " ".join("'" + line.replace("'", "'\\''") + "'" for line in lines)
    return write_script(root / f"{name}.sh", ["#!/bin/bash", f"exec python3 {program} {words}"])


# ---------------------------------------------------------------------------
# agentrun's session
# ---------------------------------------------------------------------------

def agentrun_screen(screens):
    sys.path.insert(0, str(CAPSULE / "runtime/agentrun"))
    import tmux_windows

    repo = screens.home / "projects/myproj"
    repo.mkdir(parents=True)
    runs = screens.home / "runs"
    agent_screen = [
        "（ここに、計算ノードのコンテナの中で動く Claude Code の画面が出ます）",
        "",
        "下の緑の行が tmux のタブです。いまの窓に * が付きます。",
        "  Ctrl-b n / Ctrl-b p   次・前の窓（タブのクリックでも切り替わります）",
        "  Ctrl-b w              窓の一覧から選ぶ",
        "  Ctrl-b d              tmux から抜ける（セッションは動いたまま）",
        "",
        "あとで戻るとき:  agentrun attach        （run を指定すると、その窓へ）",
        "窓の一覧:        agentrun ps / agentrun tmux status",
    ]
    workspace = screens.home / "shared/overseer"
    workspace.mkdir(parents=True)
    for kind, agent, where in (("overseer", "claude", workspace), ("session", "codex", repo),
                               ("session", "claude", repo)):
        name = tmux_windows.window_label(where, agent, kind)
        run = runs / tmux_windows.file_stem(f"{kind}-{agent}")
        run.mkdir(parents=True)
        lines = agent_screen if name == "myproj·claude" else [f"（{name} の画面）"]
        script = placeholder(screens.root, tmux_windows.file_stem(f"{kind}-{agent}"), lines)
        # No name given: the window is named by window_label, as the launcher's windows are.
        rc = tmux_windows.open_session(str(run), str(where), "", ["bash", str(script)], kind=kind,
                                       repo=str(where), agent=agent)
        if rc:
            raise RuntimeError(f"tmux_windows.open_session {name}: exit {rc}")
    screens.wait_for("=agentrun:myproj·claude", "Ctrl-b d")
    return screens.screen("agentrun")


# ---------------------------------------------------------------------------
# The group chat
# ---------------------------------------------------------------------------

def at(clock):
    hour, minute, second = (int(part) for part in clock.split(":"))
    return datetime(2026, 12, 4, hour, minute, second).timestamp()


# A sample talk. (who, kind, clock, text); "status" lines are the moderator's passing remarks.
TALK = [
    ("user", "say", "14:02:10", "実験の結果を保存する形式、CSV と Parquet のどちらがいい？"),
    ("status", "", "", "claude の番です"),
    ("claude", "say", "14:02:41", "列が 50 を超えて 1 日数 GB 出るなら Parquet です。読み込みが速く、型も残ります。\n"
                                  "→ codex 速さの見積もりをお願いします。"),
    ("status", "", "", "codex の番です"),
    ("codex", "say", "14:03:20", "手元の 2 GB の CSV で試すと、pandas の読み込みが 41 秒 → Parquet で 3 秒でした。\n"
                                 "ただし、Excel で開きたい人には CSV も残したほうが親切です。"),
    ("status", "", "", "antigravity の番です"),
    ("antigravity", "pass", "14:03:52", ""),
    ("claude", "conclusion", "14:04:30", "本体は Parquet で保存し、人が見る要約だけ CSV で書き出しましょう。\n"
                                         "変換は実験の最後に 1 回だけ行います。"),
    ("memo", "", "14:04:30", "CSV の要約は 1 万行までにしておくと、Excel でも開けます。"),
]


def group_screen(screens):
    sys.path.insert(0, str(GROUPCHAT))
    from agent_groupchat import launch
    from agent_groupchat.chat import Group, write_json
    from agent_groupchat.moderator import Moderator

    folder = screens.home / "shared/groups/20261204-140155"
    folder.mkdir(parents=True)
    write_json(folder / "group.json", {"version": 1, "members": ["claude", "codex", "antigravity"],
                                       "created_at": at("14:01:55")})
    group = Group(folder)
    group.save_state({"lead": "claude", "rounds": 5, "seen": {}, "absent": [], "active": False})
    entries, number = [], 0
    for who, kind, clock, text in TALK:
        if who == "status":
            continue
        number += 1
        entry = {"n": number, "at": at(clock), "who": who, "kind": kind, "text": text}
        if who == "memo":
            entry.update(who="claude", kind="memo")
        entries.append(entry)
    group.record.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries), encoding="utf-8")

    # The chat pane: what `agentgroup moderate` prints, line by line, with the moderator's own code.
    talk = screens.root / "talk.json"
    talk.write_text(json.dumps(TALK, ensure_ascii=False), encoding="utf-8")
    printer = screens.root / "chat.py"
    printer.write_text(f"""\
import json, sys, time
sys.path.insert(0, {str(GROUPCHAT)!r})
from agent_groupchat.chat import Group
from agent_groupchat.render import show
from agent_groupchat.moderator import Moderator
group = Group({str(folder)!r})
members = "、".join(m + ("（代表）" if m == group.state()["lead"] else "") for m in group.members)
print(f"グループチャット {{group.name}}：{{members}}。下の欄で発言します（/help で使い方）。", flush=True)
class Out:
    color = True
    def out(self, text):
        print(text, flush=True)
entries = iter(group.entries())
for who, kind, clock, text in json.load(open({str(talk)!r}, encoding="utf-8")):
    if who == "status":
        Moderator.status(Out(), text)
    else:
        print(show(next(entries), group.state()["lead"]), flush=True)
time.sleep(100000)
""", encoding="utf-8")

    def moderator_script(group, job):
        return launch.script(group, "moderator", [f"python3 {printer}"], "")

    def member_script(group, agent, job, delay, resume_run):
        return placeholder(screens.root, agent, [f"（{agent} の監督セッションの画面）"])

    launch.moderator_script = moderator_script
    launch.member_script = member_script
    name = launch.open_windows(group, "12345", resume=False)
    screens.wait_for(f"={name}:chat.1", "あなた>")
    screens.tmux("send-keys", "-t", f"={name}:chat.1", "-l", "@codex 変換のスクリプトも書ける？")
    screens.wait_for(f"={name}:chat.0", "Excel でも開けます")
    return screens.screen(name)


# ---------------------------------------------------------------------------
# ANSI capture → cells → SVG
# ---------------------------------------------------------------------------

BG, FG = "#1b1e26", "#d4d8e0"
PALETTE = ["#1b1e26", "#e06c75", "#98c379", "#e5c07b", "#61afef", "#c678dd", "#56b6c2", "#d4d8e0",
           "#5c6370", "#ef8891", "#b0dc90", "#f0d090", "#82c0f5", "#d79ae6", "#7fcfd8", "#ffffff"]
SGR = re.compile(r"\x1b\[([0-9;:]*)m")


def color256(n):
    if n < 16:
        return PALETTE[n]
    if n < 232:
        n -= 16
        steps = [0, 95, 135, 175, 215, 255]
        return "#%02x%02x%02x" % (steps[n // 36], steps[n // 6 % 6], steps[n % 6])
    level = 8 + (n - 232) * 10
    return "#%02x%02x%02x" % (level, level, level)


def width(char):
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def cells(capture):
    """[[(char, style), ...] per row]; a wide character is followed by a None cell."""
    rows = []
    style = {}
    lines = capture.split("\n")
    if lines and not lines[-1]:
        lines.pop()  # the newline after the last row
    for line in lines:
        row = []
        position = 0
        for match in list(SGR.finditer(line)) + [None]:
            end = match.start() if match else len(line)
            for char in line[position:end]:
                w = width(char)
                if w == 0:
                    continue
                row.append((char, dict(style)))
                if w == 2:
                    row.append((None, dict(style)))
            if not match:
                break
            position = match.end()
            codes = [int(c) if c else 0 for c in re.split("[;:]", match.group(1))] or [0]
            i = 0
            while i < len(codes):
                code = codes[i]
                if code == 0:
                    style = {}
                elif code in (1, 2, 3, 4, 7):
                    style[{1: "bold", 2: "dim", 3: "italic", 4: "underline", 7: "reverse"}[code]] = True
                elif code == 22:
                    style.pop("bold", None)
                    style.pop("dim", None)
                elif code in (23, 24, 27):
                    style.pop({23: "italic", 24: "underline", 27: "reverse"}[code], None)
                elif 30 <= code <= 37 or 90 <= code <= 97:
                    style["fg"] = PALETTE[code - 30 if code < 90 else code - 82]
                elif 40 <= code <= 47 or 100 <= code <= 107:
                    style["bg"] = PALETTE[code - 40 if code < 100 else code - 92]
                elif code == 39:
                    style.pop("fg", None)
                elif code == 49:
                    style.pop("bg", None)
                elif code in (38, 48) and i + 1 < len(codes):
                    key = "fg" if code == 38 else "bg"
                    if codes[i + 1] == 5 and i + 2 < len(codes):
                        style[key] = color256(codes[i + 2])
                        i += 2
                    elif codes[i + 1] == 2 and i + 4 < len(codes):
                        style[key] = "#%02x%02x%02x" % tuple(codes[i + 2:i + 5])
                        i += 4
                i += 1
        # tmux leaves out trailing blanks: the rest of the line keeps the last background (the status line).
        fill = {"bg": style["bg"]} if "bg" in style else {}
        row += [(" ", fill)] * (COLS - len(row))
        rows.append(row[:COLS])
    return rows


def colors(style):
    fg, bg = style.get("fg", FG), style.get("bg")
    if style.get("reverse"):
        fg, bg = bg or BG, fg
    return fg, bg


CW, LH, FONT = 9, 19, 15  # cell width, line height, font size (px): a monospace font's 0.6 em is one cell
PAD, LEFT, BAR = 16, 40, 30  # padding inside the window, left edge of the screen (room for marks), title bar
FONTS = ("'SFMono-Regular', 'Cascadia Mono', 'DejaVu Sans Mono', Consolas, 'Noto Sans Mono CJK JP', "
         "'Noto Sans CJK JP', 'Hiragino Sans', 'Yu Gothic', 'BIZ UDGothic', monospace")


def svg(rows, title, badges, label):
    """BADGES: [(number, row, column)] numbered marks drawn over the screen (column -2: left of it)."""
    width_px = LEFT + COLS * CW + PAD
    height_px = len(rows) * LH + 2 * PAD + BAR
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width_px}" height="{height_px}" '
           f'viewBox="0 0 {width_px} {height_px}" xml:space="preserve" role="img" aria-label="{html.escape(label)}">',
           f'<title>{html.escape(label)}</title>',
           f'<rect width="{width_px}" height="{height_px}" rx="10" fill="{BG}"/>',
           f'<rect width="{width_px}" height="{BAR}" rx="10" fill="#2a2e38"/>',
           f'<rect y="{BAR - 10}" width="{width_px}" height="10" fill="#2a2e38"/>']
    for i, color in enumerate(("#ff5f57", "#febc2e", "#28c840")):
        out.append(f'<circle cx="{18 + i * 20}" cy="{BAR / 2}" r="6" fill="{color}"/>')
    out.append(f'<text x="{width_px / 2}" y="{BAR / 2 + 5}" fill="#9aa0ac" font-size="13" text-anchor="middle" '
               f'font-family="{FONTS}">{html.escape(title)}</text>')
    top = BAR + PAD
    for r, row in enumerate(rows):
        y = top + r * LH
        # Backgrounds, merged into runs.
        c = 0
        while c < COLS:
            _, bg = colors(row[c][1])
            start = c
            while c < COLS and colors(row[c][1])[1] == bg:
                c += 1
            if bg:
                out.append(f'<rect x="{LEFT + start * CW}" y="{y}" width="{(c - start) * CW}" height="{LH}" fill="{bg}"/>')
        # Text: each wide character on its own cell (a <text> of its own: not every SVG renderer
        # takes a list of x positions); narrow characters in runs of one style, set to the run's
        # exact width in cells (textLength), so that a font a little wider or narrower than a cell
        # cannot shift the columns.
        c = 0
        while c < COLS:
            char, style = row[c]
            if char is None or char == " ":
                c += 1
                continue
            wide = c + 1 < COLS and row[c + 1][0] is None
            start, chars = c, []
            while c < COLS and row[c][0] is not None and row[c][1] == style:
                is_wide = c + 1 < COLS and row[c + 1][0] is None
                if is_wide != wide or (row[c][0] == " " and all(cell[0] == " " for cell in row[c:c + 2])):
                    break  # a change of width, or two blanks: the next run starts at its own cell
                chars.append(row[c][0])
                c += 2 if is_wide else 1
            text = "".join(chars).rstrip(" ")
            fg, _ = colors(style)
            attrs = [f'fill="{fg}"']
            if style.get("bold"):
                attrs.append('font-weight="bold"')
            if style.get("dim"):
                attrs.append('opacity="0.62"')
            if style.get("underline"):
                attrs.append('text-decoration="underline"')
            attrs = " ".join(attrs)
            if wide:
                for i, char in enumerate(text):
                    out.append(f'<text x="{LEFT + (start + 2 * i) * CW}" y="{y + LH - 5}" {attrs}>{html.escape(char)}</text>')
            else:
                out.append(f'<text x="{LEFT + start * CW}" y="{y + LH - 5}" textLength="{len(text) * CW}" '
                           f'lengthAdjust="spacingAndGlyphs" {attrs}>{html.escape(text)}</text>')
    for number, r, c in badges:
        cx, cy = LEFT + c * CW, top + r * LH + LH / 2
        out.append(f'<circle cx="{cx}" cy="{cy}" r="10" fill="#f5a524" stroke="{BG}" stroke-width="2"/>')
        out.append(f'<text x="{cx}" y="{cy + 4.5}" fill="#1b1e26" font-size="13" font-weight="bold" '
                   f'text-anchor="middle" font-family="sans-serif">{number}</text>')
    out.append("</svg>")
    # One font setting for the screen's text (the badges and title set their own).
    out.insert(2, f'<style>text{{font-family:{FONTS};font-size:{FONT}px;white-space:pre}}</style>')
    return "\n".join(out) + "\n"


def find(rows, text, after_row=0):
    """(row, column in cells) of TEXT's first character."""
    for r in range(after_row, len(rows)):
        line, index = "", []
        for c, (char, _) in enumerate(rows[r]):
            if char is not None:
                line += char
                index.append(c)
        at = line.find(text)
        if at >= 0:
            return r, index[at]
    raise ValueError(f"{text!r} is not on the screen")


def main():
    if not shutil.which("tmux"):
        print("tmux が見つかりません", file=sys.stderr)
        return 2
    outputs = {}
    with tempfile.TemporaryDirectory(prefix="agentrun-screens-") as root:
        root = Path(root)
        (root / "a").mkdir()
        (root / "g").mkdir()
        environment = dict(os.environ)
        try:
            screens = Screens(root / "a", 15)
            try:
                rows = cells(agentrun_screen(screens))
            finally:
                screens.close()
            badges = [(1, *find(rows, "0:shell")), (2, *find(rows, "myproj·claude*"))]
            badges = [(n, r - 1, c + 2) for n, r, c in badges]  # just above the tab
            outputs[HERE / "tmux-windows.svg"] = svg(rows, "tmux attach -t agentrun", badges,
                                                     "agentrun の tmux のセッション。下の緑の行が窓のタブ")
            os.environ.clear()
            os.environ.update(environment)
            screens = Screens(root / "g", 30)
            try:
                rows = cells(group_screen(screens))
            finally:
                screens.close()
            pane_row, _ = find(rows, "グループチャット")
            input_row, input_col = find(rows, "ここで発言します")
            tab_row, tab_col = find(rows, "0:chat")
            badges = [(1, pane_row, -2), (2, input_row, -2), (3, tab_row - 1, tab_col + 2)]
            outputs[GROUPCHAT / "docs/images/group-chat.svg"] = svg(
                rows, "tmux attach -t agentrun-group", badges,
                "グループチャットの tmux の窓 chat。上が司会の表示、下があなたの入力欄")
        finally:
            os.environ.clear()
            os.environ.update(environment)
    for path, text in outputs.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
