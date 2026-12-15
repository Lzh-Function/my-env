"""v1.0.2: interactive sessions start in windows of agentrun's tmux session (tmux_windows.py).

The tmux tests run their own tmux server (TMUX_TMPDIR in the test's folder) and a stand-in srun,
so nothing reaches the tmux of the person who runs them.
"""

import contextlib
import io
import json
import os
import pty
import select
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
LAUNCHER = ROOT / "runtime/agentrun/agentrun"
MODULE = ROOT / "runtime/agentrun/tmux_windows.py"
sys.path.insert(0, str(ROOT / "runtime/agentrun"))
sys.path.insert(0, str(TESTS))

import tmux_windows  # noqa: E402
from test_interactive_terminal import MOCK_SRUN  # noqa: E402

SESSION_END = "この窓のセッションは終わりました"


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="agentrun tmux ")

        def remove():
            # The login shells of the test's tmux write their history into HOME as the server is
            # killed (the cleanup before this one): wait a little for them instead of failing.
            for _ in range(30):
                try:
                    temp.cleanup()
                    return
                except OSError:
                    time.sleep(0.1)
            temp.cleanup()

        self.addCleanup(remove)
        self.root = Path(temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        (self.home / ".hushlogin").touch()  # login shells in the test's tmux skip the system's motd script
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.env = {key: value for key, value in os.environ.items()
                    if key not in ("TMUX", "TMUX_PANE", "AGENTRUN_TMUX") and not key.startswith("SLURM_")}
        self.env.update(HOME=str(self.home), PATH=f"{self.bin}:{os.environ['PATH']}")


class ChoiceTests(Base):
    """Whether a launch uses a window: --no-tmux > AGENTRUN_TMUX > agentrun tmux on|off > on."""

    def test_the_choice_and_where_it_comes_from(self):
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertEqual(tmux_windows.choice(), ("on", "既定"))
            tmux_windows.save("off")
            path = self.home / ".agentrun/tmux.json"
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(json.loads(path.read_text()), {"windows": "off"})
            self.assertEqual(tmux_windows.choice(), ("off", "agentrun tmux"))
            os.environ["AGENTRUN_TMUX"] = "on"
            self.assertEqual(tmux_windows.choice(), ("on", "AGENTRUN_TMUX"))
            self.assertEqual(tmux_windows.choice(no_tmux=True), ("off", "--no-tmux"))
            tmux_windows.save("on")
            os.environ["AGENTRUN_TMUX"] = "off"
            self.assertEqual(tmux_windows.choice(), ("off", "AGENTRUN_TMUX"))
            os.environ["AGENTRUN_TMUX"] = "maybe"
            with contextlib.redirect_stderr(io.StringIO()) as warned:
                self.assertEqual(tmux_windows.choice(), ("on", "agentrun tmux"))
            self.assertIn("AGENTRUN_TMUX=maybe", warned.getvalue())

    def test_the_command_line_saves_and_shows_the_choice(self):
        off = subprocess.run([str(LAUNCHER), "tmux", "off"], env=self.env, capture_output=True, text=True)
        self.assertEqual(off.returncode, 0, off.stderr)
        self.assertIn("そのまま動かします", off.stdout)
        shown = subprocess.run([str(LAUNCHER), "tmux"], env=self.env, capture_output=True, text=True)
        self.assertIn("off（agentrun tmux）", shown.stdout)
        self.assertEqual(subprocess.run([str(LAUNCHER), "tmux", "sideways"], env=self.env,
                                        capture_output=True).returncode, 2)

    def test_a_pane_where_a_person_types_is_told_from_a_scripts_window(self):
        for command in ("", "bash", "-bash", "/bin/zsh -l", "fish --login", "tcsh"):
            self.assertTrue(tmux_windows.shell_command(command), command)
        for command in ("bash /home/u/.agentrun/hold-resume/x.sh", "agentrun resume X", "python3 tool.py",
                        "vim", "bash -c 'agentrun assist'", "'unbalanced"):
            self.assertFalse(tmux_windows.shell_command(command), command)

    def test_without_a_terminal_or_tmux_the_session_starts_in_place(self):
        no_terminal = subprocess.run([sys.executable, str(MODULE), "want"], env=self.env, stdin=subprocess.DEVNULL,
                                     capture_output=True, text=True)
        self.assertEqual(no_terminal.returncode, 1)
        # A terminal, but no tmux on the PATH: said once, then in place.
        python = self.bin / "python3"
        python.symlink_to(sys.executable)
        env = dict(self.env, PATH=str(self.bin))
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        result = subprocess.run([str(python), str(MODULE), "want"], env=env, stdin=slave, stdout=slave,
                                stderr=subprocess.PIPE, text=True)
        os.close(slave)
        self.assertEqual(result.returncode, 1)
        self.assertIn("tmux が見つからないので、この端末でそのまま起動します", result.stderr)

    def test_a_windows_script_carries_the_terminal_but_not_its_markers(self):
        env = dict(self.env, TMUX="/tmp/x,1,0", TMUX_PANE="%3", _AGENTRUN_IN_WINDOW="1",
                   _AGENTRUN_RESUME_CONFIRMED="1", GH_TOKEN="kept for the window", SLURM_JOB_ID="77")
        with mock.patch.dict(os.environ, env, clear=True):
            path = tmux_windows.write_script(["echo body"], name="t")
        self.assertTrue(str(path).startswith(str(self.home / ".agentrun/tmux-windows") + "/"))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        text = path.read_text()
        self.assertEqual(text.splitlines()[1], 'rm -f -- "$0"')
        self.assertIn("export GH_TOKEN='kept for the window'", text)
        for name in ("TMUX=", "TMUX_PANE=", "_AGENTRUN_IN_WINDOW=", "_AGENTRUN_RESUME_CONFIRMED="):
            self.assertNotIn(f"export {name}", text)
        # Slurm variables of an old allocation (the tmux server's) are dropped before the export lines.
        self.assertLess(text.index("SLURM_*"), text.index("export SLURM_JOB_ID"))
        subprocess.run(["bash", "-n", str(path)], check=True)

    def test_launch_options(self):
        script = 'source "$1"; ensure_default_gh_env_file() { :; }; parse_run_args --no-tmux; printf "%s\\n" "$NO_TMUX"'
        result = subprocess.run(["bash", "-c", script, "bash", str(LAUNCHER)], env=self.env, cwd=self.root,
                                capture_output=True, text=True)
        self.assertEqual(result.stdout.splitlines()[-1], "1", result.stderr)
        # resume takes it as one of its launch options.
        result = subprocess.run([str(LAUNCHER), "resume", "--no-tmux", "--list"], env=self.env, cwd=self.root,
                                capture_output=True, text=True)
        self.assertNotIn("知らないオプション", result.stderr)
        # The hidden command a window runs refuses what it was not made for.
        result = subprocess.run([str(LAUNCHER), "__window-session", str(self.root / "missing"), ".", "x"],
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("引数が不正です", result.stderr)

    def test_ps_shows_the_window_of_a_session(self):
        import active
        run = self.root / ".agent-runs/20261203_100000_assist_codex"
        run.mkdir(parents=True)
        jobs = {"9001": {"job": "9001", "state": "RUNNING", "partition": "gpu", "nodes": "n1", "cpus": "8",
                         "elapsed": "1:00", "limit": "2:00:00", "tres": "", "workdir": "", "name": "agentrun-hold"}}
        item = {"run": run, "agent": "codex", "mode": "assist", "repo": str(self.root), "overlap": True,
                "updated": "", "batch": False, "step": "3", "queued": False, "task": ""}
        places = {str(run.resolve()): ("@4", "agentrun:2", "repo-codex")}
        with contextlib.redirect_stdout(io.StringIO()) as shown:
            active.show(jobs, {"9001": [item]}, [], places)
        self.assertIn(f"tmux の窓: agentrun:2（repo-codex。agentrun attach {run.name} で移れます）", shown.getvalue())


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class WindowTests(Base):
    """A launch with a terminal, against a tmux server of the test's own."""

    def setUp(self):
        super().setUp()
        srun = self.bin / "srun"
        srun.write_text(MOCK_SRUN)
        srun.chmod(0o755)
        squeue = self.bin / "squeue"
        squeue.write_text("#!/bin/sh\nexit 1\n")
        squeue.chmod(0o755)
        sockets = self.root / "tmux"
        sockets.mkdir()
        self.repo = self.root / "my repo"
        self.repo.mkdir()
        self.env.update(TMUX_TMPDIR=str(sockets), SHELL="/bin/bash", TERM="xterm-256color",
                        AGENTRUN_HISTORY_DIR=str(self.root / "central-history"), TEST_SRUN_MODE="normal",
                        TEST_SRUN_PID=str(self.root / "srun.pid"))
        self.addCleanup(subprocess.run, ["tmux", "kill-server"], env=self.env, capture_output=True)

    def tmux(self, *args, check=True):
        result = subprocess.run(["tmux", *args], env=self.env, capture_output=True, text=True)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def windows(self, session="agentrun"):
        result = subprocess.run(["tmux", "list-windows", "-t", f"={session}", "-F", "#{window_id} #{window_name}"],
                                env=self.env, capture_output=True, text=True)
        return [tuple(line.split(" ", 1)) for line in result.stdout.splitlines()] if result.returncode == 0 else []

    def wait(self, check, what, seconds=20, pump=None):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if pump:
                pump()
            value = check()
            if value:
                return value
            time.sleep(0.1)
        self.fail(f"timed out waiting for {what}")

    def pane(self, target):
        return self.tmux("capture-pane", "-p", "-J", "-S", "-200", "-t", target, check=False)

    def runs(self):
        return sorted(p for p in (self.repo / ".agent-runs").glob("*_assist_codex*") if not p.is_symlink())

    def test_editor_is_reused_in_existing_sessions_and_recreated_after_exit(self):
        binary = self.home / ".agentrun/nvim/bin/nvim"
        binary.parent.mkdir(parents=True)
        binary.write_text('#!/bin/sh\nprintf "%s\\n" "$NVIM_APPNAME" "$PWD" "$@"\nexec sleep 60\n')
        binary.chmod(0o755)
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertTrue(tmux_windows.ensure_session(self.repo))
            self.assertFalse(tmux_windows.ensure_session(self.root))
        self.assertEqual([name for _, name in self.windows()], ["shell", "nvim"])
        editor = self.windows()[1][0]
        self.wait(lambda: "agentrun-nvim" in self.pane(editor), "the editor to start")
        self.assertIn(str(self.repo), self.pane(editor))
        self.assertIn(str(MODULE.with_name("nvim") / "init.lua"), self.pane(editor))
        self.assertEqual(self.tmux("show-options", "-wv", "-t", editor, "@agentrun_kind").strip(), "editor")
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertEqual(tmux_windows.windows(), {})  # the editor is not an agent run
            self.tmux("rename-window", "-t", editor, "my editor")
            tmux_windows.ensure_session(self.root)
        self.assertEqual([name for _, name in self.windows()], ["shell", "my editor"])
        self.tmux("kill-window", "-t", editor)
        with mock.patch.dict(os.environ, self.env, clear=True):
            tmux_windows.ensure_session(self.root)
        self.assertEqual([name for _, name in self.windows()], ["shell", "nvim"])
        self.assertNotEqual(self.windows()[1][0], editor)

    def test_concurrent_launches_create_only_one_editor(self):
        binary = self.home / ".agentrun/nvim/bin/nvim"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\nexec sleep 60\n")
        binary.chmod(0o755)
        command = [sys.executable, "-c", "import tmux_windows; tmux_windows.ensure_session('.')"]
        env = dict(self.env, PYTHONPATH=str(MODULE.parent))
        processes = [subprocess.Popen(command, cwd=self.repo, env=env, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True) for _ in range(3)]
        for process in processes:
            output, error = process.communicate(timeout=20)
            self.assertEqual(process.returncode, 0, output + error)
        self.assertEqual([name for _, name in self.windows()], ["shell", "nvim"])

    def test_from_a_plain_terminal_the_session_runs_in_a_new_window_and_the_terminal_enters_tmux(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        output = bytearray()

        def pump():
            while select.select([master], [], [], 0)[0]:
                try:
                    output.extend(os.read(master, 65536))
                except OSError:
                    return

        proc = subprocess.Popen([str(LAUNCHER), "assist", "--agent", "codex", "--no-hold"], cwd=self.repo,
                                env=self.env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        os.close(slave)
        self.addCleanup(lambda: proc.poll() is not None or proc.kill())
        found = self.wait(lambda: len(self.windows()) == 2 and self.windows(), "two windows", pump=pump)
        (shell_id, shell_name), (window, name) = found
        self.assertEqual((shell_name, name), ("shell", "my repo·codex"))
        [run] = self.wait(self.runs, "the run folder", pump=pump)
        self.assertEqual(self.tmux("show-options", "-wv", "-t", window, "@agentrun_run").strip(),
                         os.path.realpath(run))
        self.assertEqual(self.tmux("show-options", "-wv", "-t", shell_id, "@agentrun_shell").strip(), "1")
        self.assertEqual(self.tmux("show-options", "-v", "-t", "=agentrun:", "mouse").strip(), "on")
        # The session runs in the window: srun there, then the usual clean-up, then a wait for Enter.
        text = self.wait(lambda: SESSION_END in self.pane(window) and self.pane(window), "the session's end",
                         pump=pump)
        self.assertTrue((self.root / "srun.pid").exists())  # the stand-in srun ran (in the window)
        self.assertIn("対話セッション終了（exit=0）", text)
        self.assertIn("exit=0）。Enter で窓を閉じます", text)
        self.assertFalse((run / "home").exists())
        self.assertEqual(list((self.home / ".agentrun/tmux-windows").iterdir()), [])  # scripts removed as they ran
        # attach RUN knows the window from its option.
        self.assertIn("my repo·codex", self.tmux("list-windows", "-t", "=agentrun"))
        self.tmux("send-keys", "-t", window, "Enter")
        self.wait(lambda: len(self.windows()) == 1, "the window to close", pump=pump)
        self.assertIsNone(proc.poll())  # the terminal is a tmux client now
        self.tmux("detach-client", "-s", "=agentrun")
        self.wait(lambda: proc.poll() is not None, "the terminal to leave tmux", pump=pump)
        pump()
        self.assertEqual(proc.returncode, 0)
        self.assertIn("tmux から抜けました", bytes(output).decode("utf-8", "replace"))

    def test_inside_tmux_a_shell_pane_adds_a_window_and_a_scripts_window_runs_in_place(self):
        self.tmux("new-session", "-d", "-s", "mine", "-x", "200", "-y", "50", "-c", str(self.repo))
        launch = f"{shlex.quote(str(LAUNCHER))} assist --agent codex --no-hold"
        self.tmux("send-keys", "-t", "=mine:0", launch, "Enter")
        found = self.wait(lambda: len(self.windows()) == 2 and self.windows(), "the session's window")
        window = found[1][0]
        self.assertEqual(found[1][1], "my repo·codex")
        self.wait(lambda: SESSION_END in self.pane(window), "the session's end")
        # The pane it was typed in is a shell again; nobody looked at tmux, so nothing could switch.
        self.assertIn("agentrun attach で開けます", self.pane("=mine:0"))
        self.assertEqual(len(self.windows("mine")), 1)
        [run] = self.runs()
        # The session ended: its window no longer counts as the run's.
        self.assertEqual(self.tmux("show-options", "-wqv", "-t", window, "@agentrun_run").strip(), "")
        with mock.patch.dict(os.environ, self.env, clear=True):
            finished = tmux_windows.finished_panes([run])
            self.assertEqual(finished[str(run)][0][2], "my repo·codex")
            # The pane remembers its completed run even after the live option is cleared.
            self.assertTrue(self.tmux("show-options", "-pqv", "-t", window, "@agentrun_finished").strip()
                            .endswith(":" + str(run)))
            # An Enter prompt left by the previous version has no finished marker.
            self.tmux("set-option", "-pu", "-t", window, "@agentrun_finished")
            self.assertEqual(tmux_windows.finished_panes([run]), finished)
        attach = f"{shlex.quote(str(LAUNCHER))} attach {run.name}; echo ATTACHED=$?"
        self.tmux("send-keys", "-t", "=mine:0", attach, "Enter")
        self.wait(lambda: "ATTACHED=1" in self.pane("=mine:0"), "attach to refuse")
        self.assertIn("の tmux の窓が見つかりません", self.pane("=mine:0"))
        self.tmux("send-keys", "-t", window, "Enter")
        self.wait(lambda: len(self.windows()) == 1, "the window to close")
        # A window tmux started with a command (like hold resume's or the group chat's): in place.
        script = self.root / "start.sh"
        script.write_text(f"cd {shlex.quote(str(self.repo))}\n{launch}\necho IN_PLACE_DONE=$?\nsleep 60\n")
        self.tmux("new-window", "-t", "=mine:", "-n", "scripted", f"bash {shlex.quote(str(script))}")
        self.wait(lambda: "IN_PLACE_DONE=0" in self.pane("=mine:scripted"), "the in-place session")
        self.assertIn("対話セッション終了（exit=0）", self.pane("=mine:scripted"))
        self.assertEqual(len(self.windows()), 1)  # only agentrun's shell window
        self.assertEqual(len(self.runs()), 2)

    def test_a_named_session_shows_its_name_on_the_tab_and_in_the_history(self):
        # v1.0.6: --name replaces the folder on the tab, is kept on the host and titles the conversation.
        self.tmux("new-session", "-d", "-s", "mine", "-x", "200", "-y", "50", "-c", str(self.repo))
        launch = f"{shlex.quote(str(LAUNCHER))} assist --agent codex --no-hold --name '損失の調査  第2回'"
        self.tmux("send-keys", "-t", "=mine:0", launch, "Enter")
        found = self.wait(lambda: len(self.windows()) == 2 and self.windows(), "the session's window")
        window, name = found[1]
        self.assertEqual(name, "損失の調査 第2回·codex")

        def option(name):
            # The window is named when tmux creates it; its options are set just after.
            result = subprocess.run(["tmux", "show-options", "-wv", "-t", window, name], env=self.env,
                                    capture_output=True, text=True)
            return result.stdout.strip() if result.returncode == 0 else ""

        self.assertEqual(self.wait(lambda: option("@agentrun_repo"), "the window's options"),
                         os.path.realpath(self.repo))
        self.assertEqual(option("@agentrun_kind"), "session")
        self.wait(lambda: SESSION_END in self.pane(window), "the session's end")
        [run] = self.runs()
        store = json.loads((self.home / ".agentrun/run-names.json").read_text())
        self.assertEqual(store["runs"][os.path.realpath(run)]["name"], "損失の調査 第2回")
        titles = json.loads((self.root / "central-history/titles.json").read_text())
        self.assertEqual([entry["title"] for entry in titles.values()], ["損失の調査 第2回"])

    def test_no_tmux_and_the_saved_choice_keep_the_session_in_the_terminal(self):
        self.tmux("new-session", "-d", "-s", "mine", "-x", "200", "-y", "50", "-c", str(self.repo))
        launch = f"{shlex.quote(str(LAUNCHER))} assist --agent codex --no-hold"
        self.tmux("send-keys", "-t", "=mine:0", f"{launch} --no-tmux; echo FIRST=$?", "Enter")
        self.wait(lambda: "FIRST=0" in self.pane("=mine:0"), "the first session")
        subprocess.run([str(LAUNCHER), "tmux", "off"], env=self.env, check=True, capture_output=True)
        self.tmux("send-keys", "-t", "=mine:0", f"{launch}; echo SECOND=$?", "Enter")
        self.wait(lambda: "SECOND=0" in self.pane("=mine:0"), "the second session")
        self.assertEqual(self.windows(), [])  # agentrun's tmux session was never made
        self.assertEqual(self.pane("=mine:0").count("対話セッション終了（exit=0）"), 2)
        self.assertEqual(len(self.runs()), 2)

    def test_attach_finds_a_running_sessions_window_and_closing_the_window_cleans_up(self):
        self.env["TEST_SRUN_MODE"] = "hold"  # srun waits until it is stopped
        self.tmux("new-session", "-d", "-s", "mine", "-x", "200", "-y", "50", "-c", str(self.repo))
        launch = f"{shlex.quote(str(LAUNCHER))} assist --agent codex --no-hold"
        self.tmux("send-keys", "-t", "=mine:0", launch, "Enter")
        window = self.wait(lambda: len(self.windows()) == 2 and self.windows()[1][0], "the session's window")
        self.wait(lambda: (self.root / "srun.pid").exists(), "srun")
        [run] = self.runs()
        self.assertTrue((run / "home").exists())
        attach = f"{shlex.quote(str(LAUNCHER))} attach {run.name}; echo ATTACHED=$?"
        self.tmux("send-keys", "-t", "=mine:0", attach, "Enter")
        self.wait(lambda: "ATTACHED=0" in self.pane("=mine:0"), "attach")
        self.assertEqual(self.tmux("display-message", "-p", "-t", "=agentrun:", "#{window_id}").strip(), window)
        import tmux_windows as module
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertEqual(module.find(str(run))[0], window)
            self.assertEqual(module.find(run.name)[0], window)
            self.assertIsNone(module.find("20990101_000000_assist_codex"))
        # Closing the window ends the session the way a lost terminal does: srun stops, the home goes.
        self.tmux("kill-window", "-t", window)
        self.wait(lambda: not (run / "home").exists(), "the clean-up", seconds=30)
        pid = int((self.root / "srun.pid").read_text())
        self.wait(lambda: not Path(f"/proc/{pid}").exists(), "srun to stop")
        # The terminal was gone: the clean-up said what it did in the run's log.
        self.wait(lambda: "一時 home を削除しています" in (run / "live/post_exit.log").read_text(), "the log")
        self.assertTrue((run / "live/history_export.json").exists())


if __name__ == "__main__":
    unittest.main()
