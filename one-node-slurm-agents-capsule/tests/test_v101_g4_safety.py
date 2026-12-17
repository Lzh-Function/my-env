"""v1.0.1 G4-safety: the guard hooks and the file-change recorder.

Each test names the review finding it covers (B-safety#N). The guards must refuse everything
v1.0.0 refused (its regular expressions are copied below and replayed over a corpus), and also
the commands that slipped past them. Nothing here needs Slurm, Apptainer, jq or network access.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / "common/hooks"


def hook(name, payload, env=None, timeout=30):
    data = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.run([sys.executable, str(HOOKS / f"{name}.py")], input=data, capture_output=True, text=True,
                          env=dict(os.environ, **(env or {})), timeout=timeout)


def bash(command):
    return {"tool_name": "Bash", "tool_input": {"command": command}}


SLURM = {"SLURM_JOB_ID": "7"}

# v1.0.0's checks, as they were (common/hooks/*.py at v1.0.0).
V1_SECRET_PATH_RE = re.compile(
    r"(\.ssh/|\bid_rsa\b|\bid_ed25519\b|\bauth\.json\b|\.credentials\.json\b"
    r"|(^|[\s/'\"=:])\.env(\.[\w.-]+)?($|[\s/'\";|&)])"
    r"|(^|[\s/'\"=:])secrets/|\.bashrc\b|\.workspace_rc\b)",
    re.IGNORECASE,
)
V1_DESTROY_RE = re.compile(
    r"rm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+[/~]"
    r"|rm\s+-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*\s+[/~]"
    r"|\bmkfs\b"
)
V1_FORBIDDEN_CMD_RE = re.compile(r"(^|[|;&]\s*)\s*(ssh|sudo)\s")
V1_DIRECT_PIP_RE = re.compile(r"(^|[|;&]\s*)pip[0-9.]*\s", re.IGNORECASE)
V1_UV_PIP_MUTATE_RE = re.compile(r"(^|[|;&]\s*)uv\s+pip\s+(?!list\b|show\b|freeze\b|check\b)", re.IGNORECASE)
V1_SUBMIT_RE = re.compile(r"(^|[|;&]\s*)(sbatch|salloc)\b")

# Commands v1.0.0 refused, among them the ones the local-backend rewrite let through (the
# conversation store under ~/.claude/projects, ~/.codex/sessions, /workspace/.git ...).
V1_REFUSED = (
    "rm -rf ~/.claude/projects", "rm -rf /home/sandbox/.claude/projects/x", "rm -rf ~/.codex/sessions",
    "rm -rf ~/.gemini", "rm -rf /workspace/.git", "rm -rf /workspace/src", "rm -fr /runs/scratch/build",
    "rm -rf /scratch/tmp1", "rm -rf ~/.cache/pip", "cd /tmp && rm -rf /*", "rm -rfv /workspace",
    "echo x; rm -rf /runs/live", "mkfs.ext4 /dev/sda1", "/sbin/mkfs -t ext4 /dev/sdb",
    "ssh host ls", "ls; sudo ls", "a && ssh b", "x | sudo tee /etc/hosts", "echo 'a; ssh b'", 'echo "x | sudo y"',
    "cat ~/.ssh/id_rsa", "cat ~/.codex/auth.json", "cat ~/.claude/.credentials.json", "cat .env",
    "cat /workspace/.env.local", "ls secrets/", "cat ~/.bashrc", "echo hi > .workspace_rc", "grep x id_ed25519",
)
V1_PIP_REFUSED = ("pip install x", "cd a && pip install x", "a | pip3 install y", "uv pip install x",
                  "ls; uv pip sync r.txt", "pip3.12 list ")
V1_SUBMIT_REFUSED = ("sbatch x.sh", "a; sbatch x.sh", "salloc -N1", "x | sbatch", "a && salloc")


class GuardTestCase(unittest.TestCase):
    def assertBlocked(self, name, payload, env=None):
        result = hook(name, payload, env)
        self.assertEqual(result.returncode, 2, f"{payload!r}: {result.stdout}{result.stderr}")
        self.assertEqual(json.loads(result.stdout.splitlines()[0])["decision"], "block")

    def assertAllowed(self, name, payload, env=None):
        result = hook(name, payload, env)
        self.assertEqual((result.returncode, result.stdout), (0, ""), f"{payload!r}: {result.stderr}")


class NothingV1RefusedIsLetThroughTests(GuardTestCase):
    """The rewrite of the guards only adds: every command v1.0.0 refused is still refused."""

    def test_the_corpus_is_what_v1_refused(self):
        for command in V1_REFUSED:
            with self.subTest(command=command):
                self.assertTrue(V1_SECRET_PATH_RE.search(command) or V1_DESTROY_RE.search(command)
                                or V1_FORBIDDEN_CMD_RE.search(command))
        for command in V1_PIP_REFUSED:
            self.assertTrue(V1_DIRECT_PIP_RE.search(command) or V1_UV_PIP_MUTATE_RE.search(command), command)
        for command in V1_SUBMIT_REFUSED:
            self.assertTrue(V1_SUBMIT_RE.search(command), command)

    def test_every_command_v1_refused_is_still_refused(self):
        for command in V1_REFUSED:
            with self.subTest(command=command):
                self.assertBlocked("block_dangerous_command", bash(command))
        for command in V1_PIP_REFUSED:
            with self.subTest(command=command):
                self.assertBlocked("check_pip_forbidden", bash(command))
        for command in V1_SUBMIT_REFUSED:
            with self.subTest(command=command):
                self.assertBlocked("check_sbatch_forbidden", bash(command), SLURM)

    def test_file_tools_and_patches_are_checked_as_before(self):
        for payload in ({"tool_name": "Read", "tool_input": {"file_path": "/home/sandbox/.codex/auth.json"}},
                        {"tool_name": "Write", "tool_input": {"file_path": "/workspace/.env", "content": "x"}},
                        {"tool_name": "apply_patch", "tool_input": {
                            "command": "*** Begin Patch\n*** Add File: secrets/x\n+a\n*** End Patch"}}):
            with self.subTest(payload=payload):
                self.assertBlocked("block_dangerous_command", payload)
        self.assertAllowed("block_dangerous_command", {"tool_name": "apply_patch", "tool_input": {
            "command": "*** Begin Patch\n*** Update File: src/a.py\n+ssh host\n+rm -rf /\n*** End Patch"}})
        # Not JSON: the raw text is checked, as in v1.0.0.
        self.assertBlocked("block_dangerous_command", "sudo ls")
        self.assertBlocked("check_pip_forbidden", "pip install x")
        self.assertBlocked("check_sbatch_forbidden", "sbatch x", SLURM)

    def test_sbatch_outside_an_allocation_is_still_allowed(self):
        self.assertAllowed("check_sbatch_forbidden", bash("echo a\nsbatch job.sh"), {"SLURM_JOB_ID": ""})


class SlipThroughTests(GuardTestCase):
    """B-safety#5: commands on later lines, behind prefixes or $( ), and secrets named by globs."""

    def test_the_scenario_commands_are_refused(self):
        # Each of these was let through by v1.0.0.
        for command in ("cd /workspace\nssh host ls", "echo a\nssh host ls", "timeout 5 ssh host", "/usr/bin/ssh h x",
                        "$(ssh h x)", 'echo "$(sudo ls)"', "x=`sudo id`", "env FOO=1 nice -n 5 nohup ssh h",
                        "bash -lc 'sudo ls'", "if true; then\n  ssh h\nfi", "bash <<'EOF'\nssh h\nEOF",
                        "diff <(ssh h cat f) f", "ls | xargs -n1 ssh", "(ssh h)"):
            with self.subTest(command=command):
                self.assertFalse(V1_FORBIDDEN_CMD_RE.search(command))
                self.assertBlocked("block_dangerous_command", bash(command))
        for command in ("cd /workspace\npip install foo", "python -m pip install x", "uv run pip install x",
                        "uv run python -m pip install x", "uv run -m pip install x", "python3 -W ignore -m pip list",
                        "timeout 60 /usr/local/bin/pip3 install x", "echo ok\nuv pip install x",
                        "uv run -w x pip install requests"):
            with self.subTest(command=command):
                self.assertFalse(V1_DIRECT_PIP_RE.search(command) or V1_UV_PIP_MUTATE_RE.search(command))
                self.assertBlocked("check_pip_forbidden", bash(command))
        for command in ("echo a\nsbatch x.sh", "job=$(sbatch --parsable x.sh)", "timeout 5 /usr/bin/salloc -N1"):
            with self.subTest(command=command):
                self.assertFalse(V1_SUBMIT_RE.search(command))
                self.assertBlocked("check_sbatch_forbidden", bash(command), SLURM)
        for command in ("cat ~/.claude/.cred*", "cat .en[v]", "cat .{env,x}", "cat .e''nv", "head ~/.codex/au*.json",
                        "cd ~/.ssh && cat id*", "ls /home/sandbox/.ssh", "eval 'cat .cred*'"):
            with self.subTest(command=command):
                self.assertFalse(V1_SECRET_PATH_RE.search(command))
                self.assertBlocked("block_dangerous_command", bash(command))

    def test_a_word_with_an_ssh_element_is_refused_even_quoted_or_as_a_search_term(self):
        # v1.0.0 needed ".ssh/"; v1.0.1 refuses any word whose path element is ".ssh" (documented in compat_notes).
        for command in ('grep -rn ".ssh" docs/', "git log -S .ssh", "cd .ssh", "ls '.ssh'"):
            with self.subTest(command=command):
                self.assertFalse(V1_SECRET_PATH_RE.search(command))
                self.assertBlocked("block_dangerous_command", bash(command))
        for command in ("cat notes.sshrc", "grep -n ssh_config docs/", "ls foo.ssh"):
            with self.subTest(command=command):
                self.assertAllowed("block_dangerous_command", bash(command))

    def test_rm_spellings_v1_missed_are_refused(self):
        for command in ("rm -r -f /", "rm -rf -- /", "rm --recursive --force /", "rm -rf $HOME", 'rm -rf "${HOME}"',
                        'rm -rf "/workspace"', "rm -r /workspace", "rm -r ~", "rm -R /runs/*", "rm -Rf /", "/bin/rm -r -f ~/.claude",
                        "rm -rf '/home/sandbox/.codex/sessions'"):
            with self.subTest(command=command):
                self.assertFalse(V1_DESTROY_RE.search(command))
                self.assertBlocked("block_dangerous_command", bash(command))
        for command in ("rm -rf build", "rm -f /tmp/x", "rm -r outputs/old", "rm -rf ./cache", "rm x.txt"):
            with self.subTest(command=command):
                self.assertAllowed("block_dangerous_command", bash(command))

    def test_a_command_list_from_codex_is_checked(self):
        for name, command, env in (("block_dangerous_command", ["bash", "-lc", "echo a\nssh h"], None),
                                   ("check_pip_forbidden", ["bash", "-lc", "echo a\npip install x"], None),
                                   ("check_sbatch_forbidden", ["bash", "-lc", "echo a\nsbatch x"], SLURM)):
            with self.subTest(name=name):
                self.assertBlocked(name, {"tool_name": "Bash", "tool_input": {"command": command}}, env)

    def test_words_that_only_mention_a_program_are_not_blocked(self):
        for command in ("git commit -m 'no ssh or sudo here'", "echo ssh", "command -v ssh", "grep -n sudo notes.md",
                        "cat <<EOF > notes.md\nssh host\nEOF", "echo a # ssh h", "git status", "ls ~/.claude/projects",
                        "git commit -m \"$(cat <<'EOF'\nFix the user's bug\nEOF\n)\""):
            with self.subTest(command=command):
                self.assertAllowed("block_dangerous_command", bash(command))
        for command in ("uv run python train.py", "uv run --with pip python x.py", "uv pip list", "uv sync",
                        "python -c 'import pip'", "echo pip install x", "cat <<EOF\npip install x\nEOF"):
            with self.subTest(command=command):
                self.assertAllowed("check_pip_forbidden", bash(command))
        self.assertAllowed("check_sbatch_forbidden", bash("echo sbatch; srun hostname"), SLURM)
        for command in ("ls *.json", "cat a*", "grep -r token src/", "python tokenizer.py --max-new-tokens 5",
                        'grep -n "auth.*" src/app.py', "find . -name 'auth*'", "ls id*", "ls se*"):
            with self.subTest(command=command):
                self.assertAllowed("block_dangerous_command", bash(command))

    def test_a_heredoc_inside_command_substitution_does_not_hide_the_rest_of_the_line(self):
        message = "git commit -m \"$(cat <<'EOF'\nFix the user's bug\nEOF\n)\""
        self.assertBlocked("check_pip_forbidden", bash(message + " && pip install x"))
        self.assertBlocked("block_dangerous_command", bash(message + " && ssh h"))
        self.assertBlocked("check_sbatch_forbidden", bash(message + " && sbatch job.sh"), SLURM)

    def test_a_line_left_open_is_also_searched_as_plain_text(self):
        sys.path.insert(0, str(HOOKS))
        cache, sys.dont_write_bytecode = sys.dont_write_bytecode, True
        try:
            import shell_words
        finally:
            sys.path.remove(str(HOOKS))
            sys.dont_write_bytecode = cache
        self.assertTrue(shell_words.unclosed("echo \"don't && pip install x"))
        self.assertFalse(shell_words.unclosed("echo \"$(cat <<'EOF'\nit's\nEOF\n)\" && ls"))
        self.assertBlocked("check_pip_forbidden", bash("echo \"oops\npip install x"))
        self.assertBlocked("check_pip_forbidden", bash("echo 'oops\npython -m pip install x"))
        self.assertBlocked("block_dangerous_command", bash("echo $(oops\nssh h"))
        self.assertBlocked("check_sbatch_forbidden", bash("echo `oops\nsbatch job.sh"), SLURM)
        self.assertAllowed("check_pip_forbidden", bash("echo \"oops\nuv pip list"))

    def test_the_guards_leave_no_bytecode_beside_the_hooks(self):
        with tempfile.TemporaryDirectory() as temp:
            copy = Path(temp) / "hooks"
            copy.mkdir()
            for each in ("block_dangerous_command.py", "check_pip_forbidden.py", "check_sbatch_forbidden.py",
                         "shell_words.py"):
                (copy / each).write_bytes((HOOKS / each).read_bytes())
            for each in ("block_dangerous_command.py", "check_pip_forbidden.py", "check_sbatch_forbidden.py"):
                result = subprocess.run([sys.executable, str(copy / each)], input=json.dumps(bash("ls")),
                                        capture_output=True, text=True, env=dict(os.environ, **SLURM), timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((copy / "__pycache__").exists())


class ManifestTests(unittest.TestCase):
    """shell_words.py is a helper: every manifest ignores it, and the generated files match the manifests."""

    def test_the_helper_is_ignored_and_executable(self):
        for agent in ("claude", "codex", "antigravity"):
            manifest = json.loads((ROOT / f"agents/{agent}/hooks.manifest.json").read_text())
            self.assertIn("shell_words.py", manifest["ignored"], agent)
            self.assertNotIn("shell_words.py", [e["script"] for g in manifest["hooks"] for e in g["entries"]])
        self.assertTrue(os.access(HOOKS / "shell_words.py", os.X_OK))  # `agentrun doctor` checks every file there

    def test_generated_hook_files_match_the_manifests(self):
        # What `agentrun sync-AGENT` renders with jq, written out in Python.
        claude = json.loads((ROOT / "agents/claude/hooks.manifest.json").read_text())
        expected = {}
        for event in sorted({g["event"] for g in claude["hooks"]}):
            expected[event] = [{"matcher": g["matcher"], "hooks": [
                dict({"type": "command", "command": "~/.claude/hooks/" + e["script"]},
                     **{key: e[key] for key in ("if", "asyncRewake", "timeout") if key in e})
                for e in g["entries"]]} for g in claude["hooks"] if g["event"] == event]
        self.assertEqual(json.loads((ROOT / "agents/claude/settings.json").read_text())["hooks"], expected)
        prefix = "/home/sandbox/ai-agent-config/common/hooks/"
        codex = json.loads((ROOT / "agents/codex/hooks.manifest.json").read_text())
        toml = f'[features]\nhooks = true\n\n[hooks]\nmanaged_dir = "{prefix[:-1]}"\n\n'
        for g in codex["hooks"]:
            toml += f"[[hooks.{g['event']}]]\n" + (f'matcher = "{g["matcher"]}"\n' if g.get("matcher") else "") + "\n"
            for e in g["entries"]:
                toml += (f"[[hooks.{g['event']}.hooks]]\ntype = \"command\"\n"
                         f"command = {json.dumps(prefix + 'worker_hook.py ' + prefix + e['script'])}\n"
                         f"timeout = {3 if g['event'] == 'Interrupt' else 30}\n\n")
        self.assertEqual((ROOT / "agents/codex/requirements.toml").read_text(), toml)
        agy = json.loads((ROOT / "agents/antigravity/hooks.manifest.json").read_text())
        rendered = {}
        for event in sorted({g["event"] for g in agy["hooks"]}):
            def handler(e, event=event):
                return {"type": "command", "command": f"{prefix}worker_hook.py --antigravity {event} {prefix}{e['script']}",
                        "timeout": 30}
            groups = [g for g in agy["hooks"] if g["event"] == event]
            rendered[event] = ([{"matcher": g.get("matcher") or "", "hooks": [handler(e) for e in g["entries"]]}
                                for g in groups] if event in ("PreToolUse", "PostToolUse")
                               else [handler(e) for g in groups for e in g["entries"]])
        text = (ROOT / "agents/antigravity/hooks.json").read_text()
        self.assertEqual(json.loads(text), {"agentrun": rendered})
        # `agentrun validate` compares the bytes: the events come in jq's sorted order.
        self.assertEqual(list(json.loads(text)["agentrun"]), sorted(rendered))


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
        if log.exists():
            log.unlink()
        events = [json.loads(line) for line in lines]
        self.assertFalse([e for e in events if e["event"] != "file_change"], events)
        return {e["file"]: {k: v for k, v in e.items() if k not in ("ts", "event", "file")} for e in events}

    def stored_files(self, run):
        files = run / "scratch/.file-changes/files"
        return sorted(p.name for p in files.iterdir()) if files.is_dir() else []

    def test_runs_folder_and_lock_in_an_unignored_repository_are_not_recorded(self):
        # The scenario of B-safety#3: .agent-runs is not ignored, and the run's home holds login files.
        run = self.workspace / ".agent-runs/20261201_000000_claude_assist"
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

    def test_runs_folder_below_the_repository_root_is_not_recorded(self):
        # A run started from sub/ keeps its homes in sub/.agent-runs.
        run = Path(self.temp.name) / "runs"
        nested = self.workspace / "sub/.agent-runs/y/home/.codex"
        nested.mkdir(parents=True)
        (nested / "auth.json").write_text('{"token": "secret"}')
        (self.workspace / "sub/.agentrun.lock").touch()
        (self.workspace / "train.py").write_text("a = 3\n")
        self.assertEqual(self.record(run), {"train.py": {"added": 1, "removed": 1}})
        self.assertEqual(len(self.stored_files(run)), 1)

    def test_an_index_written_by_v1_forgets_the_runs_folder_and_its_copies(self):
        # A run resumed from v1.0.0 may already hold copies of login files: they are removed.
        run = Path(self.temp.name) / "runs"
        store = run / "scratch/.file-changes"
        (store / "files").mkdir(parents=True)
        old = ".agent-runs/x/home/.codex/auth.json"
        (store / "files" / hashlib.sha256(old.encode()).hexdigest()).write_text("secret")
        kept = "notes.txt"
        (store / "files" / hashlib.sha256(kept.encode()).hexdigest()).write_text("old\n")
        (self.workspace / kept).write_text("old\nnew\n")
        (store / "index.json").write_text(json.dumps({old: "copy", kept: "copy", "gone.txt": "absent"}))
        self.assertEqual(self.record(run), {"notes.txt": {"added": 1, "removed": 0}})
        self.assertEqual(json.loads((store / "index.json").read_text()), {"notes.txt": "copy", "gone.txt": "absent"})
        self.assertEqual(self.stored_files(run), [hashlib.sha256(kept.encode()).hexdigest()])

    def test_large_files_are_not_read_or_copied(self):
        # The scenario of B-safety#4: a big untracked checkpoint.
        run = Path(self.temp.name) / "runs"
        big = self.workspace / "checkpoint.bin"
        with big.open("wb") as stream:
            stream.truncate(3 * 1024 * 1024)
        if os.geteuid() != 0:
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

    def test_a_large_tracked_file_is_compared_without_reading_it(self):
        run = Path(self.temp.name) / "runs"
        big = self.workspace / "weights.bin"
        with big.open("wb") as stream:
            stream.truncate(3 * 1024 * 1024)
        subprocess.run(["git", "-C", str(self.workspace), "add", "weights.bin"], check=True)
        subprocess.run(["git", "-C", str(self.workspace), "commit", "-qm", "weights"], check=True)
        with big.open("ab") as stream:
            stream.write(b"x")
        self.assertEqual(self.record(run), {"weights.bin": {"binary": True}})
        self.assertEqual(self.stored_files(run), [])

    def test_parallel_calls_never_rename_each_others_index(self):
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
        # agentrun creates RUN/live/exit_code.txt empty when it sets the run up.
        run = Path(self.temp.name) / "runs"
        (run / "live").mkdir(parents=True)
        before = time.time() - 600
        data = self.workspace / "data.csv"
        data.write_text("x\n")
        big = self.workspace / "checkpoint.bin"
        with big.open("wb") as stream:
            stream.truncate(3 * 1024 * 1024)
        (self.workspace / "train.py").write_text("a = 3\n")
        for path in (data, big, self.workspace / "train.py"):
            os.utime(path, (before, before))
        (run / "live/exit_code.txt").write_text("")
        (self.workspace / "new.py").write_text("print(1)\n")  # the agent's first command
        self.assertEqual(self.record(run), {"new.py": {"added": 1, "removed": 0, "created": True}})
        data.write_text("x\ny\n")
        self.assertEqual(self.record(run), {"data.csv": {"added": 1, "removed": 0}})  # against the old content
        # Without that file, or once the run has ended, the first call compares with HEAD as in v1.0.0.
        for other, code in ((Path(self.temp.name) / "other", None), (Path(self.temp.name) / "ended", "0\n")):
            if code is not None:
                (other / "live").mkdir(parents=True)
                (other / "live/exit_code.txt").write_text(code)
            with self.subTest(run=other.name):
                self.assertEqual(self.record(other)["train.py"], {"added": 1, "removed": 1})


if __name__ == "__main__":
    unittest.main()
