"""Fixes from the v1.0.0 review (G7): background launches the hook missed, names taken twice by
concurrent launches, automatic names that could not be used, --log files emptied on reuse, and
SIGHUP ignored by the started command."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = ROOT / "bin/procwatch"
sys.path.insert(0, str(ROOT))

from agent_procwatch.cli import backgrounding, only_procwatch  # noqa: E402


class BackgroundDetectionTest(unittest.TestCase):
    """C3-extensions#6: each form the review found passing is refused now; ordinary commands still pass."""

    MISSED_BEFORE = [
        "cmd > log 2>&1&",                                 # & right after a digit
        "sleep 600&",
        "python train.py --epochs 50&",
        'bash -c "nohup python a.py > log 2>&1 &"',        # inside bash -c "..."
        'bash -c "python train.py > train.log 2>&1 &"',    # the review's scenario
        "python train.py & procwatch wait x",              # a word `wait` that is not the wait builtin
        "cmd & # do not wait",                             # `wait` only in a comment
        "procwatch list; nohup python x.py &",             # procwatch first, something else after
        "tmux new -ds x sleep 9",                          # -d bundled with -s
    ]
    STILL_REFUSED = [
        "nohup python train.py > log 2>&1 &", "python train.py &", "setsid python x.py",
        "tmux new -d -s t 'python x.py'", "screen -dmS t python x.py", "(sleep 5 &)",
        "bash -lc 'sleep 9 &'", "sh -c 'sh -c \"sleep 1 &\"'", "eval 'sleep 1 &'", "a &\nb",
        "(a & b &); wait", "srun bash -c 'a &'", "env A=1 nohup x",
    ]
    ALLOWED = [
        "ls 2>&1 | head", "make &> build.log", "a && b", "curl 'https://x?a=1&b=2'",
        "python a.py & python b.py & wait", "procwatch start t -- bash -c 'sleep 1 &'",
        'echo "a & b"', "grep -c '&' f", "git commit -m 'use nohup & wait'", "cmd # comment &",
        "tmux new -s dev", "tmux new -sdev", "screen -ls", "cat <(sort a) > b", "a |& tee log",
        "ls >&2", "diff <(a) <(b) && echo same", "procwatch wait x",
    ]

    def test_the_forms_the_review_found_are_refused(self):
        for command in self.MISSED_BEFORE + self.STILL_REFUSED:
            self.assertTrue(backgrounding(command), command)

    def test_ordinary_commands_pass(self):
        for command in self.ALLOWED:
            self.assertIsNone(backgrounding(command), command)

    # Quotes or a backslash on the program's name do not change what the shell runs.
    QUOTED_PROGRAMS = [
        '"tmux" new -d -s x python t.py', "'bash' -c 'python a.py &'", "\\nohup python a.py > log 2>&1",
        "'setsid' python x.py", '"screen" -dmS t python x.py', "\"eval\" 'sleep 1 &'",
        'A="x y" "nohup" a', 'env -u X A=1 "nohup" a', 'nice -n 5 "setsid" a', 'timeout -s KILL 10 "nohup" a',
        'command "tmux" new -d', "exec 'nohup' a", "/usr/bin/'nohup' a",
    ]
    QUOTED_ARGUMENTS = [
        'echo "nohup"', "grep 'tmux new -d' notes.txt", "git commit -m 'nohup'", 'echo "bash" -c "a &"',
        "printf '%s' 'setsid'", 'A=1 B="2" procwatch start x -- bash -c "a &"', 'env "X=nohup" ls',
    ]

    def test_a_quoted_program_name_is_still_read(self):
        """Second review of C3-extensions#6: a quoted word was skipped even where it is the program."""
        for command in self.QUOTED_PROGRAMS:
            self.assertTrue(backgrounding(command), command)
        for command in self.QUOTED_ARGUMENTS:
            self.assertIsNone(backgrounding(command), command)

    def test_run_in_background_is_allowed_only_for_procwatch_alone(self):
        self.assertTrue(only_procwatch("procwatch wait t"))
        self.assertTrue(only_procwatch("/opt/x/bin/procwatch wait a && procwatch status a"))
        self.assertFalse(only_procwatch("procwatch wait x; sleep 100"))

    def hook(self, command, **extra):
        payload = {"tool_name": "Bash", "tool_input": {"command": command, **extra}}
        env = {k: v for k, v in os.environ.items() if not k.startswith("PROCWATCH_")}
        return subprocess.run([str(LAUNCHER), "hook", "pretool"], input=json.dumps(payload), text=True,
                              capture_output=True, env=env, timeout=30)

    def test_the_hook_refuses_the_review_scenario(self):
        result = self.hook('bash -c "python train.py > train.log 2>&1 &"')
        self.assertEqual(result.returncode, 2)
        self.assertIn("procwatch start NAME", result.stderr)
        self.assertEqual(self.hook("procwatch list; nohup python x.py &").returncode, 2)
        self.assertEqual(self.hook("procwatch wait x; sleep 100", run_in_background=True).returncode, 2)
        self.assertEqual(self.hook("procwatch wait x", run_in_background=True).returncode, 0)


class LaunchTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.work = self.root / "work"
        self.work.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("PROCWATCH_")}
        self.env["PROCWATCH_DIR"] = str(self.state)

    def tearDown(self):
        for record in self.state.glob("*.json"):
            try:
                data = json.loads(record.read_text())
            except ValueError:
                continue
            if data.get("pgid") and data.get("exit_code") is None and data.get("signal") is None:
                try:
                    os.killpg(data["pgid"], 9)
                except ProcessLookupError:
                    pass
        self.temp.cleanup()

    def cli(self, *args, expected=0):
        result = subprocess.run([str(LAUNCHER), *args], cwd=self.work, text=True, capture_output=True,
                                env=self.env, timeout=60)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def spawn(self, *args, at=None):
        """Run procwatch; with AT (a time.time()), each waits for that moment so they start together."""
        command = [str(LAUNCHER), *args]
        if at is not None:
            command = [sys.executable, "-c", "import os, sys, time; time.sleep(max(0, float(sys.argv[1]) - time.time())); "
                       "os.execv(sys.argv[2], sys.argv[2:])", str(at), *command]
        return subprocess.Popen(command, cwd=self.work, text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, env=self.env)

    def test_one_name_is_taken_by_one_launch_only(self):
        """C3-extensions#9: launches at the same moment never share a record."""
        at = time.time() + 1.5
        launches = [self.spawn("start", "same", "--", "bash", "-c", f"echo launch {i}; sleep 20", at=at) for i in range(10)]
        outputs = [p.communicate(timeout=60)[0] for p in launches]
        started = [o for o in outputs if "開始しました: same" in o]
        self.assertEqual(len(started), 1, outputs)
        self.assertEqual(sum("既に使われています" in o for o in outputs), 9, outputs)
        record = json.loads((self.state / "same.json").read_text())
        time.sleep(0.5)
        log = Path(record["log"]).read_text()
        self.assertEqual(log.count("launch "), 1, log)  # one command ran, and it is the recorded one
        self.assertIn(f"launch {record['command'][-1].split()[2].rstrip(';')}", log)
        self.cli("stop", "same", "--grace", "5")

    def test_automatic_names_of_concurrent_runs_differ(self):
        at = time.time() + 1.5
        runs = [self.spawn("run", "--detach-after", "0.3", "--", "bash", "-c", f"sleep 1; echo run {i}", at=at)
                for i in range(5)]
        for process in runs:
            process.communicate(timeout=60)
        records = [json.loads(p.read_text()) for p in self.state.glob("*.json")]
        self.assertEqual(len(records), 5)
        self.assertEqual(len({r["name"] for r in records}), 5)
        self.assertEqual(sorted(r["command"][-1] for r in records), sorted(f"sleep 1; echo run {i}" for i in range(5)))
        self.cli("wait", "--timeout", "30")  # each supervisor has recorded the end before the folder goes

    def test_a_file_starting_with_an_underscore_gets_a_usable_name(self):
        """C3-extensions#10."""
        (self.work / "_build.py").write_text("print('built')\n")
        output = self.cli("run", "--", sys.executable, "_build.py")
        self.assertIn("built", output)
        [record] = [json.loads(p.read_text()) for p in self.state.glob("*.json")]
        self.assertTrue(record["name"].startswith("build-"), record["name"])

    def test_a_log_given_again_keeps_the_previous_run(self):
        """C3-extensions#11: starting again with the same --log does not empty the failed run's log."""
        log = self.work / "train.log"
        self.cli("start", "train", "--log", str(log), "--", "bash", "-c", "echo first run failed; exit 1")
        self.cli("wait", "train", "--timeout", "20")
        output = self.cli("start", "train", "--log", str(log), "--", "bash", "-c", "echo second run")
        self.assertIn("前のログを", output)
        self.cli("wait", "train", "--timeout", "20")
        self.assertEqual(log.read_text(), "second run\n")
        kept = [p for p in self.work.iterdir() if p.name.startswith("train.") and p != log]
        self.assertEqual(len(kept), 1, kept)
        self.assertEqual(kept[0].read_text(), "first run failed\n")
        self.assertEqual(kept[0].suffix, ".log")
        [old] = [json.loads(p.read_text()) for p in (self.state / "old").glob("*.json")]
        self.assertEqual((old["log"], old["exit_code"]), (str(kept[0]), 1))
        # A --log file that is empty or new is simply used.
        self.cli("start", "other", "--log", str(self.work / "new.log"), "--", "true")
        self.assertNotIn("前のログ", self.cli("wait", "other", "--timeout", "20"))

    def test_the_command_does_not_inherit_an_ignored_sighup(self):
        """C3-extensions#12."""
        self.cli("start", "sig", "--", sys.executable, "-c",
                 "import signal; print(signal.getsignal(signal.SIGHUP) == signal.SIG_DFL)")
        self.assertIn("True", self.cli("wait", "sig", "--timeout", "20"))
        self.cli("start", "hup", "--", "sleep", "30")
        began = time.monotonic()
        self.assertIn("シグナル 1 で停止", self.cli("stop", "hup", "--signal", "HUP", "--grace", "8"))
        self.assertLess(time.monotonic() - began, 6)  # ended by SIGHUP, not by the SIGKILL after the grace


if __name__ == "__main__":
    unittest.main()
