"""The terminal relay types inbox messages into an interactive CLI only when the person is not typing.

A fake CLI draws an input box like Claude Code's (a "❯" line between two rules, a dim placeholder
when empty), records what is submitted and marks the end of each turn as the Stop hook does.
"""

import fcntl
import importlib.util
import json
import os
import pty
import select
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from pathlib import Path

RUNTIME = Path(__file__).resolve().parents[1] / "runtime/agentrun"
RELAY = RUNTIME / "terminal-session.py"
sys.path.insert(0, str(RUNTIME))
import inbox  # noqa: E402

spec = importlib.util.spec_from_file_location("terminal_session", RELAY)
relay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay)

FAKE_CLI = r'''
import codecs, json, os, select, signal, sys, time, tty

log = open(os.environ["FAKE_LOG"], "a", buffering=1)
stopped = os.path.join(os.environ["AGENTRUN_DIR"], "live", ".agent_stopped_at")
busy = float(os.environ.get("FAKE_BUSY", "0.3"))
buf, paste, pending = "", False, ""
tty.setraw(0)
signal.signal(signal.SIGWINCH, lambda *_: log.write(json.dumps({"size": os.get_terminal_size(0)[:]}) + "\n"))

def out(text):
    os.write(1, text.encode())

def draw(status=""):
    lines = buf.split("\n")
    first = lines[0] if buf else "\x1b[2mTry something\x1b[22m"
    rest = "".join("\r\n  " + line for line in lines[1:])
    out("\x1b[2J\x1b[Hfake cli\r\n" + status + "\r\n" + "─" * 40 + "\r\n❯ " + first + rest
        + "\r\n" + "─" * 40 + "\r\n")

def stop():
    with open(stopped + ".tmp", "w") as f:
        f.write(json.dumps(time.time()))
    os.replace(stopped + ".tmp", stopped)

out("\x1b[?2004h")
draw()
if os.environ.get("FAKE_STOP_AT_START", "1") == "1":
    stop()
decoder = codecs.getincrementaldecoder("utf-8")()
while True:
    if not select.select([0], [], [], 0.2)[0]:
        continue
    text = pending + decoder.decode(os.read(0, 4096))
    pending = ""
    i = 0
    while i < len(text):
        if text.startswith("\x1b[200~", i):
            paste, i = True, i + 6
            continue
        if text.startswith("\x1b[201~", i):
            paste, i = False, i + 6
            continue
        ch = text[i]
        i += 1
        if ch == "\x1b":
            if i >= len(text):
                continue
            if text[i] == "[":
                j = i + 1
                while j < len(text) and not 0x40 <= ord(text[j]) <= 0x7e:
                    j += 1
                i = j + 1
            continue
        if paste:
            buf += "\n" if ch == "\r" else ch
        elif ch == "\r":
            log.write(json.dumps({"submitted": buf}) + "\n")
            buf = ""
            end = time.time() + busy
            while time.time() < end:  # a turn: the spinner keeps drawing
                draw("working %.1f" % (end - time.time()))
                time.sleep(0.1)
            stop()
        elif ch == "\x04":
            raise SystemExit(int(os.environ.get("FAKE_EXIT", "0")))
        elif ch == "\x7f":
            buf = buf[:-1]
        elif ch == "\x03":
            buf = ""
        elif ch >= " ":
            buf += ch
    draw()
'''


class Session:
    """The relay (stdin a PTY, as under srun --pty) around the fake CLI, in a temporary run folder."""

    def __init__(self, temp, agent="claude", env=None, command=None):
        self.run = Path(temp) / "run"
        self.live = self.run / "live"
        self.live.mkdir(parents=True)
        if agent:
            (self.run / "session.json").write_text(json.dumps({"agent": agent}))
        cli = Path(temp) / "fake.py"
        cli.write_text(FAKE_CLI)
        self.log = Path(temp) / "fake.log"
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
        self.slave = slave
        self.before = termios.tcgetattr(slave)
        environment = {**os.environ, "AGENTRUN_DIR": str(self.run), "FAKE_LOG": str(self.log),
                       "AGENTRUN_INBOX_QUIET": "1", "AGENTRUN_RELAY_OUTPUT_QUIET": "0.5", **(env or {})}
        if "AGENTRUN_TERMINAL_RELAY" not in (env or {}):
            environment.pop("AGENTRUN_TERMINAL_RELAY", None)  # the default: relayed

        def terminal():
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        self.proc = subprocess.Popen(
            [os.environ.get("RELAY_PYTHON", sys.executable), str(RELAY), *(command or [sys.executable, str(cli)])],
            stdin=slave, stdout=slave, stderr=slave, env=environment,
            preexec_fn=terminal,  # noqa: PLW1509 -- started before the reader thread
        )
        self.output = bytearray()
        self.reading = True
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()
        self.wait(lambda: b"fake cli" in self.output, "the fake CLI did not start")

    def read(self):
        while self.reading:
            try:
                if select.select([self.master], [], [], 0.05)[0]:
                    self.output.extend(os.read(self.master, 65536))
            except OSError:
                return

    def type(self, data, pause=0.0):
        os.write(self.master, data)
        if pause:
            time.sleep(pause)

    def wait(self, condition, message, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            self.check_alive()
            time.sleep(0.05)
        raise AssertionError(f"{message}\n{bytes(self.output[-2000:])!r}")

    def check_alive(self):
        code = self.proc.poll()
        if code is not None:
            raise AssertionError(f"the relay ended ({code}): {bytes(self.output[-2000:])!r}")

    def events(self):
        try:
            return [json.loads(line) for line in self.log.read_text().splitlines()]
        except OSError:
            return []

    def submitted(self):
        return [event["submitted"] for event in self.events() if "submitted" in event]

    def delivered(self):
        return inbox.delivered(self.live)

    def close(self):
        if self.master < 0:
            return None
        if self.proc.poll() is None:
            self.type(b"\x04")
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait(timeout=3)
        self.reading = False
        self.reader.join(timeout=2)
        after = termios.tcgetattr(self.slave)
        os.close(self.master)
        os.close(self.slave)
        self.master = self.slave = -1
        return after


class RelayTests(unittest.TestCase):
    def session(self, **kwargs):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        session = Session(temp.name, **kwargs)
        self.addCleanup(session.close)
        return session

    def assert_waits(self, session, seconds=3.5):
        """The message stays in the inbox for this long."""
        time.sleep(seconds)
        self.assertEqual(session.delivered(), [])
        self.assertEqual(len(inbox.pending(session.live)), 1)

    def assert_delivered(self, session, text="hello"):
        session.wait(lambda: any(text in s for s in session.submitted()), "the message was not submitted")
        submitted = [s for s in session.submitted() if text in s][0]
        self.assertTrue(submitted.startswith("［ユーザーからの伝言 "), submitted)
        self.assertEqual(submitted.split("\n", 1)[1], text)
        [message] = session.delivered()
        self.assertEqual(message["via"], "terminal")
        self.assertIn(message["id"], (session.live / "terminal_relay.log").read_text())

    def test_message_is_submitted_when_the_cli_waits(self):
        session = self.session()
        inbox.put(session.live, "user", "hello")
        self.assert_delivered(session)
        self.assertEqual(session.close(), session.before)  # the terminal is restored

    def test_multi_line_message_arrives_whole(self):
        session = self.session()
        inbox.put(session.live, "user", "line one\nline two")
        session.wait(lambda: session.submitted(), "nothing was submitted")
        self.assertTrue(session.submitted()[0].endswith("\nline one\nline two"), session.submitted())

    def test_draft_holds_the_message_until_it_is_sent(self):
        session = self.session()
        session.type(b"abc")
        inbox.put(session.live, "user", "hello")
        self.assert_waits(session)
        session.type(b"\r")  # the person sends the draft; the turn ends; then the message comes
        self.assert_delivered(session)
        self.assertEqual(session.submitted()[0], "abc")

    def test_japanese_typed_and_erased_counts_characters(self):
        session = self.session()
        word = "日本語".encode()
        session.type(word[:4], 0.1)  # split inside a character
        session.type(word[4:], 0.1)
        inbox.put(session.live, "user", "hello")
        self.assert_waits(session, 2.5)
        session.type(b"\x7f\x7f\x7f")  # three characters, nine bytes
        self.assert_delivered(session)
        self.assertEqual(session.submitted(), [s for s in session.submitted() if "hello" in s])

    def test_arrow_key_makes_the_box_unknown_until_enter(self):
        session = self.session()
        session.type(b"\x1b[D")
        inbox.put(session.live, "user", "hello")
        self.assert_waits(session)
        session.type(b"\r")
        self.assert_delivered(session)

    def test_ctrl_c_clears_the_count(self):
        session = self.session()
        session.type(b"draft")
        session.type(b"\x03")
        inbox.put(session.live, "user", "hello")
        self.assert_delivered(session)

    def test_not_while_the_agent_is_answering(self):
        session = self.session(env={"FAKE_BUSY": "5"})
        session.type(b"question\r")
        inbox.put(session.live, "user", "hello")
        self.assert_waits(session, 4)
        self.assert_delivered(session)
        self.assertEqual(session.submitted()[0], "question")

    def test_waits_for_the_first_turn_to_end(self):
        session = self.session(env={"FAKE_STOP_AT_START": "0"})
        inbox.put(session.live, "user", "hello")
        self.assert_waits(session)
        inbox.mark_stopped(session.live)
        self.assert_delivered(session)

    def test_quiet_period_after_the_last_key(self):
        session = self.session(env={"AGENTRUN_INBOX_QUIET": "4"})
        inbox.put(session.live, "user", "hello")
        session.type(b"a\x7f")  # a key resets the wait
        started = time.monotonic()
        self.assert_delivered(session)
        self.assertGreaterEqual(time.monotonic() - started, 3.5)

    def test_without_a_known_input_box_nothing_is_typed(self):
        session = self.session(agent=None)
        inbox.put(session.live, "user", "hello")
        self.assert_waits(session)
        session.type(b"typed\r")
        session.wait(lambda: session.submitted() == ["typed"], "typing no longer reaches the CLI")

    def test_relay_off_keeps_the_terminal_direct(self):
        session = self.session(env={"AGENTRUN_TERMINAL_RELAY": "0"})
        inbox.put(session.live, "user", "hello")
        self.assert_waits(session)
        session.type(b"typed\r")
        session.wait(lambda: session.submitted() == ["typed"], "typing no longer reaches the CLI")
        self.assertFalse((session.live / "terminal_relay.log").exists())

    def test_window_size_reaches_the_cli(self):
        session = self.session()
        fcntl.ioctl(session.slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        os.kill(session.proc.pid, signal.SIGWINCH)
        session.wait(lambda: {"size": [120, 40]} in session.events(), "the CLI did not see the new size")
        inbox.put(session.live, "user", "hello")
        self.assert_delivered(session)

    def test_mode_switches_alone_are_not_screen_activity(self):
        messages = relay.Messages(Path("/nonexistent"), "claude", lambda data: None)
        messages.last_output = 0.0
        messages.shown(b"\x1b[?2004h\x1b[>4;2m\x1b[?25l")
        self.assertEqual(messages.last_output, 0.0)
        messages.shown(b"\x1b[?25lworking")
        self.assertGreater(messages.last_output, 0.0)

    def test_exit_code_and_terminal_are_kept(self):
        session = self.session(env={"FAKE_EXIT": "7"})
        session.type(b"\x04")
        self.assertEqual(session.proc.wait(timeout=10), 7)
        self.assertEqual(session.close(), session.before)


class KeysTests(unittest.TestCase):
    def keys(self, *chunks):
        keys = relay.Keys()
        for chunk in chunks:
            keys.feed(chunk)
        return keys

    def test_characters_not_bytes(self):
        self.assertEqual(self.keys("日本".encode()[:4], "日本".encode()[4:], b"x").count, 3)
        self.assertEqual(self.keys("日本語".encode(), b"\x7f\x7f\x7f").count, 0)

    def test_enter_resets_and_records_time(self):
        keys = self.keys(b"abc\r")
        self.assertEqual(keys.count, 0)
        self.assertGreater(keys.last_enter, time.time() - 5)

    def test_paste_content_counts_and_its_newlines_do_not_send(self):
        keys = self.keys(b"\x1b[200~ab\rc\x1b[201~")
        self.assertEqual((keys.count, keys.last_enter), (4, 0.0))

    def test_editing_keys_make_the_count_unknown(self):
        for key in (b"\x1b[D", b"\x1bOA", b"\t", b"\x15", b"\x17", b"\x1bb", b"\x1b[3~"):
            with self.subTest(key=key):
                self.assertIsNone(self.keys(b"ab", key).count)

    def test_terminal_replies_are_not_keys(self):
        replies = (b"\x1b[I", b"\x1b[O", b"\x1b[<35;10;5M", b"\x1b[M #!", b"\x1b[12;40R", b"\x1b[?62;22c",
                   b"\x1b[?1u", b"\x1b]11;rgb:0000/0000/0000\x1b\\", b"\x1bP>|WezTerm\x1b\\", b"\x1b[?2031;2$y")
        keys = relay.Keys()
        keys.last_key = 0.0
        for reply in replies:
            keys.feed(reply)
        self.assertEqual((keys.count, keys.last_key), (0, 0.0))

    def test_kitty_keyboard_protocol(self):
        self.assertEqual(self.keys(b"ab", b"\x1b[99;5u").count, 0)  # Ctrl+C
        self.assertEqual(self.keys(b"ab", b"\x1b[127u").count, 1)
        self.assertEqual(self.keys(b"ab", b"\x1b[97;1:3u").count, 2)  # a release
        self.assertEqual(self.keys(b"\x1b[97;2u").count, 1)  # Shift+a
        keys = self.keys(b"ab", b"\x1b[13u")
        self.assertEqual(keys.count, 0)
        self.assertGreater(keys.last_enter, 0)
        self.assertIsNone(self.keys(b"\x1b[27u").count)  # Esc
        self.assertIsNone(self.keys(b"\x1b[13;2u").count)  # Shift+Enter: a new line

    def test_lone_escape_counts_once_it_is_old(self):
        keys = self.keys(b"\x1b")
        self.assertEqual(keys.count, 0)
        time.sleep(relay.ESCAPE_WAIT + 0.05)
        keys.flush_stale()
        self.assertIsNone(keys.count)

    def test_sequence_split_across_reads(self):
        self.assertEqual(self.keys(b"a\x1b[", b"D").count, None)
        self.assertEqual(self.keys(b"a\x1b[<35;1", b"0;5M").count, 1)


class MirrorTests(unittest.TestCase):
    RULE = "─" * 30

    def screen(self, agent, text):
        mirror = relay.Mirror(10, 60)
        self.addCleanup(mirror.stop)
        mirror.push(text.encode())
        deadline = time.monotonic() + 5
        while not mirror.current():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        return mirror.input_empty(agent)

    def box(self, line, glyph="❯"):
        return f"\x1b[2J\x1b[Hhistory\r\n{self.RULE}\r\n{glyph} {line}\x1b[0m\r\n{self.RULE}\r\nstatus"

    def test_placeholders(self):
        self.assertTrue(self.screen("claude", self.box("\x1b[2mTry something\x1b[22m")))
        self.assertTrue(self.screen("claude", self.box("")))
        self.assertTrue(self.screen("antigravity", self.box("\x1b[90mAuto mode: edits\x1b[m", ">")))
        self.assertTrue(self.screen("claude", self.box("\x1b[38;2;136;136;136mgrey hint")))

    def test_typed_text(self):
        self.assertFalse(self.screen("claude", self.box("draft")))
        self.assertFalse(self.screen("claude", self.box("\x1b[38;2;200;100;50mcoloured")))
        # the 2 of a 24-bit colour is not dim
        self.assertFalse(self.screen("claude", self.box("\x1b[38;2;255;255;255mwhite")))

    def test_a_dialog_is_not_the_input_box(self):
        self.assertFalse(self.screen("claude", "\x1b[2J\x1b[HAllow?\r\n❯ 1. Yes\r\n  2. No\r\n"))

    def test_codex_box_needs_a_blank_line_below(self):
        self.assertTrue(self.screen("codex", "\x1b[2J\x1b[Hhi\r\n› \x1b[2mAsk Codex to do anything\x1b[22m\r\n\r\n  status"))
        self.assertFalse(self.screen("codex", "\x1b[2J\x1b[Hhi\r\n› first\r\n  second\r\n\r\n  status"))
        self.assertFalse(self.screen("codex", "\x1b[2J\x1b[Hhi\r\n› \r\n  second\r\n"))

    def test_unknown_agent_is_never_empty(self):
        self.assertFalse(self.screen(None, self.box("")))


class MessagesTests(unittest.TestCase):
    """Keys typed while a message is being pasted wait for its Enter."""

    def test_keys_are_held_during_injection(self):
        with tempfile.TemporaryDirectory() as temp:
            live = Path(temp) / "live"
            live.mkdir()
            written = []
            messages = relay.Messages(Path(temp), "claude", written.append)
            messages.inbox = inbox
            messages.enter_at = time.monotonic() + 0.2
            self.assertEqual(messages.typed(b"xy"), b"")
            messages.mirror = type("M", (), {"input_empty": lambda self, agent: True})()
            time.sleep(0.25)
            messages.step()
            self.assertEqual(written, [b"\r", b"xy"])
            self.assertEqual(messages.keys.count, 2)
            self.assertGreater(messages.last_inject, 0)

    def test_a_message_left_in_the_input_box_is_marked(self):
        # v1.0.3: when the box did not clear after the Enter, the ids of what was typed are recorded
        # (a group chat's moderator tells the person); a box that cleared records nothing.
        for cleared in (True, False):
            with self.subTest(cleared=cleared), tempfile.TemporaryDirectory() as temp:
                live = Path(temp) / "live"
                live.mkdir()
                messages = relay.Messages(Path(temp), "claude", lambda data: None)
                messages.inbox = inbox
                messages.mirror = type("M", (), {"input_empty": lambda self, agent: cleared})()
                messages.typed_ids = ["20261203T010203000000-abcdef"]
                messages.verify_at = time.monotonic() - 1
                messages.next_check = time.monotonic() + 60
                messages.step()
                self.assertEqual(inbox.unconfirmed(live), [] if cleared else ["20261203T010203000000-abcdef"])


if __name__ == "__main__":
    unittest.main()
