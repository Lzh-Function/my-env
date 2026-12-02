"""G4-safety: the guard hooks, the file-change recorder, the gh broker and extension manifests.

Each test names the review finding it covers (B-safety#N). Nothing here needs Slurm, Apptainer,
network access or real credentials.
"""

import base64
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / "common/hooks"
LAUNCHER = ROOT / "runtime/agentrun/agentrun"
sys.path.insert(0, str(ROOT / "runtime/gh-broker"))


def hook(name, payload, env=None, timeout=30):
    data = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.run([sys.executable, str(HOOKS / f"{name}.py")], input=data, capture_output=True, text=True,
                          env=dict(os.environ, **(env or {})), timeout=timeout)


def bash(command):
    return {"tool_name": "Bash", "tool_input": {"command": command}}


class GuardHookTests(unittest.TestCase):
    """B-safety#5, #7, #8: what the guards see in a command line and in a file tool's call."""

    def assertBlocked(self, name, payload, env=None):
        result = hook(name, payload, env)
        self.assertEqual(result.returncode, 2, f"{payload!r}: {result.stdout}{result.stderr}")
        self.assertEqual(json.loads(result.stdout.splitlines()[0])["decision"], "block")

    def assertAllowed(self, name, payload, env=None):
        result = hook(name, payload, env)
        self.assertEqual((result.returncode, result.stdout), (0, ""), f"{payload!r}: {result.stderr}")

    def test_commands_on_later_lines_and_behind_prefixes_are_checked(self):
        # The scenarios of B-safety#5: each was let through before.
        for command in ("cd /workspace\nssh host ls", "echo a\nssh host ls", "timeout 5 ssh host", "/usr/bin/ssh h x",
                        "$(ssh h x)", 'echo "$(sudo ls)"', "x=`sudo id`", "env FOO=1 nice -n 5 nohup ssh h",
                        "bash -lc 'cd x && sudo ls'", "if true; then\n  ssh h\nfi", "bash <<'EOF'\nssh h\nEOF",
                        "diff <(ssh h cat f) f", "ls | xargs -n1 ssh"):
            with self.subTest(command=command):
                self.assertBlocked("block_dangerous_command", bash(command))
        for command in ("cd /workspace\npip install foo", "python -m pip install x", "uv run pip install x",
                        "uv run python -m pip install x", "uv run -m pip install x", "python3 -W ignore -m pip list",
                        "timeout 60 /usr/local/bin/pip3 install x", "echo ok; uv pip install x"):
            with self.subTest(command=command):
                self.assertBlocked("check_pip_forbidden", bash(command))
        for command in ("echo a\nsbatch x.sh", "job=$(sbatch --parsable x.sh)", "timeout 5 /usr/bin/salloc -N1"):
            with self.subTest(command=command):
                self.assertBlocked("check_sbatch_forbidden", bash(command), {"SLURM_JOB_ID": "7"})
        # The same commands written the old way are still blocked.
        self.assertBlocked("check_pip_forbidden", bash("cd a && pip install x"))
        self.assertBlocked("block_dangerous_command", bash("ls; sudo ls"))

    def test_words_that_only_mention_a_program_are_not_blocked(self):
        for command in ("git commit -m 'no ssh or sudo here'", "echo ssh", "command -v ssh", "grep -n sudo notes.md",
                        "cat <<EOF > notes.md\nssh host\nEOF", "echo a # ssh h", "git status"):
            with self.subTest(command=command):
                self.assertAllowed("block_dangerous_command", bash(command))
        for command in ("uv run python train.py", "uv run --with pip python x.py", "uv pip list", "uv sync",
                        "python -c 'import pip'", "echo pip install x", "cat <<EOF\npip install x\nEOF"):
            with self.subTest(command=command):
                self.assertAllowed("check_pip_forbidden", bash(command))
        self.assertAllowed("check_sbatch_forbidden", bash("echo sbatch; srun hostname"), {"SLURM_JOB_ID": "7"})
        self.assertAllowed("check_sbatch_forbidden", bash("sbatch job.sh"), {"SLURM_JOB_ID": ""})

    def test_secret_files_named_through_globs_braces_or_quotes_are_blocked(self):
        for command in ("cat ~/.claude/.cred*", "cat .en[v]", "cat .{env,x}", "cat .e''nv", "head ~/.codex/au*.json",
                        "cat /runs/home/.codex/auth.json"):
            with self.subTest(command=command):
                self.assertBlocked("block_dangerous_command", bash(command))
        for command in ("ls *.json", "cat a*", "grep -r token src/", "python tokenizer.py --max-new-tokens 5"):
            with self.subTest(command=command):
                self.assertAllowed("block_dangerous_command", bash(command))

    def test_rm_is_refused_only_for_the_top_folders(self):
        # B-safety#7: the dangerous spellings were let through, cleaning below /scratch or /runs was refused.
        for command in ("rm -rf /", "rm -r -f /", "rm -rf -- /", "rm --recursive --force /", "rm -rf $HOME",
                        'rm -rf "${HOME}"', "rm -rf -- ~", "rm -fr ~/", "rm -rf /workspace/*", "rm -rf /workspace/..",
                        "rm -rf /runs", "cd /tmp && rm -rf /*", "mkfs.ext4 /dev/sda1"):
            with self.subTest(command=command):
                self.assertBlocked("block_dangerous_command", bash(command))
        for command in ("rm -rf /scratch/tmp1", "rm -rf /runs/scratch/build", "rm -rf ~/.cache/pip", "rm -rf build",
                        "rm -f /tmp/x", "rm -rf /workspace/outputs/old"):
            with self.subTest(command=command):
                self.assertAllowed("block_dangerous_command", bash(command))

    def test_file_tools_are_checked_by_every_path_argument(self):
        # B-safety#8: NotebookEdit's notebook_path, Grep's and Glob's path (and Grep's glob).
        for payload in ({"tool_name": "NotebookEdit", "tool_input": {"notebook_path": "/workspace/.env"}},
                        {"tool_name": "Grep", "tool_input": {"pattern": "x", "path": "/runs/home/.codex/auth.json",
                                                              "output_mode": "content"}},
                        {"tool_name": "Grep", "tool_input": {"pattern": "x", "path": "/workspace", "glob": ".env*"}},
                        {"tool_name": "Glob", "tool_input": {"pattern": "*", "path": "/home/sandbox/.ssh"}}):
            with self.subTest(payload=payload):
                self.assertBlocked("block_dangerous_command", payload)
        for payload in ({"tool_name": "Grep", "tool_input": {"pattern": "auth.json", "path": "/workspace/src"}},
                        {"tool_name": "Glob", "tool_input": {"pattern": "**/*.py", "path": "/workspace"}},
                        {"tool_name": "NotebookEdit", "tool_input": {"notebook_path": "/workspace/a.ipynb"}}):
            with self.subTest(payload=payload):
                self.assertAllowed("block_dangerous_command", payload)
        # Claude Code runs the guard before Grep and Glob as well.
        manifest = json.loads((ROOT / "agents/claude/hooks.manifest.json").read_text())
        settings = json.loads((ROOT / "agents/claude/settings.json").read_text())
        for tool in ("Read", "Grep", "Glob", "NotebookEdit", "Edit", "Write"):
            with self.subTest(tool=tool):
                for groups in ([g for g in manifest["hooks"] if g["event"] == "PreToolUse"],
                               settings["hooks"]["PreToolUse"]):
                    names = [json.dumps(g) for g in groups if tool in g["matcher"].split("|")]
                    self.assertTrue(any("block_dangerous_command.py" in n for n in names), tool)

    def test_unreadable_payloads_are_blocked_not_let_through(self):
        for payload in ("[1, 2]", '{"tool_input": "x"}', '{"tool_input": {"command": 5}}',
                        '{"tool_name": "Read", "tool_input": {"file_path": ["a"]}}'):
            with self.subTest(payload=payload):
                self.assertBlocked("block_dangerous_command", payload)
        for name in ("check_pip_forbidden", "check_sbatch_forbidden"):
            self.assertBlocked(name, '{"tool_input": "x"}', {"SLURM_JOB_ID": "7"})
        self.assertAllowed("block_dangerous_command", {"tool_input": {"command": None}})

    def test_a_heredoc_inside_command_substitution_does_not_hide_the_rest_of_the_line(self):
        # Inspection of B-safety#5: the apostrophe in the heredoc body was read as an open quote,
        # and the commands after the $( ) became one word. v1's regex had blocked this line.
        message = "git commit -m \"$(cat <<'EOF'\nFix the user's bug\nEOF\n)\""
        self.assertAllowed("block_dangerous_command", bash(message))
        self.assertAllowed("check_pip_forbidden", bash(message))
        line = message + " && pip install x && ssh h"
        self.assertBlocked("check_pip_forbidden", bash(line))
        self.assertBlocked("block_dangerous_command", bash(line))
        self.assertBlocked("check_sbatch_forbidden", bash(message + " && sbatch job.sh"), {"SLURM_JOB_ID": "7"})
        for command in ("x=$(cat <<-\"E O\"\n\tdon't\n\tE O\n); ssh h", "x=$(echo a # it's\n); sudo ls",
                        "echo $((1 << 2)) && ssh h"):
            with self.subTest(command=command):
                self.assertBlocked("block_dangerous_command", bash(command))

    def test_a_line_left_open_is_also_searched_as_plain_text(self):
        # When a quote or $( ) is never closed, the whole text is searched the v1 way as well.
        sys.path.insert(0, str(HOOKS))
        try:
            import shell_words
        finally:
            sys.path.remove(str(HOOKS))
        self.assertTrue(shell_words.unclosed("echo \"don't && pip install x"))
        self.assertFalse(shell_words.unclosed("echo \"$(cat <<'EOF'\nit's\nEOF\n)\" && ls"))
        self.assertBlocked("check_pip_forbidden", bash("echo \"oops\npip install x"))
        self.assertBlocked("check_pip_forbidden", bash("echo 'oops\npython -m pip install x"))
        self.assertBlocked("block_dangerous_command", bash("echo $(oops\nssh h"))
        self.assertBlocked("check_sbatch_forbidden", bash("echo `oops\nsbatch job.sh"), {"SLURM_JOB_ID": "7"})
        self.assertAllowed("check_pip_forbidden", bash("echo \"oops\nuv pip list"))

    def test_quoted_patterns_and_short_globs_are_not_taken_for_secret_files(self):
        # Inspection of B-safety#5: patterns the shell never expands were blocked.
        for command in ('grep -n "auth.*" src/app.py', "find . -name 'auth*'", "ls id*", "ls se*",
                        "rg -n 'cred.*' src", "find . -name '.env*' -prune"):
            with self.subTest(command=command):
                self.assertAllowed("block_dangerous_command", bash(command))
        for command in ("ls .b*", "cat auth*", "cat id_*", "cat sec*/x", "eval 'cat .cred*'", "cd ~/.ssh && cat id*",
                        "ls /home/sandbox/.ssh", "cat ~/.gemini/antigravity-cli/antigravity-oauth-token"):
            with self.subTest(command=command):
                self.assertBlocked("block_dangerous_command", bash(command))

    def test_grep_over_a_folder_that_holds_login_files_is_refused(self):
        # Inspection of B-safety#8: Grep from a folder above auth.json or .credentials.json.
        def grep(path, **extra):
            return {"tool_name": "Grep", "cwd": "/workspace",
                    "tool_input": dict({"pattern": "token", "path": path, "output_mode": "content"}, **extra)}
        for path in ("/runs/home/.codex", "/home/sandbox/.claude", "/home/sandbox", "/home/sandbox/.gemini", "/runs",
                     "/", "~", "/workspace/sub/.agent-runs", "/workspace/.agent-runs/x/home"):
            with self.subTest(path=path):
                self.assertBlocked("block_dangerous_command", grep(path))
        self.assertBlocked("block_dangerous_command", grep("/home/sandbox", glob="*.json"))
        self.assertBlocked("block_dangerous_command", grep("/home/sandbox", glob="!*.py"))
        self.assertBlocked("block_dangerous_command", {"tool_name": "Grep", "cwd": "/home/sandbox",
                                                       "tool_input": {"pattern": "token"}})
        self.assertBlocked("block_dangerous_command", {"tool_name": "grep_search", "tool_input": {
            "file_path": "/home/sandbox/.codex"}})  # agy's search, as worker_hook passes it
        for payload in (grep("/workspace"), grep("/workspace/src"), grep("/home/sandbox/.claude/skills"),
                        grep("/runs/artifacts"), grep("/home/sandbox", glob="*.py"), grep("/runs", glob="*.{py,md}"),
                        {"tool_name": "Glob", "tool_input": {"pattern": "**/*.md", "path": "/runs"}},
                        {"tool_name": "Grep", "cwd": "/workspace", "tool_input": {"pattern": "token"}}):
            with self.subTest(payload=payload):
                self.assertAllowed("block_dangerous_command", payload)

    def test_antigravity_refuses_a_call_when_its_guard_crashes(self):
        with tempfile.TemporaryDirectory() as temp:
            copy = Path(temp) / "hooks"
            shutil.copytree(HOOKS, copy, ignore=shutil.ignore_patterns("__pycache__"))
            (copy / "crashes.py").write_text("raise RuntimeError('broken guard')\n")
            call = {"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}
            result = subprocess.run([sys.executable, str(copy / "worker_hook.py"), "--antigravity", "PreToolUse",
                                     str(copy / "crashes.py")], input=json.dumps(call), capture_output=True, text=True,
                                    env=dict(os.environ, AGENTRUN_ROLE="worker"), timeout=10)
            answer = json.loads(result.stdout)
            self.assertEqual(answer["decision"], "deny")
            self.assertIn("broken guard", answer["reason"])
            # A guard that passes still allows, and a crash after the call (PostToolUse) changes nothing.
            result = subprocess.run([sys.executable, str(copy / "worker_hook.py"), "--antigravity", "PreToolUse",
                                     str(copy / "block_dangerous_command.py")], input=json.dumps(call),
                                    capture_output=True, text=True, env=dict(os.environ, AGENTRUN_ROLE="worker"),
                                    timeout=10)
            self.assertEqual(json.loads(result.stdout), {"decision": "allow"})
            result = subprocess.run([sys.executable, str(copy / "worker_hook.py"), "--antigravity", "PostToolUse",
                                     str(copy / "crashes.py")], input=json.dumps(call), capture_output=True, text=True,
                                    env=dict(os.environ, AGENTRUN_ROLE="worker"), timeout=10)
            self.assertEqual(json.loads(result.stdout), {})


class WorktreeHookTests(unittest.TestCase):
    """B-safety#9: the worktree hook that could never succeed is no longer registered."""

    def test_no_agent_runs_the_worktree_hook_and_old_settings_naming_it_still_work(self):
        for path in ("agents/claude/hooks.manifest.json", "agents/codex/hooks.manifest.json",
                     "agents/antigravity/hooks.manifest.json", "agents/claude/settings.json",
                     "agents/codex/requirements.toml", "agents/antigravity/hooks.json"):
            text = (ROOT / path).read_text()
            if path.endswith("manifest.json"):
                manifest = json.loads(text)
                self.assertNotIn("git_worktree_auto_create.py",
                                 [e["script"] for g in manifest["hooks"] for e in g["entries"]], path)
                self.assertIn("git_worktree_auto_create.py", manifest["ignored"], path)
                self.assertIn("shell_words.py", manifest["ignored"], path)
            else:
                self.assertNotIn("git_worktree_auto_create", text, path)
        # A resumed run's saved settings may still name it: it reads its input and does nothing.
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            result = subprocess.run([sys.executable, str(HOOKS / "git_worktree_auto_create.py")],
                                    input=json.dumps(bash("git checkout -b feature/x")), cwd=repo,
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
            self.assertFalse((repo.parent / "feature").exists())
        for helper in ("shell_words.py", "git_worktree_auto_create.py"):
            self.assertTrue(os.access(HOOKS / helper, os.X_OK), helper)  # `agentrun doctor` checks every file there

    def test_generated_hook_files_match_the_manifests(self):
        # What `agentrun sync-AGENT` renders with jq, written out in Python (jq may be missing here).
        claude = json.loads((ROOT / "agents/claude/hooks.manifest.json").read_text())
        expected = {}
        for event in sorted({g["event"] for g in claude["hooks"]}):
            expected[event] = [{"matcher": g["matcher"], "hooks": [
                dict({"type": "command", "command": "~/.claude/hooks/" + e["script"]}, **({"if": e["if"]} if e.get("if") else {}))
                for e in g["entries"]]} for g in claude["hooks"] if g["event"] == event]
        self.assertEqual(json.loads((ROOT / "agents/claude/settings.json").read_text())["hooks"], expected)
        prefix = "/home/sandbox/ai-agent-config/common/hooks/"
        codex = json.loads((ROOT / "agents/codex/hooks.manifest.json").read_text())
        toml = f'[features]\nhooks = true\n\n[hooks]\nmanaged_dir = "{prefix[:-1]}"\n\n'
        for g in codex["hooks"]:
            toml += f"[[hooks.{g['event']}]]\n" + (f'matcher = "{g["matcher"]}"\n' if g.get("matcher") else "") + "\n"
            for e in g["entries"]:
                toml += (f"[[hooks.{g['event']}.hooks]]\ntype = \"command\"\n"
                         f"command = {json.dumps(prefix + 'worker_hook.py ' + prefix + e['script'])}\ntimeout = 30\n\n")
        self.assertEqual((ROOT / "agents/codex/requirements.toml").read_text(), toml)
        agy = json.loads((ROOT / "agents/antigravity/hooks.manifest.json").read_text())
        rendered = {}
        for event in sorted({g["event"] for g in agy["hooks"]}):
            def handler(e):
                return {"type": "command", "command": f"{prefix}worker_hook.py --antigravity {event} {prefix}{e['script']}",
                        "timeout": 30}
            groups = [g for g in agy["hooks"] if g["event"] == event]
            rendered[event] = ([{"matcher": g.get("matcher") or "", "hooks": [handler(e) for e in g["entries"]]}
                                for g in groups] if event in ("PreToolUse", "PostToolUse")
                               else [handler(e) for g in groups for e in g["entries"]])
        self.assertEqual(json.loads((ROOT / "agents/antigravity/hooks.json").read_text()), {"agentrun": rendered})


class FileChangeTests(unittest.TestCase):
    """B-safety#3, #4: agentrun's own files and large files in the file-change record."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="g4 file changes ")
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name) / "repo"
        self.workspace.mkdir()
        for args in (["init", "-q"], ["config", "user.email", "t@example.invalid"], ["config", "user.name", "t"]):
            subprocess.run(["git", "-C", str(self.workspace), *args], check=True)
        (self.workspace / "train.py").write_text("a = 1\n")
        subprocess.run(["git", "-C", str(self.workspace), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.workspace), "commit", "-qm", "base"], check=True)

    def record(self, run):
        result = hook("record_file_changes", bash("ls"), {"AGENTRUN_DIR": str(run),
                                                        "AGENTRUN_WORKSPACE": str(self.workspace)}, timeout=60)
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        log = run / "live/events.jsonl"
        lines = log.read_text().splitlines() if log.exists() else []
        log.unlink(missing_ok=True)
        events = [json.loads(line) for line in lines]
        self.assertFalse([e for e in events if e["event"] != "file_change"], events)
        return {e["file"]: {k: v for k, v in e.items() if k not in ("ts", "event", "file")} for e in events}

    def stored_files(self, run):
        files = run / "scratch/.file-changes/files"
        return sorted(p.name for p in files.iterdir()) if files.is_dir() else []

    def test_runs_folder_and_lock_in_an_unignored_repository_are_not_recorded(self):
        # The scenario: .agent-runs is not in .gitignore, and the run's home holds login files.
        run = self.workspace / ".agent-runs/20261201-assist"
        (run / "home/.claude").mkdir(parents=True)
        (run / "home/.claude/.credentials.json").write_text('{"token": "secret"}')
        (run / "home/.codex").mkdir(parents=True)
        (run / "home/.codex/auth.json").write_text('{"token": "secret"}')
        (self.workspace / ".agentrun.lock").touch()
        (self.workspace / "train.py").write_text("a = 2\n")
        self.assertEqual(self.record(run), {"train.py": {"added": 1, "removed": 1}})
        for _ in range(3):  # no copies of copies on later calls
            self.assertEqual(self.record(run), {})
        self.assertEqual(len(self.stored_files(run)), 1)  # train.py only
        for copy in (run / "scratch/.file-changes/files").iterdir():
            self.assertNotIn(b"secret", copy.read_bytes())
        index = json.loads((run / "scratch/.file-changes/index.json").read_text())
        self.assertEqual(list(index), ["train.py"])

    def test_an_index_from_before_forgets_the_runs_folder_and_its_copies(self):
        run = Path(self.temp.name) / "runs"
        store = run / "scratch/.file-changes"
        (store / "files").mkdir(parents=True)
        import hashlib
        old = ".agent-runs/x/home/.codex/auth.json"
        (store / "files" / hashlib.sha256(old.encode()).hexdigest()).write_text("secret")
        (store / "index.json").write_text(json.dumps({old: "copy"}))
        self.assertEqual(self.record(run), {})
        self.assertEqual(json.loads((store / "index.json").read_text()), {})
        self.assertEqual(self.stored_files(run), [])

    def test_large_files_are_not_read_or_copied(self):
        run = Path(self.temp.name) / "runs"
        big = self.workspace / "checkpoint.bin"
        with big.open("wb") as stream:
            stream.truncate(3 * 1024 * 1024)
        big.chmod(0)  # reading it would fail: the hook must not try
        self.assertEqual(self.record(run), {"checkpoint.bin": {"binary": True, "created": True}})
        self.assertEqual(self.stored_files(run), [])
        self.assertEqual(self.record(run), {})  # unchanged: size and time are the same
        big.chmod(stat.S_IRUSR | stat.S_IWUSR)
        with big.open("ab") as stream:
            stream.write(b"more")
        big.chmod(0)
        self.assertEqual(self.record(run), {"checkpoint.bin": {"binary": True}})
        big.chmod(stat.S_IRUSR | stat.S_IWUSR)
        big.unlink()
        self.assertEqual(self.record(run), {"checkpoint.bin": {"binary": True, "deleted": True}})
        self.assertEqual(self.record(run), {})
        self.assertEqual(self.stored_files(run), [])

    def test_runs_folder_below_the_repository_root_is_not_recorded(self):
        # Inspection of B-safety#3: a run started from sub/ keeps its homes in sub/.agent-runs.
        run = Path(self.temp.name) / "runs"
        nested = self.workspace / "sub/.agent-runs/y/home/.codex"
        nested.mkdir(parents=True)
        (nested / "auth.json").write_text('{"token": "secret"}')
        (self.workspace / "sub/.agentrun.lock").touch()
        (self.workspace / "train.py").write_text("a = 3\n")
        self.assertEqual(self.record(run), {"train.py": {"added": 1, "removed": 1}})
        self.assertEqual(len(self.stored_files(run)), 1)
        index = json.loads((run / "scratch/.file-changes/index.json").read_text())
        self.assertEqual(list(index), ["train.py"])

    def test_parallel_calls_never_rename_each_others_index(self):
        # Inspection of B-safety#4: one fixed index.json.tmp let two PostToolUse hooks collide.
        run = Path(self.temp.name) / "runs"
        for number in range(30):
            (self.workspace / f"f{number}.txt").write_text("x\n" * number)
        env = dict(os.environ, AGENTRUN_DIR=str(run), AGENTRUN_WORKSPACE=str(self.workspace))
        processes = [subprocess.Popen([sys.executable, str(HOOKS / "record_file_changes.py")], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env) for _ in range(8)]
        for process in processes:
            process.communicate(b"{}", timeout=60)
            self.assertEqual(process.returncode, 0)
        events = [json.loads(line) for line in (run / "live/events.jsonl").read_text().splitlines()]
        self.assertFalse([e for e in events if e["event"] != "file_change"], events)
        store = run / "scratch/.file-changes"
        self.assertIsInstance(json.loads((store / "index.json").read_text()), dict)
        self.assertEqual([p.name for p in store.iterdir() if p.name.endswith(".tmp")], [])

    def test_files_changed_before_the_run_started_are_the_reference_not_edits(self):
        run = Path(self.temp.name) / "runs"
        run.mkdir()
        before = time.time() - 600
        data = self.workspace / "data.csv"
        data.write_text("x\n")
        (self.workspace / "train.py").write_text("a = 3\n")
        for path in (data, self.workspace / "train.py"):
            os.utime(path, (before, before))
        (run / "launch.json").write_text("{}")  # the run is set up after those changes
        (self.workspace / "new.py").write_text("print(1)\n")  # the agent's first command
        self.assertEqual(self.record(run), {"new.py": {"added": 1, "removed": 0, "created": True}})
        data.write_text("x\ny\n")
        self.assertEqual(self.record(run), {"data.csv": {"added": 1, "removed": 0}})  # against the old content
        # Without launch.json (older runs, other callers) the first call compares with HEAD as before.
        other = Path(self.temp.name) / "other"
        self.assertEqual(self.record(other)["train.py"], {"added": 1, "removed": 1})


class BrokerTests(unittest.TestCase):
    """B-safety#10: a request the OS cannot run gets an answer and a log line."""

    def setUp(self):
        import gh_broker
        self.broker = gh_broker
        self.temp = tempfile.TemporaryDirectory(prefix="g4-broker-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        gh = root / "gh"
        gh.write_text("#!/bin/sh\necho ran\n")
        gh.chmod(0o755)
        self.socket = root / "gh.sock"
        self.log = (root / "broker.log").open("w+")
        self.addCleanup(self.log.close)
        env = dict(os.environ, GH_TOKEN="FAKE_TOKEN_FOR_TEST", GH_BROKER_REPOS="owner/repo,owner/other",
                   GH_BROKER_GH_BIN=str(gh))
        self.proc = subprocess.Popen([sys.executable, str(ROOT / "runtime/gh-broker/gh_broker.py"), str(self.socket)],
                                     env=env, stdout=subprocess.DEVNULL, stderr=self.log)
        self.addCleanup(lambda: (self.proc.terminate(), self.proc.wait(timeout=5)))
        deadline = time.monotonic() + 5
        while not self.socket.exists():
            self.assertIsNone(self.proc.poll())
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

    def request(self, argv, repo="owner/repo"):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(5)
            sock.connect(str(self.socket))
            sock.sendall(json.dumps({"argv": argv, "repo": repo, "stdin": ""}).encode())
            sock.shutdown(socket.SHUT_WR)
            data = bytearray()
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data.extend(chunk)
        self.assertTrue(data, "the broker sent no answer")
        response = json.loads(data)
        return response["code"], base64.b64decode(response["stderr"]).decode()

    def test_nul_and_control_characters_are_refused_with_an_answer(self):
        # The scenario: a NUL in --title used to end the handler without any answer.
        for argv in (["issue", "create", "--title", "a\u0000b", "--body-file", "-"],
                     ["issue", "create", "--title", "a\u001b[2Jb", "--body-file", "-"],
                     ["issue", "view", "1\u0000"]):
            with self.subTest(argv=argv):
                code, err = self.request(argv)
                self.assertEqual(code, 1)
                self.assertIn("control characters", err)
        code, err = self.request(["issue", "list"], repo="owner/repo\n")
        self.assertEqual(code, 1)
        code, err = self.request(["issue", "list"])
        self.assertEqual(code, 0, err)
        self.log.flush()
        log = Path(self.log.name).read_text()
        self.assertNotIn("Traceback", log)
        self.assertGreaterEqual(log.count("denied gh"), 4)

    def test_a_refused_title_or_comment_never_reaches_the_log(self):
        # Inspection of B-safety#10: the reason quoted the first 40 characters of the value.
        rules = self.broker.load_allowlist()
        reason = self.broker.check_argv(["issue", "create", "--title", "private title text here\u0000"], rules)
        self.assertIn("control characters", reason)
        self.assertNotIn("private", reason)
        code, err = self.request(["issue", "create", "--title", "private title\u0000", "--body-file", "-"])
        self.assertEqual(code, 1)
        self.log.flush()
        log = Path(self.log.name).read_text()
        self.assertNotIn("private", log)
        self.assertNotIn("\u0000", log)
        line = self.broker.loggable(["issue", "view", "1\u0000\n2"])
        self.assertNotIn("\n", line)
        self.assertIn("\\x00", line)

    def test_values_with_a_trailing_newline_are_not_accepted(self):
        rules = self.broker.load_allowlist()
        self.assertIsNotNone(self.broker.check_repo("owner/repo\n"))
        self.assertIsNotNone(self.broker.check_flag_value("--head", "main\n"))
        self.assertIsNotNone(self.broker.check_flag_value("--limit", "\u0661"))  # a digit, but not 0-9
        self.assertIsNotNone(self.broker.check_argv(["issue", "view", "12\n"], rules))
        self.assertIsNone(self.broker.check_argv(["issue", "view", "12"], rules))

    def test_run_gh_answers_when_the_os_cannot_start_the_command(self):
        out, err, code = self.broker.run_gh(["issue", "list"], b"", "owner/re\u0000po")
        self.assertEqual((out, code), (b"", 1))
        self.assertIn(b"could not run gh", err)


class ExtensionTests(unittest.TestCase):
    """B-safety#11: PATH entries go into a shell line; one name is one mount point."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="g4 extensions ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "home").mkdir()
        self.env = dict(os.environ, HOME=str(self.root / "home"))
        self.env.pop("AGENTRUN_EXTENSIONS_FILE", None)

    def cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "runtime/agentrun/extensions.py"), *map(str, args)],
                              cwd=self.root, env=self.env, capture_output=True, text=True, timeout=10)

    def make(self, folder, name, paths=("bin",)):
        folder = self.root / folder
        for path in paths:
            (folder / path).mkdir(parents=True, exist_ok=True)
        (folder / "bin").mkdir(parents=True, exist_ok=True)
        (folder / "agentrun-extension.json").write_text(json.dumps({"name": name, "path": list(paths)}))
        return folder

    def test_path_entries_that_would_change_the_start_line_are_refused(self):
        for bad in ('bin";touch /runs/x;"', "bin:/usr/evil", "bin dir", "bin$(id)"):
            with self.subTest(path=bad):
                folder = self.make("ext-" + str(abs(hash(bad))), "tool", ("bin", bad))
                result = self.cli("add", folder)
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn("path", result.stderr)
        self.assertEqual(self.cli("add", self.make("good", "tool", ("bin", "tools/x-1.2"))).returncode, 0)

    def test_two_extensions_renamed_to_one_name_use_only_the_first(self):
        first, second = self.make("first", "alpha"), self.make("second", "beta")
        for folder in (first, second):
            self.assertEqual(self.cli("add", folder).returncode, 0)
        manifest = json.loads((second / "agentrun-extension.json").read_text())
        (second / "agentrun-extension.json").write_text(json.dumps(dict(manifest, name="alpha")))  # renamed later
        result = self.cli("binds", "-")
        self.assertEqual(result.stdout.splitlines(), [f"{first}:/opt/agentrun-extensions/alpha:ro"])
        run = self.root / "run"
        run.mkdir()
        self.assertEqual(self.cli("apply", run, "codex", ROOT).returncode, 0)
        self.assertIn("2 つ登録されている", self.cli("apply", run, "codex", ROOT).stderr)
        self.assertEqual([e["name"] for e in json.loads((run / "extensions.json").read_text())["extensions"]], ["alpha"])

    def test_a_run_record_is_checked_again_before_the_launch_line_is_built(self):
        run = self.root / "run"
        run.mkdir()
        good = {"name": "good", "source": str(self.root / "good"), "path": ["bin"], "env": {"A": "1"},
                "env_batch": {}, "env_interactive": {}}
        bad = [dict(good, name="evil", path=['bin";touch /runs/x;"']), dict(good, name="evil2", source="/x:/y"),
               dict(good, name="Bad Name"), dict(good, name="evil3", env={"PATH": "/x"}), "not an object",
               dict(good, source=str(self.root / "other"))]  # the same name again
        (run / "extensions.json").write_text(json.dumps({"extensions": [good, *bad]}))
        result = self.cli("launch", run, "batch")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["path\t/opt/agentrun-extensions/good/bin",
                                                      f"bind\t{self.root / 'good'}:/opt/agentrun-extensions/good:ro",
                                                      "env\tA=1"])
        self.assertEqual(len(result.stderr.splitlines()), len(bad), result.stderr)
        (run / "extensions.json").write_text("{broken")
        result = self.cli("launch", run, "batch")
        self.assertEqual((result.returncode, result.stdout), (0, "path\t\n"))


if __name__ == "__main__":
    unittest.main()
