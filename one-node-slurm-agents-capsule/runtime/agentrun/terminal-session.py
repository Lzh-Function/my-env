#!/usr/bin/env python3
"""Run the interactive agent CLI: keep it usable after suspension, and type messages into it.

There is no controlling shell on the compute node to run ``fg``. Stopped
processes in this session are continued automatically.

By default the CLI runs on a PTY of its own and every byte passes through here
(the relay). Keys are counted and the screen is mirrored with pyte, so a message
from the run's inbox (/runs/live/inbox) can be pasted into the CLI's input box
when the agent has finished its turn, nobody has typed for AGENTRUN_INBOX_QUIET
seconds and the input box is empty. AGENTRUN_TERMINAL_RELAY=0, or a stdin that
is not a terminal, keeps the original pass-through (supervise below). See
docs/SESSION_MESSAGES_DESIGN.md.
"""

from __future__ import annotations

import codecs
import fcntl
import json
import os
import queue
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import tty
from contextlib import ExitStack
from pathlib import Path

SHUTDOWN_GRACE = 12
HERE = Path(__file__).resolve().parent


def process_tree(pid):
    """Read only descendants of our child, never unrelated jobs on the node."""
    result = []
    pending = [pid]
    while pending:
        ident = pending.pop()
        try:
            stat = Path(f"/proc/{ident}/stat").read_text()
            state = stat.rsplit(")", 1)[1].split()[0]
            children = Path(f"/proc/{ident}/task/{ident}/children").read_text()
        except (OSError, IndexError):
            continue
        result.append((ident, state))
        pending.extend(map(int, children.split()))
    return result


def send(pid, signum):
    try:
        os.kill(pid, signum)
    except ProcessLookupError:
        pass


def supervise(command):
    requested = 0

    def stop(signum, _frame):
        nonlocal requested
        # Ctrl+C is also used by interactive CLIs to cancel the current turn.
        # The foreground CLI receives it directly; keep supervising the session.
        if signum == signal.SIGINT and os.isatty(0):
            return
        requested = signum

    # A caught handler resets to SIG_DFL on exec, so the CLI can handle signals
    # normally. SIG_IGN would also disable job control in its subprocesses.
    signal.signal(signal.SIGTSTP, lambda *_: None)
    for signum in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, stop)
    original = None
    foreground = None
    if os.isatty(0):
        original = termios.tcgetattr(0)
        foreground = os.tcgetpgrp(0)
        attrs = termios.tcgetattr(0)
        attrs[6][termios.VSUSP] = os.fpathconf(0, "PC_VDISABLE")
        termios.tcsetattr(0, termios.TCSANOW, attrs)
    try:
        try:
            process = subprocess.Popen(command, close_fds=True)
        except OSError as exc:
            print(f"対話CLIを起動できません: {exc}", file=sys.stderr)
            return 127
        ending = None
        targets = set()
        while True:
            tree = process_tree(process.pid)
            if requested and ending is None:
                ending = time.monotonic()
                targets.update(pid for pid, _ in tree)
                for pid in reversed([pid for pid, _ in tree]):
                    send(pid, requested)
                    send(pid, signal.SIGCONT)
            code = process.poll()
            if ending is not None:
                # Allow the existing review/auth shutdown to finish within
                # Slurm's KillWait, without waiting indefinitely for a CLI.
                if code is not None or time.monotonic() - ending >= SHUTDOWN_GRACE:
                    targets.update(pid for pid, _ in tree)
                    for pid in targets:
                        send(pid, signal.SIGKILL)
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        pass
                    return 128 + requested
            elif code is not None:
                return code if code >= 0 else 128 - code
            else:
                stopped = [pid for pid, state in tree if state == "T"]
                if stopped:
                    print(
                        "\r\n対話セッションの停止を検出しました。自動的に続行します（fgは不要です）。",
                        file=sys.stderr,
                        flush=True,
                    )
                    for pid in reversed(stopped):
                        send(pid, signal.SIGCONT)
            time.sleep(0.1)
    finally:
        if original is not None:
            try:
                # A CLI may have put itself in a separate foreground group.
                # Its exit must not leave the guard unable to restore the PTY.
                signal.signal(signal.SIGTTOU, signal.SIG_IGN)
                os.tcsetpgrp(0, foreground)
                termios.tcsetattr(0, termios.TCSANOW, original)
            except (OSError, termios.error):
                pass


# ---------------------------------------------------------------------------
# The relay: the CLI on a PTY of its own, with messages typed in when it waits
# ---------------------------------------------------------------------------

PASTE_START, PASTE_END = "\x1b[200~", "\x1b[201~"
SCREEN_BACKLOG = 8 * 1024 * 1024  # unprocessed output beyond this: the mirror is given up
SCREEN_SETTLE = 0.02  # collect fragments of a redraw before comparing its visible cells
SUBMIT_DELAY = 0.3  # between the pasted message and its Enter
CHECK_INTERVAL = 1.0
VERIFY_AFTER = 3.0
ESCAPE_WAIT = 0.1  # a lone ESC this old is the Esc key, not the start of a sequence
# The input box: the glyph that starts its line, and whether horizontal rules enclose it.
PROMPTS = {"claude": "❯", "codex": "›", "antigravity": ">"}
RULED = {"claude", "antigravity"}
RULE_CHARS = set("─━")
# After an Enter (or a typed message) with no Stop hook since: once the CLI has drawn nothing for
# this long (a CLI at work animates its status line), the Enter is taken as one that started no
# turn (/model, a menu, Esc) and a message may be typed again.
IDLE_AFTER_ENTER = 120.0


def seconds(name, default):
    try:
        return max(0.0, float(os.environ.get(name, default)))
    except ValueError:
        return float(default)


def sequence_end(text, start):
    """End index of the escape sequence at text[start], or None while it is incomplete."""
    if start + 1 >= len(text):
        return None
    kind = text[start + 1]
    if kind == "[":
        if text.startswith("\x1b[M", start):  # legacy mouse report: three raw bytes follow
            return start + 6 if start + 6 <= len(text) else None
        index = start + 2
        while index < len(text):
            code = ord(text[index])
            if 0x40 <= code <= 0x7E:
                return index + 1
            if not 0x20 <= code <= 0x3F or index - start > 64:
                return index  # malformed: end it here
            index += 1
        return None
    if kind in "]P_^X":  # OSC, DCS, APC, PM, SOS: up to BEL or ESC \
        for index in range(start + 2, len(text)):
            if text[index] == "\x07":
                return index + 1
            if text[index] == "\x1b" and index + 1 < len(text) and text[index + 1] == "\\":
                return index + 2
            if index - start > 4096:
                return index
        return None
    if kind == "O":
        return start + 3 if start + 3 <= len(text) else None
    return start + 2


class Keys:
    """What the person typed since the last Enter: a character count, or None when it cannot be known.

    Only typing that edits the input box counts. Replies from the terminal (focus, mouse, cursor
    position, colour and capability reports) come in on the same stream and are skipped.
    """

    def __init__(self):
        self.count = 0
        self.last_key = None  # starting the relay is not a keystroke, especially under Remote Control
        self.last_enter = 0.0  # wall clock, compared with the Stop hook's time
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.partial = ""
        self.partial_since = 0.0
        self.paste = False

    def feed(self, data):
        text = self.partial + self.decoder.decode(data)
        self.partial = ""
        index = 0
        while index < len(text):
            if text[index] == "\x1b":
                end = sequence_end(text, index)
                if end is None:
                    self.partial = text[index:]
                    self.partial_since = time.monotonic()
                    return
                self.escape(text[index:end])
                index = end
            else:
                self.char(text[index])
                index += 1

    def flush_stale(self):
        """A lone ESC (the Esc key) waits for no further bytes; count it once it is old."""
        if self.partial and time.monotonic() - self.partial_since >= ESCAPE_WAIT:
            self.partial = ""
            self.pressed()
            self.count = None

    def pressed(self):
        self.last_key = time.monotonic()

    def unknown(self):
        self.pressed()
        self.count = None

    def add(self, number=1):
        self.pressed()
        if self.count is not None:
            self.count += number

    def backspace(self):
        self.pressed()
        if self.count is not None:
            self.count = max(0, self.count - 1)

    def enter(self):
        self.pressed()
        if self.count != 0:  # an Enter on an empty box sends nothing (None: not known, so it counts)
            self.last_enter = time.time()
        self.count = 0

    def char(self, ch):
        if self.paste:
            self.add()
        elif ch == "\r":
            self.enter()
        elif ch in "\x7f\x08":
            self.backspace()
        elif ch == "\x03":  # Ctrl+C clears the input box in all three CLIs (the screen confirms it)
            self.pressed()
            self.count = 0
        elif ord(ch) < 0x20:
            self.unknown()  # Tab, Ctrl+U, Ctrl+W, Ctrl+J...: the box changes in ways not tracked here
        else:
            self.add()

    def escape(self, sequence):
        if sequence == PASTE_START:
            self.pressed()
            self.paste = True
            return
        if sequence == PASTE_END:
            self.paste = False
            return
        if sequence[1] in "]P_^X":
            return  # a string reply from the terminal (colours, version)
        if sequence[1] != "[":
            self.unknown()  # Alt+key, keypad and function keys in SS3 form
            return
        body, final = sequence[2:-1], sequence[-1]
        if sequence.startswith("\x1b[M") or (body.startswith("<") and final in "Mm"):
            return  # mouse
        if final in "IO" and not body:
            return  # focus in/out
        if body[:1] in ("?", ">", "=") or final in "Rcnty":
            return  # mode, attribute, position and window reports
        if final == "u":
            self.kitty(body)
            return
        self.unknown()  # arrows, Home/End, Delete, PageUp...

    def kitty(self, body):
        """A key in the kitty keyboard protocol (Codex and Antigravity turn it on when the terminal has it)."""
        fields = body.split(";")
        try:
            code = int(fields[0].split(":")[0])
            modifier, _, event = (fields[1] if len(fields) > 1 and fields[1] else "1").partition(":")
            bits = int(modifier) - 1
        except ValueError:
            self.unknown()
            return
        if event == "3":
            self.pressed()  # a key release
            return
        bits &= ~(64 | 128)  # Caps Lock and Num Lock
        if bits & 4 and not bits & ~4 and code in (99, 67):
            self.pressed()
            self.count = 0  # Ctrl+C
        elif code == 13 and not bits:
            self.enter()
        elif code in (127, 8) and not bits:
            self.backspace()
        elif len(fields) > 2 and fields[2]:
            self.add(len(fields[2].split(":")))  # the text the key produced, as code points
        elif code >= 0x20 and not 0xE000 <= code <= 0xF8FF and not bits & ~1 and code != 127:
            self.add()
        else:
            self.unknown()


def faint(cell):
    """Placeholder text: dim, or a grey colour."""
    if getattr(cell, "dim", False):
        return True
    colour = cell.fg
    if colour in ("brightblack", "black"):
        return True
    if isinstance(colour, str) and len(colour) == 6:
        try:
            red, green, blue = (int(colour[i:i + 2], 16) for i in (0, 2, 4))
        except ValueError:
            return False
        return max(red, green, blue) - min(red, green, blue) <= 16 and 0x40 <= red <= 0xB8
    return False


class Mirror:
    """An invisible copy of the CLI's screen, updated on a thread of its own."""

    def __init__(self, rows, columns):
        if str(HERE / "vendor") not in sys.path:
            sys.path.insert(0, str(HERE / "vendor"))
        from collections import namedtuple

        import pyte

        defaults = pyte.screens.Char._field_defaults
        size = len(pyte.screens.Char._fields)
        cell = namedtuple("Cell", pyte.screens.Char._fields + ("dim",),
                          defaults=[defaults[name] for name in pyte.screens.Char._fields[1:]] + [False])

        class Screen(pyte.Screen):
            """pyte without SGR 2 (dim), which the CLIs use for the input box's placeholder."""

            dim = False

            @property
            def default_char(self):
                return cell(*pyte.Screen.default_char.fget(self))

            def select_graphic_rendition(self, *attrs, **_private):
                index = 0
                values = attrs or (0,)
                while index < len(values):
                    attr = values[index]
                    if attr in (38, 48, 58):  # extended colour: skip its 5;n or 2;r;g;b
                        index += 3 if values[index + 1:index + 2] == (5,) else 5
                        continue
                    if attr in (0, 22):
                        self.dim = False
                    elif attr == 2:
                        self.dim = True
                    index += 1
                self.cursor.attrs = cell(*tuple(self.cursor.attrs)[:size])  # a reset leaves a plain Char
                pyte.Screen.select_graphic_rendition(self, *attrs)  # pyte itself ignores 2
                self.cursor.attrs = cell(*tuple(self.cursor.attrs)[:size], self.dim)

        self.screen = Screen(columns, rows)
        self.cell = cell  # normalize pyte's initial Char and the later cells with an explicit dim
        self.stream = pyte.ByteStream(self.screen)
        self.lock = threading.Lock()
        self.queue = queue.Queue()
        self.backlog = 0
        self.lost = False
        self.rendering = False
        self.settled = threading.Event()
        self.settled.set()
        self.last_screen = None
        self.last_change = time.monotonic()
        threading.Thread(target=self.run, name="screen", daemon=True).start()

    def push(self, data):
        with self.lock:
            if self.lost:
                # An unattended terminal may get a full repaint without a resize.
                # Ignore partial redraws and verify the new box before any delivery.
                reset = data.rfind(b"\x1b[2J\x1b[H")
                if self.backlog > 0 or reset < 0:
                    return
                self.screen.reset()
                self.stream = type(self.stream)(self.screen)
                data = data[reset:]
                self.lost = False
            self.settled.clear()
            if self.backlog + len(data) > SCREEN_BACKLOG:
                self.lost = True  # resized later, the CLI redraws and the copy is rebuilt
                return
            self.backlog += len(data)
        self.queue.put(data)

    def run(self):
        while True:
            try:
                data = self.queue.get(timeout=SCREEN_SETTLE if self.rendering else None)
            except queue.Empty:
                with self.lock:
                    if not self.lost:
                        screen = tuple(tuple(self.cell(*self.screen.buffer[y][x]) for x in range(self.screen.columns))
                                       for y in range(self.screen.lines))
                        if screen != self.last_screen:
                            self.last_screen = screen
                            self.last_change = time.monotonic()
                    self.rendering = False
                    if self.backlog <= 0:
                        self.settled.set()
                continue
            if data is None:
                return
            with self.lock:
                self.rendering = True
                try:
                    if not self.lost:
                        self.stream.feed(data)
                except Exception:  # noqa: BLE001 - a sequence pyte cannot take: the copy is unreliable
                    self.lost = True
                self.backlog -= len(data)

    def resize(self, rows, columns):
        with self.lock:
            if self.lost and self.backlog <= 0:
                self.screen.reset()
                self.lost = False
            self.screen.resize(rows, columns)

    def stop(self):
        self.queue.put(None)

    def current(self):
        # A periodic delivery check can coincide with every repaint. Let that repaint settle
        # instead of postponing the check until the next (possibly coinciding) poll.
        self.settled.wait(SCREEN_SETTLE * 2)
        with self.lock:
            return not self.lost and self.backlog <= 0 and not self.rendering

    def lines(self):
        with self.lock:
            screen = self.screen
            return [[screen.buffer[y][x] for x in range(screen.columns)] for y in range(screen.lines)]

    def input_empty(self, agent):
        """Whether the CLI shows its input box, single-line and holding nothing but a placeholder."""
        glyph = PROMPTS.get(agent)
        if not glyph or not self.current():
            return False
        rows = self.lines()
        texts = ["".join(cell.data for cell in row).replace("\xa0", " ") for row in rows]
        for y in range(len(rows) - 1, -1, -1):
            stripped = texts[y].lstrip(" ")
            if not stripped.startswith(glyph):
                continue
            column = len(texts[y]) - len(stripped)
            if agent in RULED:
                if not (0 < y < len(rows) - 1 and ruled(texts[y - 1]) and ruled(texts[y + 1])):
                    return False
            elif y + 1 < len(rows) and texts[y + 1].strip() and not (
                    0 < y and ruled(texts[y - 1]) and ruled(texts[y + 1])):
                # Codex: a second input line, or something else right under the box. Since codex-cli
                # 0.174 the box sits between two rules, as Claude Code's does.
                return False
            rest = rows[y][column + 1:]
            return all(not cell.data.strip(" \xa0") or faint(cell) for cell in rest)
        return False


def ruled(text):
    text = text.strip()
    return len(text) >= 10 and set(text) <= RULE_CHARS


def detect_agent(run_dir, command):
    try:
        agent = json.loads((run_dir / "session.json").read_text(encoding="utf-8")).get("agent")
        if agent in PROMPTS:
            return agent
    except (OSError, ValueError, AttributeError):
        pass
    # The program names only: a folder on a path (/scratch/claude/x/cli.py) does not say which CLI runs.
    words = re.sub(r"\S*/", "", " ".join(command))
    found = [name for name, pattern in (("claude", r"\bclaude\b"), ("codex", r"\bcodex\b"),
                                        ("antigravity", r"\b(agy|antigravity)\b")) if re.search(pattern, words)]
    return found[0] if len(found) == 1 else None


def window_size(fd):
    try:
        rows, columns, _, _ = struct.unpack("HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8))
    except OSError:
        return 24, 80
    return rows or 24, columns or 80


def set_window_size(fd, rows, columns):
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))
    except OSError:
        pass


class Messages:
    """Deliver the inbox through the input box; any failure turns this off, never the session."""

    def __init__(self, run_dir, agent, write):
        self.run_dir = run_dir
        self.live = run_dir / "live"
        self.agent = agent
        self.write = write  # bytes to the CLI
        self.quiet = seconds("AGENTRUN_INBOX_QUIET", 60)
        self.output_quiet = seconds("AGENTRUN_RELAY_OUTPUT_QUIET", 3)
        self.idle_after_enter = seconds("AGENTRUN_RELAY_IDLE_AFTER_ENTER", IDLE_AFTER_ENTER)
        self.keys = Keys()
        self.enabled = True
        self.mirror = None
        self.inbox = None
        self.last_output = time.monotonic()
        self.last_inject = 0.0
        self.next_check = 0.0
        self.enter_at = None  # a pasted message waits for its Enter until then
        self.verify_at = None
        self.typed_ids = []  # the ids of the messages typed last
        self.held = bytearray()
        self.last_status = None
        self.status_at = 0.0

    def start(self, rows, columns):
        try:
            if str(HERE) not in sys.path:
                sys.path.insert(0, str(HERE))
            import inbox

            self.inbox = inbox
            self.mirror = Mirror(rows, columns)
        except Exception as error:  # noqa: BLE001 - without the parts, keep the plain relay
            self.disable(error)

    def disable(self, error):
        if self.enabled:
            self.enabled = False
            self.log(f"伝言の受け渡しを止めました: {type(error).__name__}: {error}")
            self.report("disabled", ())
        if self.enter_at is not None:
            self.enter_at = None
            self.write(b"\r")

    def disconnect(self):
        """The CLI closed its PTY. Do not claim more mail or retry a partially written Enter."""
        if self.enter_at is not None or self.verify_at is not None:
            self.enter_at = self.verify_at = None
            if self.typed_ids and not self.inbox.acknowledged(self.live, self.typed_ids):
                self.inbox.mark_unconfirmed(self.live, self.typed_ids)
        self.enabled = False
        self.report("disabled", ())

    def log(self, text):
        try:
            with open(self.live / "terminal_relay.log", "a", encoding="utf-8") as stream:
                stream.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")
        except OSError:
            pass

    # Bytes passing through ---------------------------------------------------------

    def typed(self, data):
        """Keys from the person; returns what to pass on now (held while a message is being typed)."""
        if self.enter_at is not None:
            self.held.extend(data)
            return b""
        self.count(data)
        return data

    def count(self, data):
        try:
            self.keys.feed(data)
        except Exception as error:  # noqa: BLE001
            self.disable(error)

    def shown(self, data):
        if self.enabled and self.mirror is not None:
            self.mirror.push(data)

    def resized(self, rows, columns):
        if self.enabled and self.mirror is not None:
            try:
                self.mirror.resize(rows, columns)
            except Exception as error:  # noqa: BLE001
                self.disable(error)

    # Delivery -----------------------------------------------------------------------

    def tick(self):
        if not self.enabled:
            return
        try:
            self.step()
        except Exception as error:  # noqa: BLE001 - the session goes on without messages
            self.disable(error)

    def step(self):
        now = time.monotonic()
        if self.enter_at is not None:
            if now >= self.enter_at:
                self.enter_at = None
                self.write(b"\r")
                self.last_inject = time.time()
                self.keys.count = 0
                held, self.held = bytes(self.held), bytearray()
                if held:
                    self.count(held)
                    self.write(held)
                self.verify_at = now + VERIFY_AFTER
            return
        if self.verify_at is not None and now >= self.verify_at:
            self.verify_at = None
            if not self.mirror.input_empty(self.agent) and not self.inbox.acknowledged(self.live, self.typed_ids):
                self.log("伝言を入力欄に書いて Enter を送りましたが、入力欄が空になったことを確かめられません")
                # Whoever waits for a reply (a group chat's moderator) can tell the person to look.
                self.inbox.mark_unconfirmed(self.live, self.typed_ids)
        if now < self.next_check:
            return
        self.next_check = now + CHECK_INTERVAL
        self.keys.flush_stale()
        pending = self.inbox.pending(self.live)
        if not pending:
            if self.agent in PROMPTS:
                self.report(self.waiting_reason(now), ())
            return
        if self.agent == "claude" and self.inbox.waking(self.live, pending):
            self.report("claude_wake", tuple(path.name for path in pending))
            return
        reason = self.waiting_reason(now)
        self.report(reason, tuple(path.name for path in pending))
        if reason != "ready":
            return
        messages = self.inbox.take(self.live, "terminal")
        if not messages:
            return  # a hook delivered them first
        text = pasteable(self.inbox.render(messages, delegated=self.delegated(messages)))
        if not text:
            self.log("届ける本文がありませんでした: " + ", ".join(str(m.get("id")) for m in messages))
            return
        self.inbox.track_receipts(self.live, messages)
        self.write((PASTE_START + text + PASTE_END).encode("utf-8"))
        self.typed_ids = [str(m.get("id")) for m in messages]
        self.enter_at = time.monotonic() + SUBMIT_DELAY
        self.log("入力欄で届けました: " + ", ".join(str(m.get("id")) for m in messages))

    def delegated(self, messages):
        """Whether these messages get the note that a delegated agent could have written them; a failed
        check is logged and means no note, never a lost delivery (they are already claimed)."""
        try:
            return self.inbox.delegation_note_due(self.run_dir, messages)
        except Exception as error:  # noqa: BLE001
            self.log(f"委任の状態を確かめられませんでした（注記なしで届けます）: {type(error).__name__}: {error}")
            return False

    def ready(self, now):
        return self.waiting_reason(now) == "ready"

    def waiting_reason(self, now):
        keys = self.keys
        if keys.paste or keys.partial or keys.decoder.getstate()[0] or keys.count not in (0, None):
            return "input_pending"
        if keys.last_key is not None and now - keys.last_key < self.quiet:
            return "keyboard_active"
        if not self.mirror.current():
            return "screen_unavailable"
        self.last_output = max(self.last_output, self.mirror.last_change)
        sent = max(keys.last_enter, self.last_inject)
        # Before the first turn, or if the last Enter has no matching Stop, wait
        # for a long still screen (e.g. an Enter that only dismissed a menu).
        if (self.inbox.stopped_at(self.live) <= sent and
                (time.time() - sent < self.idle_after_enter or now - self.last_output < self.idle_after_enter)):
            return "turn_pending"
        if now - self.last_output < self.output_quiet:
            return "output_active"
        if not self.mirror.input_empty(self.agent):
            return "input_pending"
        # Arrows, completion and Esc make the count unknown, not permanently nonempty. Only a
        # quiet keyboard and a settled, recognizable empty box can establish it again.
        keys.count = 0
        return "ready"

    def report(self, reason, pending):
        """Report a delivery gate, without saving any screen or draft text."""
        if self.inbox is None:
            return
        now = time.monotonic()
        status = (reason, pending)
        if status == self.last_status and now - self.status_at < 30:
            return
        try:
            self.inbox.write_json(self.live / self.inbox.RELAY_STATUS, {"at": time.time(), "reason": reason})
        except OSError as error:
            self.log(f"配達の待機理由を記録できませんでした: {error}")
        self.last_status, self.status_at = status, now


def pasteable(text):
    """What may go between the paste brackets: printable characters, line breaks as CR. ESC above
    all must not get through: ESC[201~ would end the paste and the rest would reach the CLI as keys."""
    out = []
    for ch in text:
        if ch == "\n":
            out.append("\r")
        elif ch == "\t":
            out.append(" ")
        elif ch >= " " and ch != "\x7f" and not 0x80 <= ord(ch) < 0xA0:
            out.append(ch)
    return "".join(out)


def relay(command):
    """Run the CLI on its own PTY and pass every byte through, delivering inbox messages."""
    requested = 0
    resized = False
    master = -1

    def stop(signum, _frame):
        nonlocal requested
        requested = signum

    def interrupt(_signum, _frame):
        # Ctrl+C arrives as a byte; a SIGINT sent to this process goes on to the CLI's foreground group.
        try:
            os.killpg(os.tcgetpgrp(master), signal.SIGINT)
        except OSError:
            pass

    def winch(_signum, _frame):
        nonlocal resized
        resized = True

    signal.signal(signal.SIGTSTP, lambda *_: None)
    for signum in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(signum, stop)
    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGWINCH, winch)
    original = termios.tcgetattr(0)
    foreground = os.tcgetpgrp(0)
    rows, columns = window_size(0)
    master, slave = os.openpty()
    attrs = termios.tcgetattr(0)
    attrs[6][termios.VSUSP] = os.fpathconf(slave, "PC_VDISABLE")
    termios.tcsetattr(slave, termios.TCSANOW, attrs)
    set_window_size(slave, rows, columns)
    outgoing = bytearray()  # to the CLI, written when its PTY takes it

    def to_cli(data):
        outgoing.extend(data)

    run_dir = Path(os.environ.get("AGENTRUN_DIR") or "/runs")
    messages = Messages(run_dir, detect_agent(run_dir, command), to_cli)
    listeners = ExitStack()
    try:
        try:
            # A shell between this process and the CLI leads the new session, so the CLI can still
            # make process groups of its own (job control) and its stops are seen as before.
            process = subprocess.Popen(
                ["bash", "-c", '"$@"; exit "$?"', "bash", *command],
                stdin=slave, stdout=slave, stderr=slave, close_fds=True, start_new_session=True,
                preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),  # noqa: PLW1509 - no threads yet
            )
        except OSError as exc:
            print(f"対話CLIを起動できません: {exc}", file=sys.stderr)
            return 127
        finally:
            os.close(slave)
        messages.start(rows, columns)
        if messages.enabled and messages.agent in PROMPTS:
            # Let the orchestrator distinguish a listening terminal from a hook-only run
            # before the first message is queued. disable() replaces this mark on error.
            listeners.enter_context(messages.inbox.listener(messages.live, messages.inbox.RELAY_LOCK))
            messages.report("turn_pending", ())
        tty.setraw(0, termios.TCSANOW)
        os.set_blocking(master, False)
        reading = [0, master]
        ending = None
        targets = set()
        while True:
            tree = process_tree(process.pid)
            if requested and ending is None:
                ending = time.monotonic()
                targets.update(pid for pid, _ in tree)
                for pid in reversed([pid for pid, _ in tree]):
                    send(pid, requested)
                    send(pid, signal.SIGCONT)
            code = process.poll()
            if ending is not None:
                if code is not None or time.monotonic() - ending >= SHUTDOWN_GRACE:
                    targets.update(pid for pid, _ in tree)
                    for pid in targets:
                        send(pid, signal.SIGKILL)
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        pass
                    drain(master, messages)
                    return 128 + requested
            elif code is not None:
                drain(master, messages)
                return code if code >= 0 else 128 - code
            else:
                stopped = [pid for pid, state in tree if state == "T"]
                if stopped:
                    print(
                        "\r\n対話セッションの停止を検出しました。自動的に続行します（fgは不要です）。",
                        file=sys.stderr,
                        flush=True,
                    )
                    for pid in reversed(stopped):
                        send(pid, signal.SIGCONT)
            if resized:
                resized = False
                rows, columns = window_size(0)
                set_window_size(master, rows, columns)
                messages.resized(rows, columns)
            deadline = time.monotonic() + 0.1
            while time.monotonic() < deadline:
                writing = [master] if outgoing and master in reading else []
                try:
                    ready, can_write, _ = select.select(reading, writing, [], max(0.0, deadline - time.monotonic()))
                except InterruptedError:
                    break
                if 0 in ready:
                    data = os.read(0, 65536)
                    if data:
                        to_cli(messages.typed(data))
                    else:
                        reading.remove(0)  # the terminal is gone; the CLI decides what to do
                if master in ready:
                    try:
                        data = os.read(master, 65536)
                    except BlockingIOError:
                        data = None
                    except OSError:
                        data = b""
                    if data:
                        write_all(1, data)
                        messages.shown(data)
                    elif data == b"":
                        reading.remove(master)  # every holder of the CLI's PTY has closed it
                        messages.disconnect()
                        listeners.close()
                if can_write:
                    try:
                        written = os.write(master, outgoing)
                        del outgoing[:written]
                    except BlockingIOError:
                        pass
                    except OSError:
                        outgoing.clear()
                        messages.disconnect()
                        listeners.close()
                if not ready and not can_write:
                    break
            messages.tick()
    finally:
        listeners.close()
        if messages.mirror is not None:
            messages.mirror.stop()
        try:
            signal.signal(signal.SIGTTOU, signal.SIG_IGN)
            os.tcsetpgrp(0, foreground)
            termios.tcsetattr(0, termios.TCSANOW, original)
        except (OSError, termios.error):
            pass
        os.close(master)


def write_all(fd, data):
    view = memoryview(data)
    while view:
        try:
            written = os.write(fd, view)
        except BlockingIOError:
            select.select([], [fd], [], 1)
            continue
        except OSError:
            return  # the terminal is gone
        view = view[written:]


def drain(master, messages):
    """Pass on what the CLI wrote just before it ended."""
    end = time.monotonic() + 1
    while time.monotonic() < end:
        if not select.select([master], [], [], 0.05)[0]:
            return
        try:
            data = os.read(master, 65536)
        except BlockingIOError:
            continue
        except OSError:
            return
        if not data:
            return
        write_all(1, data)


def relayed():
    return os.environ.get("AGENTRUN_TERMINAL_RELAY", "1") != "0" and os.isatty(0)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit("terminal-session: command is required")
    raise SystemExit(relay(sys.argv[1:]) if relayed() else supervise(sys.argv[1:]))
