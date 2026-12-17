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
from unittest.mock import patch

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
    glyph = {"codex": "›", "antigravity": ">"}.get(os.environ.get("FAKE_AGENT"), "❯")
    out("\x1b[2J\x1b[Hfake cli\r\n" + status + "\r\n" + "─" * 40 + "\r\n" + glyph + " " + first + rest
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
        if os.environ.get("FAKE_REDRAW") == "1":
            draw()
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
                       "FAKE_AGENT": agent or "",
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

    def assert_delivered(self, session, text="hello", prefix="［ユーザーからの伝言 "):
        session.wait(lambda: any(text in s for s in session.submitted()), "the message was not submitted")
        submitted = [s for s in session.submitted() if text in s][0]
        self.assertTrue(submitted.startswith(prefix), submitted)
        self.assertEqual(submitted.split("\n", 1)[1], text)
        [message] = session.delivered()
        self.assertEqual(message["via"], "terminal")
        self.assertIn(message["id"], (session.live / "terminal_relay.log").read_text())

    def test_message_is_submitted_when_the_cli_waits(self):
        session = self.session()
        session.wait(lambda: inbox.read_mark(session.live, inbox.RELAY_STATUS), "missing relay startup mark")
        inbox.put(session.live, "user", "hello")
        self.assert_delivered(session)
        self.assertEqual(session.close(), session.before)  # the terminal is restored

    def test_multi_line_message_arrives_whole(self):
        session = self.session()
        inbox.put(session.live, "user", "line one\nline two")
        session.wait(lambda: session.submitted(), "nothing was submitted")
        self.assertTrue(session.submitted()[0].endswith("\nline one\nline two"), session.submitted())

    def test_note_on_a_message_typed_while_a_delegation_runs(self):
        # §7.7 of docs/DELEGATION_DESIGN.md: the relay types the same note as the hooks deliver.
        session = self.session()
        folder = session.run / "delegations/d-20261208-101500-abcdef"
        folder.mkdir(parents=True)
        (folder / "state.json").write_text(json.dumps({"status": "running", "updated_at": time.time()}))
        inbox.put(session.live, "user", "hello")
        session.wait(lambda: session.submitted(), "the message was not submitted")
        [submitted] = session.submitted()
        self.assertTrue(submitted.startswith("［ユーザーからの伝言 "), submitted)
        self.assertEqual(submitted.split("\n", 1)[1], "hello\n" + inbox.DELEGATION_NOTE)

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

    def test_arrow_on_an_empty_box_recovers_after_the_quiet_period(self):
        session = self.session(env={"AGENTRUN_INBOX_QUIET": "4"})
        session.type(b"\x1b[D")
        inbox.put(session.live, "user", "hello")
        self.assert_waits(session)
        self.assert_delivered(session)

    def test_arrow_on_a_draft_waits_until_the_draft_is_cleared(self):
        session = self.session()
        session.type(b"draft\x1b[D")
        inbox.put(session.live, "user", "hello")
        self.assert_waits(session)
        status = inbox.read_mark(session.live, inbox.RELAY_STATUS)
        self.assertEqual(status["reason"], "input_pending")
        session.type(b"\x03")
        self.assert_delivered(session)
        self.assertEqual(len(session.submitted()), 1)

    def test_identical_redraws_do_not_hold_idle_delivery(self):
        for agent in ("claude", "codex", "antigravity"):
            with self.subTest(agent=agent), tempfile.TemporaryDirectory() as temp:
                session = Session(temp, agent=agent, env={"FAKE_REDRAW": "1"})
                try:
                    inbox.put(session.live, "user", "hello")
                    self.assert_delivered(session)
                    self.assertEqual(len(session.submitted()), 1)
                finally:
                    session.close()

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

    def test_untouched_terminal_does_not_wait_for_a_nonexistent_keystroke(self):
        for agent in ("claude", "codex", "antigravity"):
            with self.subTest(agent=agent):
                session = self.session(agent=agent, env={"AGENTRUN_INBOX_QUIET": "600"})
                session.wait(lambda live=session.live: inbox.listening(live, inbox.RELAY_LOCK), "missing listener lock")
                item = inbox.put(session.live, "process", "finished with no console input", process="sweep", exit_code=3)
                line = inbox.receipt(item)
                self.assert_delivered(session, "finished with no console input\n" + line, "［プロセス終了の通知 ")
                self.assertEqual(len(session.submitted()), 1)
                self.assertEqual(inbox.receipt_ids(session.live)["pending"], [item["id"]])
                self.assertFalse(inbox.check_receipts(session.live, line))
                self.assertEqual(inbox.receipt_ids(session.live)["seen"], [item["id"]])
                session.close()
                self.assertFalse(inbox.listening(session.live, inbox.RELAY_LOCK))

    def test_without_a_known_input_box_nothing_is_typed(self):
        session = self.session(agent=None)
        inbox.put(session.live, "user", "hello")
        self.assert_waits(session)
        session.type(b"typed\r")
        session.wait(lambda: session.submitted() == ["typed"], "typing no longer reaches the CLI")

    def test_relay_off_keeps_the_terminal_direct(self):
        session = self.session(env={"AGENTRUN_TERMINAL_RELAY": "0"})
        self.assertIsNone(inbox.read_mark(session.live, inbox.RELAY_STATUS))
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

    def test_without_session_json_the_agent_is_the_program_not_a_folder(self):
        # A temporary folder such as /scratch/claude/... used to make every command look like Claude Code.
        missing = Path("/nonexistent")
        for command, agent in ((["python3", "/scratch/claude/claude-1/s/fake.py"], None),
                               (["/usr/local/bin/claude", "--resume", "x"], "claude"),
                               (["bash", "-l", "-c", "cd /home/me/claude/work && exec codex resume"], "codex"),
                               (["/opt/codex/bin/agy", "--cwd", "/runs/x"], "antigravity"),
                               (["bash", "-c", "claude || codex"], None)):
            with self.subTest(command=command):
                self.assertEqual(relay.detect_agent(missing, command), agent)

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

    def mirror(self, text):
        mirror = relay.Mirror(10, 60)
        self.addCleanup(mirror.stop)
        self.update(mirror, text)
        return mirror

    def update(self, mirror, text):
        mirror.push(text.encode())
        deadline = time.monotonic() + 5
        while not mirror.current():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

    def screen(self, agent, text):
        return self.mirror(text).input_empty(agent)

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

    def test_codex_0_174_box_between_rules(self):
        self.assertTrue(self.screen("codex", self.box("\x1b[2mAsk Codex to do anything\x1b[22m", "›")))
        self.assertFalse(self.screen("codex", self.box("draft", "›")))
        # a rule only under the line is not the box
        self.assertFalse(self.screen("codex", f"\x1b[2J\x1b[Hhi\r\n› x\x1b[0m\r\n{self.RULE}\r\n"))

    def test_unknown_agent_is_never_empty(self):
        self.assertFalse(self.screen(None, self.box("")))

    def test_only_visible_changes_count_as_output_activity(self):
        text = self.box("\x1b[2mTry something\x1b[22m")
        mirror = self.mirror(text)
        changed = mirror.last_change
        for output in ("\x1b[?2004h\x1b[>4;2m\x1b[?25l", "\x1b[0m", "\x1b[H", text):
            self.update(mirror, output)
            self.assertEqual(mirror.last_change, changed)
        # A clear and redraw may arrive in separate reads of the PTY.
        mirror.push(b"\x1b[2J")
        self.update(mirror, text)
        self.assertEqual(mirror.last_change, changed)
        self.update(mirror, self.box("", "❯").replace("history", "working"))
        self.assertGreater(mirror.last_change, changed)

    def test_backlog_overflow_can_recover_on_resize(self):
        mirror = self.mirror(self.box(""))
        mirror.push(b"x" * (relay.SCREEN_BACKLOG + 1))
        self.assertFalse(mirror.current())
        mirror.resize(10, 60)
        self.update(mirror, self.box(""))
        self.assertTrue(mirror.input_empty("claude"))

    def test_full_repaint_recovers_an_unattended_terminal_without_trusting_partial_or_draft_input(self):
        mirror = self.mirror(self.box(""))
        mirror.push(b"x" * (relay.SCREEN_BACKLOG + 1))
        mirror.push(b"\x1b[H")
        self.assertFalse(mirror.current())
        self.update(mirror, self.box("draft"))
        self.assertFalse(mirror.input_empty("claude"))
        self.update(mirror, self.box(""))
        self.assertTrue(mirror.input_empty("claude"))


class MessagesTests(unittest.TestCase):
    """Keys typed while a message is being pasted wait for its Enter."""

    def test_stale_terminal_cannot_submit_a_partial_paste_or_claim_later_arrivals(self):
        with tempfile.TemporaryDirectory() as temp:
            live = Path(temp) / "live"
            live.mkdir()
            written = []
            messages = relay.Messages(Path(temp), "codex", written.append)
            messages.inbox = inbox
            messages.typed_ids = ["20261203T010203000000-abcdef"]
            messages.enter_at = time.monotonic() - 1
            messages.disconnect()
            inbox.put(live, "process", "waiting", process="job")
            messages.tick()
            self.assertEqual(written, [])
            self.assertEqual(inbox.unconfirmed(live), messages.typed_ids)
            self.assertEqual(inbox.relay_status(live), "disabled")
            self.assertEqual(len(inbox.pending(live)), 1)

    def test_a_known_draft_is_not_a_healthy_listener_during_keyboard_quiet(self):
        with tempfile.TemporaryDirectory() as temp:
            messages = relay.Messages(Path(temp), "antigravity", lambda _: None)
            messages.keys.feed(b"draft")
            messages.quiet = 60
            self.assertEqual(messages.waiting_reason(time.monotonic()), "input_pending")

    def test_native_wake_has_priority_then_falls_back_without_overwriting_a_draft(self):
        with tempfile.TemporaryDirectory() as temp:
            live = Path(temp) / "live"
            live.mkdir()
            inbox.mark_stopped(live)
            written = []
            messages = relay.Messages(Path(temp), "claude", written.append)
            messages.inbox = inbox
            messages.mirror = type("M", (), {"input_empty": lambda self, agent: True,
                                             "current": lambda self: True, "last_change": 0.0})()
            messages.keys.last_key = messages.last_output = time.monotonic() - 150
            messages.status_at = time.monotonic() - 31
            messages.step()
            self.assertEqual(inbox.relay_status(live), "ready")  # refreshed even with an empty inbox
            item = inbox.put(live, "delegate", "Task done")
            with os.fdopen(inbox.wake_lock(live, create=True), "wb") as listener:
                fcntl.flock(listener, fcntl.LOCK_EX)
                messages.next_check = 0
                messages.step()
                self.assertEqual(inbox.relay_status(live), "claude_wake")
                self.assertFalse(written)
            mark = live / inbox.WAKE_REQUEST
            inbox.write_json(mark, {"at": time.time(), "ids": [item["id"]]})
            messages.next_check = 0
            messages.step()
            self.assertFalse(written)
            inbox.write_json(mark, {"at": time.time() - inbox.WAKE_GRACE - 1, "ids": [item["id"]]})
            messages.keys.count = 3
            messages.next_check = 0
            messages.step()
            self.assertFalse(written)
            self.assertEqual(inbox.relay_status(live), "input_pending")
            messages.keys.count = messages.next_check = 0
            messages.step()
            self.assertEqual(len(written), 1)
            self.assertIn(b"Task done", written[0])
            self.assertEqual(inbox.delivered(live)[0]["via"], "terminal")
            self.assertEqual(inbox.receipt_ids(live)["pending"], [item["id"]])

    def test_partial_input_and_nonempty_or_unavailable_screens_do_not_recover(self):
        with tempfile.TemporaryDirectory() as temp:
            live = Path(temp) / "live"
            live.mkdir()
            inbox.mark_stopped(live)
            for data, empty, current, expected in (
                    (b"\x1b[D", True, True, "ready"),
                    (b"\x1b[D", False, True, "input_pending"),
                    (b"\x1b[D", True, False, "screen_unavailable"),
                    (b"draft", True, True, "input_pending"),
                    (b"\x1b[D\x1b[200~", True, True, "input_pending"),
                    (b"\x1b[D\xe3", True, True, "input_pending"),
                    (b"\x1b[", True, True, "input_pending")):
                with self.subTest(data=data, empty=empty, current=current):
                    messages = relay.Messages(Path(temp), "claude", lambda data: None)
                    messages.inbox = inbox
                    messages.mirror = type("M", (), {"input_empty": lambda self, agent, value=empty: value,
                                                     "current": lambda self, value=current: value,
                                                     "last_change": 0.0})()
                    messages.keys.feed(data)
                    messages.keys.last_key = messages.last_output = time.monotonic() - 100
                    self.assertEqual(messages.waiting_reason(time.monotonic()), expected)
                    if expected == "ready":
                        self.assertEqual(messages.keys.count, 0)

    def test_status_write_failure_does_not_disable_delivery(self):
        with tempfile.TemporaryDirectory() as temp:
            live = Path(temp) / "live"
            live.mkdir()
            inbox.put(live, "user", "hello")
            inbox.mark_stopped(live)
            written = []
            messages = relay.Messages(Path(temp), "claude", written.append)
            messages.inbox = inbox
            messages.mirror = type("M", (), {"input_empty": lambda self, agent: True,
                                             "current": lambda self: True, "last_change": 0.0})()
            messages.keys.last_key = messages.last_output = time.monotonic() - 100
            original = inbox.write_json

            def write(path, value):
                if path.name == inbox.RELAY_STATUS:
                    raise OSError("read only")
                return original(path, value)

            with patch.object(inbox, "write_json", side_effect=write):
                messages.tick()
            self.assertTrue(messages.enabled)
            self.assertTrue(written[0].startswith(relay.PASTE_START.encode()))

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


class DelegationNoteTests(unittest.TestCase):
    """Messages.step adds the note of §7.7 (docs/DELEGATION_DESIGN.md) to what it types; a check that
    fails is logged and the message is typed without it."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.run = Path(self.temp.name) / "run"
        self.live = self.run / "live"
        self.live.mkdir(parents=True)
        self.written = []
        self.messages = relay.Messages(self.run, "claude", self.written.append)
        self.messages.inbox = inbox
        self.messages.mirror = type("M", (), {"input_empty": lambda self, agent: True})()
        self.messages.waiting_reason = lambda now: "ready"

    def state(self, status, updated_at, folder=None):
        folder = folder or self.run / "delegations/d-20261208-101500-abcdef"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "state.json").write_text(json.dumps({"status": status, "updated_at": updated_at}))
        return folder / "state.json"

    def typed(self, kind="user", text="hello"):
        inbox.put(self.live, kind, text)
        self.messages.next_check = 0.0
        self.messages.enter_at = self.messages.verify_at = None  # the Enter of the last one was sent
        self.written.clear()
        self.messages.step()
        self.assertTrue(self.messages.enabled)
        [pasted] = self.written
        self.assertIn(text.encode("utf-8"), pasted)
        return pasted.decode("utf-8")

    def test_running_and_within_a_minute(self):
        self.state("installing", time.time() - 3600)
        self.assertIn("hello\r" + inbox.DELEGATION_NOTE, self.typed())
        self.state("done", time.time() - 20)
        self.assertIn(inbox.DELEGATION_NOTE, self.typed("overseer"))
        self.state("done", time.time() - 90)
        self.assertNotIn(inbox.DELEGATION_NOTE_MARK, self.typed())

    def test_not_for_other_kinds_or_without_delegations(self):
        self.assertNotIn(inbox.DELEGATION_NOTE_MARK, self.typed())
        self.state("running", time.time())
        self.assertNotIn(inbox.DELEGATION_NOTE_MARK, self.typed("process", "プロセス train が終了しました"))

    def test_symlinked_state_is_ignored(self):
        real = self.state("running", time.time(), Path(self.temp.name) / "elsewhere")
        folder = self.run / "delegations/d-20261208-101500-abcdef"
        folder.mkdir(parents=True)
        (folder / "state.json").symlink_to(real)
        self.assertNotIn(inbox.DELEGATION_NOTE_MARK, self.typed())

    def test_a_failed_check_is_logged_and_delivery_goes_on(self):
        elsewhere = Path(self.temp.name) / "elsewhere"
        self.state("running", time.time(), elsewhere / "d-20261208-101500-abcdef")
        (self.run / "delegations").symlink_to(elsewhere)
        self.assertNotIn(inbox.DELEGATION_NOTE_MARK, self.typed())
        self.assertIn("委任の状態を確かめられませんでした", (self.live / "terminal_relay.log").read_text())
        self.assertEqual(inbox.pending(self.live), [])


if __name__ == "__main__":
    unittest.main()
