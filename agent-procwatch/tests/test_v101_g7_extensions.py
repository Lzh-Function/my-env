"""v1.0.1 (G7): background launches the PreToolUse hook missed in v1.0.0 (review C3-extensions#6).
The hook now reads the command the way a shell splits it, instead of with regular expressions on
the text with its quoted parts removed."""

import json
import os
import subprocess
import sys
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


if __name__ == "__main__":
    unittest.main()
