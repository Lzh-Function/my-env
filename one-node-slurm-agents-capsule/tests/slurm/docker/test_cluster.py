#!/usr/bin/env python3
"""Real Slurm + Apptainer integration. Only runs inside the isolated test cluster."""

import errno
import fcntl
import json
import os
import sys
import pty
import select
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import termios
import time
import traceback
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Interactive sessions start in place, as before v1.0.2; the tmux test turns windows on itself.
os.environ["AGENTRUN_TMUX"] = "off"
os.environ.pop("TMUX", None)
os.environ.pop("TMUX_PANE", None)

CAPSULE = Path("/shared/capsule")
LAUNCHER = CAPSULE / "runtime/agentrun/agentrun"


def window_name(repo, agent):
    """The name agentrun gives a session's tmux window (v1.0.6: "<folder>·<agent>", cut to fit)."""
    sys.path.insert(0, str(CAPSULE / "runtime/agentrun"))
    import tmux_windows
    return tmux_windows.window_label(str(repo), agent)
AGENTS = ("codex", "claude", "antigravity")
# The reviewer each worker gets when a review names none (agent_cli.DEFAULT_REVIEWER).
PEER = {"codex": "claude", "claude": "codex", "antigravity": "codex"}
# What each fake CLI prints after rewriting its settings file the way the real CLI saves preferences.
SAVE_MARKER = {"claude": "CLAUDE_SETTINGS_ATOMIC_SAVE_OK", "antigravity": "ANTIGRAVITY_SETTINGS_ATOMIC_SAVE_OK"}


def command(argv, **options):
    return subprocess.run(
        argv, check=False, capture_output=True, text=True, timeout=30, **options
    )


class Session:
    def __init__(self, repo, args, env=None):
        self.repo = repo
        self.master, self.slave = pty.openpty()
        self.before = termios.tcgetattr(self.slave)
        self.output = bytearray()
        self.run = None
        self.confirm_resume = bool(args and args[0] == "resume")
        self.resume_confirmed = False

        def terminal():
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        self.process = subprocess.Popen(
            [str(LAUNCHER), *args],
            cwd=repo,
            stdin=self.slave,
            stdout=self.slave,
            stderr=self.slave,
            preexec_fn=terminal,  # noqa: PLW1509 -- single-threaded PTY driver must acquire a controlling terminal
            env=env,
        )

    def pump(self, seconds=0.1):
        if select.select([self.master], [], [], seconds)[0]:
            try:
                self.output.extend(os.read(self.master, 65536))
            except OSError as exc:
                if exc.errno != errno.EIO:
                    raise
        if (
            self.confirm_resume
            and not self.resume_confirmed
            and "この設定を引き継いで再開しますか？".encode() in self.output
        ):
            os.write(self.master, b"y\n")
            self.resume_confirmed = True

    def until(self, marker, seconds=60):
        deadline = time.monotonic() + seconds
        while marker not in self.output:
            self.pump()
            if marker in self.output:
                break
            if self.process.poll() is not None:
                raise AssertionError(
                    f"launcher exited {self.process.returncode}: {self.output!r}"
                )
            if time.monotonic() >= deadline:
                raise AssertionError(f"waiting for {marker!r}: {self.output!r}")
            self.pump()
        self.run = (self.repo / ".agent-runs/latest").resolve()
        return self.run

    def finish(self, seconds=150):
        deadline = time.monotonic() + seconds
        while self.process.poll() is None:
            if time.monotonic() >= deadline:
                raise AssertionError(f"launcher hung: {self.output!r}")
            self.pump()
        while select.select([self.master], [], [], 0)[0]:
            self.pump(0)
        after = termios.tcgetattr(self.slave)
        if after != self.before:
            raise AssertionError(
                f"TTY not restored: before={self.before!r} after={after!r} output={self.output!r}"
            )
        return self.process.returncode

    def close(self):
        if self.process.poll() is None:
            if self.run is None and (self.repo / ".agent-runs/latest").exists():
                self.run = (self.repo / ".agent-runs/latest").resolve()
            if self.run:
                job = self.run / "live/slurm_job_id.txt"
                if job.is_file() and job.read_text().strip().isdigit():
                    command(["scancel", job.read_text().strip()])
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
                self.process.wait(timeout=12)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(timeout=3)
            except ProcessLookupError:
                pass
        (self.repo / f"terminal-{self.process.pid}.json").write_text(
            json.dumps(
                {
                    "pid": self.process.pid,
                    "exit_code": self.process.returncode,
                    "output": self.output.decode("utf-8", errors="replace"),
                }
            )
        )
        os.close(self.master)
        os.close(self.slave)


class ClusterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not Path("/etc/capsule-test-cluster").is_file():
            raise RuntimeError("Refusing to run outside the isolated Docker cluster")
        if any(shutil.which(name) for name in ("apptainer", "codex", "claude", "agy")):
            raise RuntimeError(
                "Controller must not have Apptainer or agent CLIs on PATH"
            )
        config = command(["scontrol", "show", "config"])
        if config.returncode or "one-node-capsule-test" not in config.stdout:
            raise RuntimeError(
                "Not connected to the isolated one-node-capsule-test cluster"
            )
        deadline = time.monotonic() + 180
        while (
            command(["sinfo", "--partition=agent", "-Nh", "-o", "%T"]).stdout.strip()
            != "idle"
        ):
            if time.monotonic() > deadline:
                raise RuntimeError("Compute node did not become idle")
            time.sleep(1)
        preflight = command(
            [
                "srun",
                "--nodes=1",
                "--ntasks=1",
                "--cpus-per-task=1",
                "--mem=512M",
                "--time=00:01:00",
                "apptainer",
                "exec",
                "--containall",
                "--cleanenv",
                "--no-home",
                "--no-mount",
                "hostfs,bind-paths,cwd",
                "--pwd",
                "/tmp",
                str(CAPSULE / "runtime/apptainer/base-system.sif"),
                "/bin/echo",
                "CAPSULE_APPTAINER_READY",
            ]
        )
        if preflight.returncode or "CAPSULE_APPTAINER_READY" not in preflight.stdout:
            raise RuntimeError(
                "Real nested Apptainer preflight failed; check Docker "
                "user namespaces, AppArmor and private cgroups.\n"
                + preflight.stdout
                + preflight.stderr
            )
        print("Real Slurm and Apptainer preflight passed", flush=True)
        cls.seed_auth()

    @staticmethod
    def seed_auth():
        for agent, relative in [
            ("codex", ".codex/auth.json"),
            ("claude", ".claude/.credentials.json"),
            ("claude", ".claude.json"),
            ("antigravity", ".gemini/antigravity-cli/antigravity-oauth-token"),
            ("antigravity", ".gemini/antigravity-cli/installation_id"),
        ]:
            path = Path.home() / ".agentrun/auth" / agent / relative
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.write_text('{"synthetic":"offline-seed"}')
            path.chmod(0o600)

    def repo(self, name):
        path = Path(
            tempfile.mkdtemp(prefix=name + ' "quoted" spaces ', dir="/shared/work")
        )
        for args in (
            ["init", "-qb", "work"],
            ["config", "user.name", "Docker Fixture"],
            ["config", "user.email", "fixture@example.invalid"],
        ):
            result = command(["git", "-C", str(path), *args])
            self.assertEqual(result.returncode, 0, result.stderr)
        (path / "code.py").write_text("value = 1\n")
        command(["git", "-C", str(path), "add", "code.py"])
        result = command(["git", "-C", str(path), "commit", "-qm", "fixture base"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.addCleanup(self.logs, path)
        return path

    def logs(self, repo):
        for path in sorted((repo / ".agent-runs").glob("*/live/*")):
            if (
                path.parent.parent.name != "latest"
                and path.name
                in (
                    "slurm.err",
                    "stderr.log",
                    "history_export.log",
                )
                and path.is_file()
                and path.stat().st_size
            ):
                print(f"\n--- {path} ---\n{path.read_text()[-6000:]}", flush=True)

    def cli(self, repo, *args, expected=0, env=None):
        result = command([str(LAUNCHER), *map(str, args)], cwd=repo, env=env)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def options(self, repo, **values):
        (repo / ".capsule-test.json").write_text(json.dumps(values))

    def unlocked(self, repo):
        with (repo / ".agentrun.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def wait(self, predicate, seconds=100):
        deadline = time.monotonic() + seconds
        while True:
            value = predicate()
            if value:
                return value
            self.assertLess(
                time.monotonic(), deadline, "Timed out waiting for cluster state"
            )
            time.sleep(0.2)

    def batch(
        self,
        repo,
        agent="codex",
        mode="experiment",
        expected=0,
        extra=(),
        broker=False,
        env=None,
    ):
        result = self.cli(
            repo,
            mode,
            "--agent",
            agent,
            "--repo",
            repo,
            "--mem",
            "512M",
            "--cpus",
            "1",
            "--time",
            "00:03:00",
            *([] if broker else ["--no-gh-broker"]),
            *extra,
            "--submit",
            "offline fixture",
            env=env,
        )
        import re

        job = re.search(r"バッチジョブを投入しました: job (\d+)", result.stdout)
        self.assertIsNotNone(job, result.stdout)
        self.addCleanup(command, ["scancel", job[1]])

        def complete():
            run = (repo / ".agent-runs/latest").resolve()
            state = command(["scontrol", "show", "job", job[1]]).stdout
            terminal = any(
                "JobState=" + value in state
                for value in ("COMPLETED", "FAILED", "CANCELLED", "TIMEOUT")
            )
            return (
                run
                if terminal and (run / "live/session_finished.txt").is_file()
                else None
            )

        run = self.wait(complete)
        diagnostic = (run / "live/slurm.err").read_text() + (
            run / "live/stderr.log"
        ).read_text()
        self.assertEqual(
            int((run / "live/exit_code.txt").read_text()), expected, diagnostic
        )
        self.unlocked(repo)
        return run

    def session(self, repo, args, env=None):
        session = Session(repo, args, env)
        self.addCleanup(session.close)
        return session

    def assist(self, repo, agent="codex", limit="00:03:00", extra=(), env=None):
        return self.session(
            repo,
            [
                "assist",
                "--agent",
                agent,
                "--repo",
                str(repo),
                "--mem",
                "512M",
                "--cpus",
                "1",
                "--time",
                limit,
                "--no-gh-broker",
                *extra,
            ],
            env=env,
        )

    def ended(self, session):
        run = session.run
        self.assertFalse((run / "home").exists(), run)
        self.unlocked(session.repo)
        return run

    def archived(self, run):
        def status():
            path = run / "live/history_export.json"
            if not path.exists():
                return None
            data = json.loads(path.read_text())
            self.assertNotEqual(data["status"], "failed", data)
            return data if data["status"] == "success" else None

        data = self.wait(status, 35)
        self.assertEqual(data["archive_host"], "controller")
        markdown = Path(data["markdown"]).read_text()
        self.assertIn("capsule persisted conversation", markdown)
        self.assertIn("offline-output", markdown)
        metadata = json.loads(
            Path(data["markdown"]).with_name("metadata.json").read_text()
        )
        self.assertEqual(metadata["launcher_cwd"], str(run.parent.parent))
        with sqlite3.connect(data["database"]) as database:
            row = database.execute(
                "SELECT markdown, launcher_cwd, repo FROM conversations WHERE archive_id = ?",
                (data["archive_id"],),
            ).fetchone()
        self.assertEqual(row, (markdown, metadata["launcher_cwd"], metadata["repo"]))
        self.assertEqual(Path(data["database"]).stat().st_mode & 0o777, 0o600)
        return data, markdown

    def test_all_agents_all_profiles_real_batch_and_required_outputs(self):
        for agent in AGENTS:
            for mode in ("assist", "experiment", "campaign"):
                with self.subTest(agent=agent, mode=mode):
                    repo = self.repo(agent + "-" + mode)
                    self.options(repo, hooks=True)
                    extra = []
                    if mode == "experiment":
                        goal = repo / "explicit goal.yaml"
                        goal.write_text("objective: fixture goal\n")
                        extra = ["--goal", str(goal)]
                    run = self.batch(repo, agent, mode, extra=extra)
                    self.assertEqual(
                        json.loads((run / "live/status.json").read_text())["status"],
                        "success",
                    )
                    self.assertTrue((repo / "workspace-write.txt").is_file())
                    if agent in SAVE_MARKER:
                        self.assertIn(
                            SAVE_MARKER[agent],
                            (run / "live/slurm.out").read_text(),
                        )
                    metadata = json.loads(
                        (run / "artifacts/agent-cli.json").read_text()
                    )
                    self.assertIn("capsule-test-1", metadata["version"])
                    self.assertTrue(metadata["path"].startswith("/cache/agent-cli."))
                    self.cli(repo, "verify-run", run)
                    if mode == "experiment":
                        self.assertEqual(
                            (run / "goal.yaml").read_text(), goal.read_text()
                        )
                    resources = command(
                        [
                            "scontrol",
                            "show",
                            "job",
                            (run / "live/slurm_job_id.txt").read_text().strip(),
                        ]
                    )
                    self.assertIn("NumCPUs=1", resources.stdout)
                    self.assertIn("TimeLimit=00:03:00", resources.stdout)
                    self.archived(run)

    def test_interactive_completion_history_preview_and_resume_every_agent(self):
        for agent in AGENTS:
            with self.subTest(agent=agent):
                repo = self.repo("resume-" + agent)
                if agent == "claude":
                    self.options(repo, claude_trust=False)
                first = self.assist(repo, agent)
                original = first.until(("AGENT_READY:" + agent + ":").encode())
                self.assertEqual(first.finish(), 0, first.output)
                if agent in SAVE_MARKER:
                    self.assertIn(SAVE_MARKER[agent].encode(), first.output)
                self.ended(first)
                self.archived(original)
                if agent == "claude":
                    self.assertIn(b"CLAUDE_TRUST_PROMPT", first.output)
                    self.assertIn("信頼済み", self.cli(repo, "claude-trust", "status").stdout)
                    self.options(repo, claude_trust=True)
                    self.assertEqual(
                        json.loads(
                            (original / "saved_settings/settings.json").read_text()
                        )["effortLevel"],
                        "medium",
                    )
                elif agent == "antigravity":
                    self.assertEqual(
                        json.loads(
                            (original / "saved_settings/settings.json").read_text()
                        )["model"],
                        "Fixture A",
                    )
                else:
                    self.assertIn(
                        'model_reasoning_effort = "low"',
                        (original / "saved_settings/config.toml").read_text(),
                    )
                manifest = json.loads((original / "session.json").read_text())
                preview = self.cli(repo, "resume", original, "--preview")
                self.assertIn("capsule persisted conversation", preview.stdout)
                resumed = self.session(
                    repo,
                    [
                        "resume",
                        str(original),
                        "--time",
                        "00:03:00",
                        "--mem",
                        "512M",
                        "--cpus",
                        "1",
                    ],
                )
                resumed.until(
                    ("RESUME_OK:" + agent + ":" + manifest["native_id"]).encode()
                )
                self.assertEqual(resumed.finish(), 0, resumed.output)
                if agent in SAVE_MARKER:
                    self.assertIn(SAVE_MARKER[agent].encode(), resumed.output)
                self.ended(resumed)
                current = json.loads((resumed.run / "session.json").read_text())
                self.assertEqual(current["session_key"], manifest["session_key"])
                self.assertNotEqual(resumed.run, original)
                self.archived(resumed.run)
                initial = (
                    resumed.run
                    / "container_config"
                    / ("config.toml" if agent == "codex" else "settings.json")
                )
                if agent == "claude":
                    self.assertIn(b"CLAUDE_TRUST_RESTORED", resumed.output)
                    self.cli(repo, "claude-trust", "reset")
                    self.assertIn("未承認", self.cli(repo, "claude-trust").stdout)
                    self.assertEqual(
                        json.loads(initial.read_text())["effortLevel"], "medium"
                    )
                elif agent == "antigravity":
                    self.assertEqual(json.loads(initial.read_text())["model"], "Fixture A")
                else:
                    self.assertIn('model_reasoning_effort = "low"', initial.read_text())

    def test_resume_inherits_settings_and_decline_never_submits_a_job(self):
        for agent in AGENTS:
            with self.subTest(agent=agent):
                repo = self.repo("inherit-" + agent)
                data = repo / "data with spaces"
                data.mkdir()
                (data / "source.txt").write_text("host data")
                secret = repo / 'HF "quoted",.env'
                secret.write_text("HF_TOKEN=CAPSULE_SYNTHETIC_HF_TOKEN\n")
                secret.chmod(0o600)
                self.options(
                    repo, mounts=[{"path": "/data", "writable": False}], secrets=True
                )
                first = self.assist(
                    repo,
                    agent,
                    extra=(
                        "--bind",
                        f"{data}:/data:ro",
                        "--partition",
                        "agent",
                        "--mem",
                        "768M",
                        "--secrets-file",
                        str(secret),
                    ),
                )
                original = first.until(("AGENT_READY:" + agent + ":").encode())
                self.assertEqual(first.finish(), 0, first.output)
                self.ended(first)
                self.archived(original)
                before = {p.name for p in original.parent.iterdir()}
                declined = self.session(repo, ["resume", str(original)])
                declined.confirm_resume = False
                declined.until("この設定を引き継いで再開しますか？".encode())
                self.assertIn(b"768M", declined.output)
                self.assertIn(b"/data:ro", declined.output)
                os.write(declined.master, b"n\n")
                self.assertEqual(declined.finish(), 0, declined.output)
                self.assertEqual({p.name for p in original.parent.iterdir()}, before)
                self.assertNotIn("対話セッションを起動します".encode(), declined.output)
                resumed = self.session(repo, ["resume", str(original)])
                resumed.until(("RESUME_OK:" + agent + ":").encode())
                self.assertTrue(resumed.resume_confirmed)
                self.assertEqual(resumed.finish(), 0, resumed.output)
                self.ended(resumed)
                saved = json.loads((resumed.run / "launch.json").read_text())
                self.assertEqual(saved["options"]["mem"], "768M")
                self.assertEqual(saved["options"]["partition"], "agent")
                self.assertEqual(saved["binds"], [f"{data}:/data:ro"])
                self.assertEqual(saved["secrets_file"], str(secret))
                self.assertNotIn(
                    "CAPSULE_SYNTHETIC_HF_TOKEN",
                    (resumed.run / "launch.json").read_text(),
                )
                self.archived(resumed.run)

    def test_scheduler_timeout_restores_terminal_and_allows_resume_for_every_agent(
        self,
    ):
        active = []
        for agent in AGENTS:
            repo = self.repo("timeout-" + agent)
            self.options(repo, hold=True)
            session = self.assist(repo, agent, limit="00:01:00")
            session.until(("AGENT_READY:" + agent + ":").encode())
            active.append((repo, agent, session))
        for repo, agent, session in active:
            with self.subTest(agent=agent):
                self.assertNotEqual(session.finish(seconds=150), 0)
                run = self.ended(session)
                job = (run / "live/slurm_job_id.txt").read_text().strip()
                self.wait(
                    lambda job=job: (
                        "JobState=TIMEOUT"
                        in command(["scontrol", "show", "job", job]).stdout
                    ),
                    65,
                )
                for reset in (
                    b"\x1b[?1003l",
                    b"\x1b[?1006l",
                    b"\x1b[?2004l",
                    b"\x1b[=0u",
                ):
                    self.assertIn(reset, session.output)
                self.options(repo)
                resumed = self.session(
                    repo,
                    [
                        "resume",
                        str(run),
                        "--time",
                        "00:03:00",
                        "--mem",
                        "512M",
                        "--cpus",
                        "1",
                    ],
                )
                resumed.until(("RESUME_OK:" + agent + ":").encode())
                self.assertEqual(resumed.finish(), 0, resumed.output)
                self.ended(resumed)

    def test_orchestrator_matrix(self):
        # Use the shipped opt-in policy with offline fixture catalogs. No real CLI or account.
        path = CAPSULE / "common/skills/delegate/routing.json"
        original = path.read_bytes()
        self.addCleanup(path.write_bytes, original)
        policy = json.loads(original)
        self.assertTrue(policy["enabled"])
        policy["execution"]["max_review_rounds"] = 20
        for agent in AGENTS:
            policy["profiles"][agent] = dict(agent=agent, model="fixture-review-model")
        for profile in ("primary", "writer"):
            policy["profiles"][profile]["model"] = "fixture-review-model"
        path.write_text(json.dumps(policy))
        registry = Path(tempfile.mkdtemp(dir="/shared/work")) / "extensions.json"
        registry.write_text(json.dumps({"extensions": ["/opt/agent-procwatch"]}))
        env = dict(os.environ, AGENTRUN_EXTENSIONS_FILE=str(registry))
        for agent in AGENTS:
            with self.subTest(agent=agent):
                repo = self.repo("orchestrator-" + agent)
                self.options(repo, orchestrator=True)
                dataset = Path(tempfile.mkdtemp(dir="/shared/work"))
                (dataset / "measurements.tsv").write_text("value\nprivate-test-row\n")
                # Leave the same five-minute shutdown margin as a production delegation.
                session = self.assist(repo, agent, limit="00:10:00",
                                      extra=("--role", "orchestrator", "--bind", f"{dataset}:/data:ro"), env=env)
                run = session.until(("AGENT_READY:" + agent + ":").encode(), seconds=135)
                self.assertEqual(session.finish(), 0, session.output)
                self.ended(session)
                events = (run / "orchestration/events.jsonl").read_text().splitlines()
                count = 9
                self.assertEqual(sum(json.loads(line)["status"] == "completed" for line in events), count)
                saved, markdown = self.archived(run)
                metadata = json.loads(Path(saved["markdown"]).with_name("metadata.json").read_text())
                self.assertEqual(metadata["role"], "orchestrator")
                self.assertEqual(markdown.count("\n## Orchestration: "), count)
                self.assertEqual([t["status"] for t in metadata["orchestration"]], ["completed"] * count)
                self.assertEqual({t["route"]["agent"] for t in metadata["orchestration"]}, set(AGENTS))
                attempts = [a for t in metadata["orchestration"] for a in t["attempts"]]
                observations = [a["research"] for a in attempts if "research" in a]
                self.assertCountEqual(observations, [{"searches": 1}, {"data_files": 1},
                                                     {"workspace_files": 1}, {"workspace_files": 1}])
                self.assertNotIn("private-test-row", json.dumps(metadata))
                self.assertEqual([a["extended_seconds"] for a in attempts if "extended_seconds" in a], [60])
                self.assertEqual([a["parent_run_count"] for a in attempts if "parent_run_count" in a], [1])
                self.assertTrue(any(n.get("parent_run_count") == 1 and "親への実行提案 1件" in n["receipt"]
                                    for n in metadata["orchestration_notifications"]))
                self.assertEqual(metadata["warnings"], [])
                self.assertEqual([(p["plan_id"], p["status"]) for p in metadata["orchestration_plans"]],
                                 [("matrix", "open"), ("other", "open"), ("matrix", "open"),
                                  ("other", "abandoned"), ("matrix", "closed")])
                edits = metadata["orchestration_parent"]
                self.assertTrue(any("direct.txt" in e.get("added_paths", []) for e in edits))
                self.assertEqual(edits[-1]["kind"], "cleared")
                self.assertTrue(any(n.get("process") == "cell64" and n.get("exit_code") == 1
                                    for n in metadata["orchestration_notifications"]))
                self.assertTrue(any(n.get("plan_id") == "matrix" and "（計画 matrix）" in n["receipt"]
                                    for n in metadata["orchestration_notifications"]))
                audit, = [t for t in metadata["orchestration"] if t.get("parent_review")]
                self.assertEqual(audit["parent_revision"], edits[-1]["revision"])
                self.assertEqual(audit["confirmed_run_id"], metadata["run_id"])
                self.assertEqual(audit["attempts"][0]["run_id"], metadata["run_id"])
                self.assertEqual(audit["events"][-1]["status"], "completed")
                question, first, last = audit["attempts"]
                self.assertEqual(question["status"], "needs_input")
                self.assertEqual(first["outcome"], "batch_approved")
                self.assertEqual(last["operation"], "review_batch")
                self.assertEqual([a["review_batch"]["index"] for a in (first, last)], [1, 2])
                self.assertEqual(first["review_batch"]["set_id"], last["review_batch"]["set_id"])
                self.assertEqual(last["review_batch"]["total"], 2)
                self.assertIn("plots/fig_task_8.png", last["review_batch"]["paths"])
                listing = self.cli(repo, "history", "search", "Coordinate three readers", "cell64",
                                   "--agent", agent, "--repo", str(repo)).stdout
                self.assertIn(metadata["run_id"], listing)
                report = self.cli(repo, "history", "report", metadata["archive_id"], audit["task_id"], "3")
                self.assertEqual(json.loads(report.stdout)["verdict"], "approve")
                vault = Path(tempfile.mkdtemp(dir="/shared/work"))
                self.cli(repo, "history", "export-md", vault, "--repo", str(repo))
                note, = vault.glob("*.md")
                text = note.read_text()
                self.assertIn("公開検索 1 件", text)
                self.assertIn("マウント内ファイル 1 件", text)
                for expected in ("## Orchestration", "Coordinate three readers", "親の作業の監査", "cell64", "2/2 組目"):
                    self.assertIn(expected, text)
                if agent == "codex":
                    follow = next(t for t in metadata["orchestration"] if t["replans"])
                    self.assertEqual(len(follow["depends_on"]), 2)
                    self.assertEqual(follow["attempts"][0]["effort"], "low")
                self.assertFalse(list(run.glob("delegations/*/work")))
                self.assertFalse(list(run.glob("delegations/*/input")))
                self.assertEqual((repo / "parent-marker.txt").read_text(), "checked")

    def test_cancel_live_job_and_reject_concurrent_run(self):
        repo = self.repo("cancel-lock")
        self.options(repo, hold=True)
        first = self.assist(repo)
        run = first.until(b"AGENT_READY:codex:")
        second = self.assist(repo)
        self.assertNotEqual(second.finish(seconds=20), 0)
        self.assertIn("既に agentrun が動いています".encode(), second.output)
        self.assertTrue((run / "home").exists())
        job = (run / "live/slurm_job_id.txt").read_text().strip()
        self.assertEqual(command(["scancel", job]).returncode, 0)
        self.assertNotEqual(first.finish(), 0)
        self.ended(first)

    def test_agent_download_and_installer_failures_allow_retry(self):
        for agent in AGENTS:
            for option, expected in [
                ("exit_code", 23),
                ("download_failure", 6),
                ("installer_failure", 42),
            ]:
                with self.subTest(agent=agent, option=option):
                    repo = self.repo("failure-" + agent + "-" + option)
                    self.options(repo, **{option: expected})
                    run = self.batch(repo, agent, expected=expected)
                    self.assertFalse((run / "home").exists())
                    self.assertEqual(
                        json.loads((run / "live/status.json").read_text())["status"],
                        "failed",
                    )
                    self.options(repo)
                    self.batch(repo, agent)

    def test_extra_binds_secrets_and_node_local_ssd(self):
        repo = self.repo("binds-secrets")
        ro, rw = repo / "read only", repo / "read write"
        for path in (ro, rw):
            path.mkdir()
            (path / "source.txt").write_text("host data")
        secrets = repo.parent / (repo.name + ",file.env")
        secrets.write_text("HF_TOKEN=CAPSULE_SYNTHETIC_HF_TOKEN\n")
        secrets.chmod(0o600)
        self.options(
            repo,
            secrets=True,
            mounts=[
                {"path": "/extra-ro", "writable": False},
                {"path": "/extra-rw", "writable": True},
            ],
        )
        run = self.batch(
            repo,
            extra=[
                "--bind",
                f"{ro}:/extra-ro:ro",
                "--bind",
                f"{rw}:/extra-rw:rw",
                "--secrets-file",
                str(secrets),
            ],
        )
        self.assertFalse((ro / "written.txt").exists())
        self.assertEqual((rw / "written.txt").read_text(), "container data")
        self.assertFalse(
            Path("/scratch/capsule").exists(), "Controller sees node-local SSD"
        )
        result = command(
            [
                "srun",
                "--mem=512M",
                "--cpus-per-task=1",
                "--time=00:01:00",
                "cat",
                "/scratch/capsule/fixture-write.txt",
            ]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "SSD data")
        self.assertNotIn(
            "CAPSULE_SYNTHETIC_HF_TOKEN",
            (run / "artifacts/environment.txt").read_text(),
        )

    def test_registered_extension_is_mounted_read_only_on_path_with_its_environment(self):
        folder = Path(tempfile.mkdtemp(prefix="extension ", dir="/shared/work"))
        (folder / "bin").mkdir()
        (folder / "bin/fixture-ext-tool").write_text("#!/bin/sh\necho extension-ok\n")
        (folder / "bin/fixture-ext-tool").chmod(0o755)
        (folder / "RULES.md").write_text("FIXTURE EXTENSION RULE\n")
        (folder / "agentrun-extension.json").write_text(json.dumps({
            "name": "fixture-ext", "path": ["bin"], "env": {"FIXTURE_EXT": "on"}, "rules": "RULES.md",
            "env_batch": {"FIXTURE_EXT_LAUNCH": "batch"}, "env_interactive": {"FIXTURE_EXT_LAUNCH": "interactive"}}))
        registry = folder.parent / (folder.name + ".json")
        registry.write_text(json.dumps({"extensions": [str(folder)]}))
        for agent in ("codex", "claude", "antigravity"):
            with self.subTest(agent=agent):
                repo = self.repo(f"extension-{agent}")
                self.options(repo, extension=True)
                run = self.batch(repo, agent=agent, env=dict(os.environ, AGENTRUN_EXTENSIONS_FILE=str(registry)))
                self.assertEqual(json.loads((run / "extensions.json").read_text())["extensions"][0]["name"], "fixture-ext")
        self.assertFalse((folder / "written.txt").exists())

    def test_overseer_reads_other_projects_through_its_service_on_the_compute_node(self):
        # The shared folder is in the work area; parent's home (the setting) is not seen by the node.
        shared = Path(tempfile.mkdtemp(prefix="shared ", dir="/shared/work"))
        env = dict(os.environ, AGENTRUN_SHARED_DIR=str(shared))
        watched = self.repo("watched")
        run = self.batch(watched, env=env)
        self.assertEqual(len(list((shared / "projects").glob("*.json"))), 1)
        stamp = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M")
        (run / "live/session_log.md").write_text(f"- {stamp} FIXTURE SESSION LOG LINE\n")
        workspace = shared / "overseer"
        workspace.mkdir()
        self.options(workspace, overseer=run.name, shared=str(shared), watched_repo=str(watched))
        for agent in AGENTS:
            with self.subTest(agent=agent):
                session = self.session(workspace, ["overseer", "--agent", agent, "--mem", "512M", "--cpus", "1",
                                                   "--time", "00:03:00", "--no-gh-broker"], env=env)
                overseer = session.until(("AGENT_READY:" + agent + ":").encode())
                self.assertEqual(session.finish(), 0, session.output)
                self.assertEqual(overseer.parent, workspace / ".agent-runs")
                text = (overseer / "artifacts/overseer.txt").read_text()
                for expected in ("watched", "FIXTURE SESSION LOG LINE", "capsule persisted conversation",
                                 "Completed fixture work", "report: yes"):
                    self.assertIn(expected, text)
                self.assertIn("serving", (overseer / "live/overseer_reader.log").read_text())
                # Sending is refused while the session's own record holds no request from the user.
                self.assertIn("SEND: agentrun-sessions:", text)
                self.assertIn("agentrun send", text.split("SEND:", 1)[1])
                self.assertIn("No messages sent", text)
        # The service ended with each session and left nothing in the node's /tmp.
        left = command(["srun", "--mem=128M", "--time=00:01:00", "bash", "-c",
                        "pgrep -f '[o]verseer.py serve' || true; ls -d /tmp/agentrun-overseer.* 2>/dev/null || true"])
        self.assertEqual(left.stdout.strip(), "", left.stdout + left.stderr)
        # The overseer's own runs never join the list of watched projects.
        self.assertEqual(len(list((shared / "projects").glob("*.json"))), 1)

    def test_send_from_the_login_node_reaches_a_running_session(self):
        repo = self.repo("message")
        self.options(repo, message=True)
        session = self.assist(repo, "claude")
        run = session.until(b"AGENT_READY:claude:")
        listing = self.cli(repo, "send", "--list")
        self.assertIn(repo.name + "/" + run.name, listing.stdout)
        sent = self.cli(repo, "send", run.name, "CLUSTER MESSAGE 1+1")
        self.assertIn("送りました: " + repo.name + "/" + run.name, sent.stdout)
        self.assertEqual(session.finish(), 0, session.output)
        delivered = (run / "artifacts/message.txt").read_text()
        self.assertIn("［ユーザーからの伝言 ", delivered)
        self.assertIn("CLUSTER MESSAGE 1+1", delivered)
        self.assertEqual(len(list((run / "live/inbox/delivered").glob("*.json"))), 1)
        # Ended sessions cannot be sent to.
        refused = self.cli(repo, "send", run.name, "late", expected=1)
        self.assertIn("ありません", refused.stderr)

    def test_absent_node_local_ssd_is_not_created_and_run_still_starts(self):
        self.addCleanup(
            command,
            [
                "srun",
                "--mem=512M",
                "--time=00:01:00",
                "mv",
                "/scratch/disabled",
                "/scratch/capsule",
            ],
        )
        moved = command(
            [
                "srun",
                "--mem=512M",
                "--time=00:01:00",
                "mv",
                "/scratch/capsule",
                "/scratch/disabled",
            ]
        )
        self.assertEqual(moved.returncode, 0, moved.stderr)
        repo = self.repo("no-ssd")
        self.options(repo, ssd=False)
        self.batch(repo)
        result = command(
            [
                "srun",
                "--mem=512M",
                "--time=00:01:00",
                "test",
                "!",
                "-e",
                "/scratch/capsule",
            ]
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_github_broker_real_sibling_container_and_token_isolation(self):
        repo = self.repo("github-broker")
        token = CAPSULE / "secrets/gh.env"
        token.write_text(
            "GH_TOKEN=CAPSULE_DOCKER_SYNTHETIC_TOKEN\nGH_BROKER_REPOS=owner/repo\n"
        )
        token.chmod(0o600)
        self.addCleanup(token.unlink, missing_ok=True)
        self.options(repo, gh=True)
        run = self.batch(repo, agent="claude", broker=True)
        self.assertNotIn(
            "CAPSULE_DOCKER_SYNTHETIC_TOKEN", (run / "live/gh_broker.log").read_text()
        )

    def test_interactive_helpers_leave_terminal_quiet_after_exit(self):
        token = CAPSULE / "secrets/gh.env"
        token.write_text(
            "GH_TOKEN=CAPSULE_DOCKER_SYNTHETIC_TOKEN\nGH_BROKER_REPOS=owner/repo\n"
        )
        token.chmod(0o600)
        self.addCleanup(token.unlink, missing_ok=True)
        for agent in AGENTS:
            with self.subTest(agent=agent):
                repo = self.repo("helper-terminal-" + agent)
                self.options(repo, gh=True)
                session = self.assist(repo, agent, extra=("--gh-broker",))
                run = session.until(("AGENT_READY:" + agent + ":").encode())
                self.assertEqual(session.finish(), 0, session.output)
                self.ended(session)
                self.assertIn("対話セッション終了（exit=0）".encode(), session.output)
                self.assertNotIn(b"Killed", session.output)
                self.assertNotIn(b"gh_broker.py", session.output)
                self.assertTrue((run / "live/review_service.log").is_file())
                self.assertIn(
                    "ran gh issue view", (run / "live/gh_broker.log").read_text()
                )
                before = bytes(session.output)
                session.pump(1)
                self.assertEqual(bytes(session.output), before)

    def test_github_broker_env_filename_with_quotes_and_comma(self):
        import re

        repo = self.repo("gh-env-file")
        token = repo.parent / (repo.name + ",broker.env")
        token.write_text(
            "GH_TOKEN=CAPSULE_DOCKER_SYNTHETIC_TOKEN\nGH_BROKER_REPOS=owner/repo\n"
        )
        token.chmod(0o600)
        self.options(repo, gh=True)
        # Override only the configured file location; use the production main,
        # planner, Slurm wrapper and broker containers without replacing them.
        result = command(
            [
                "bash",
                "-c",
                'source "$1"; DEFAULT_GH_ENV_FILE="$2"; main "${@:3}"',
                "bash",
                str(LAUNCHER),
                str(token),
                "experiment",
                "--agent",
                "claude",
                "--repo",
                str(repo),
                "--mem",
                "512M",
                "--cpus",
                "1",
                "--time",
                "00:03:00",
                "--submit",
                "offline fixture",
            ],
            cwd=repo,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        job = re.search(r"バッチジョブを投入しました: job (\d+)", result.stdout)
        self.assertIsNotNone(job, result.stdout)
        self.addCleanup(command, ["scancel", job[1]])
        self.wait(
            lambda: (
                "JobState=COMPLETED"
                in command(["scontrol", "show", "job", job[1]]).stdout
            )
        )
        run = (repo / ".agent-runs/latest").resolve()
        self.assertEqual(
            (run / "live/exit_code.txt").read_text().strip(),
            "0",
            (run / "live/stderr.log").read_text(),
        )
        self.assertNotIn(
            "CAPSULE_DOCKER_SYNTHETIC_TOKEN", (run / "live/gh_broker.log").read_text()
        )
        self.unlocked(repo)

    def test_cross_review_every_provider_cli_mcp_and_central_archive(self):
        # Each worker with its default reviewer, plus Antigravity as the named reviewer.
        cases = [(agent, None) for agent in AGENTS] + [("codex", "antigravity")]
        for agent, reviewer in cases:
            for transport in ("cli", "mcp"):
                with self.subTest(agent=agent, reviewer=reviewer, transport=transport):
                    repo = self.repo("review-" + agent + "-" + (reviewer or "default") + "-" + transport)
                    self.options(repo, review=transport, reviewer=reviewer)
                    run = self.batch(repo, agent)
                    state = json.loads(
                        (run / "artifacts/dialogue-check.json").read_text()
                    )
                    self.assertEqual(state["verdict"], "approve")
                    self.assertEqual(state["round"], 3)
                    peer = reviewer or PEER[agent]
                    manifest = json.loads((run / "session.json").read_text())
                    store = (
                        run.parent
                        / ".sessions"
                        / manifest["session_key"]
                        / "reviewers"
                        / peer
                    )
                    calls = [
                        json.loads(line)
                        for line in (store / "fixture-calls.jsonl")
                        .read_text()
                        .splitlines()
                    ]
                    self.assertEqual(len(calls), 4)
                    # One reviewer conversation continues across the question and all rounds.
                    self.assertEqual({call["session"] for call in calls}, {calls[0]["session"]})
                    self.assertTrue(
                        all({"resume", "--resume", "--conversation"} & set(call["args"]) for call in calls[1:])
                    )
                    _data, markdown = self.archived(run)
                    self.assertIn("Why this value?", markdown)
                    self.assertIn("A fixture defect", markdown)
                    self.assertIn("reviewer", markdown.lower())
                    self.cli(repo, "history", run)

    def test_missing_peer_auth_does_not_prevent_worker_startup(self):
        for worker, peer, relative in [
            ("claude", "codex", ".codex/auth.json"),
            ("codex", "claude", ".claude/.credentials.json"),
            ("antigravity", "codex", ".codex/auth.json"),
        ]:
            with self.subTest(worker=worker):
                moved = []
                try:
                    for original in (
                        Path.home() / ".agentrun/auth" / peer / relative,
                        Path.home() / relative,
                    ):
                        if original.exists():
                            backup = original.with_name(
                                original.name + ".docker-backup"
                            )
                            original.rename(backup)
                            moved.append((original, backup))
                    repo = self.repo("missing-peer-" + peer)
                    self.options(repo, review_negative="missing-auth")
                    self.batch(repo, agent=worker)
                finally:
                    for original, backup in moved:
                        backup.rename(original)

    def test_reviewer_timeout_is_reported_and_worker_continues(self):
        for worker in AGENTS:
            with self.subTest(worker=worker):
                repo = self.repo("review-timeout-" + worker)
                self.options(repo, review_negative="timeout")
                self.batch(
                    repo,
                    agent=worker,
                    env=dict(os.environ, AGENT_REVIEW_ACTIVE_TIMEOUT="1"),
                )

    def test_launcher_sigterm_cancels_allocation_and_releases_lock(self):
        repo = self.repo("launcher-signal")
        self.options(repo, hold=True)
        session = self.assist(repo)
        run = session.until(b"AGENT_READY:codex:")
        job = (run / "live/slurm_job_id.txt").read_text().strip()
        os.kill(session.process.pid, signal.SIGTERM)
        self.assertNotEqual(session.finish(seconds=80), 0)
        self.ended(session)
        self.wait(
            lambda: (
                "RUNNING" not in command(["squeue", "-h", "-j", job, "-o", "%T"]).stdout
            )
        )

    def test_pending_allocation_signal_leaves_no_queued_job(self):
        repo = self.repo("pending-signal")
        marker = repo / "blocker-ready"
        blocker = subprocess.Popen(
            [
                "srun",
                "--partition=agent",
                "--nodes=1",
                "--ntasks=1",
                "--cpus-per-task=4",
                "--mem=512M",
                "--time=00:03:00",
                "bash",
                "-c",
                'touch "$1"; sleep 120',
                "bash",
                str(marker),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        def stop_blocker():
            if blocker.poll() is None:
                blocker.terminate()
                try:
                    blocker.wait(timeout=40)
                except subprocess.TimeoutExpired:
                    blocker.kill()
                    blocker.wait(timeout=5)

        self.addCleanup(stop_blocker)
        self.wait(marker.exists, 35)
        session = self.assist(repo)
        run = session.until("対話セッションを起動します".encode())

        def pending():
            rows = command(
                ["squeue", "-h", "-u", str(os.getuid()), "-o", "%A|%T"]
            ).stdout.splitlines()
            return [row.split("|")[0] for row in rows if row.endswith("|PENDING")]

        jobs = self.wait(pending, 30)
        for job in jobs:
            self.addCleanup(command, ["scancel", job])
        os.kill(session.process.pid, signal.SIGTERM)
        self.assertNotEqual(session.finish(seconds=45), 0)
        self.assertFalse((run / "home").exists())
        self.unlocked(repo)
        self.wait(lambda: not pending(), 30)

    def test_plain_wizard_resumes_through_real_slurm(self):
        import re

        repo = self.repo("wizard")
        seed = self.batch(repo)
        env = dict(os.environ, WIZARD_UI="plain")
        session = self.session(
            repo,
            [
                "wizard",
                "--agent",
                "codex",
                "--time",
                "00:03:00",
                "--mem",
                "512M",
                "--cpus",
                "1",
                "--no-gh-broker",
            ],
            env,
        )
        # mode 4 = resume, run 1, preview, where = a job of its own (Enter), mem, cpus, time, no binds,
        # name (as it is), launch
        replies = ["4", "1", "y", "n", "", "", "", "", "n", "", "y"]
        prompts = re.compile(
            "番号を入力 \\(Enter=1, :back=戻る, :cancel=キャンセル\\) |(?:\x1b\\[\\?2004h)?> |\\(:back=戻る, :cancel=キャンセル\\): ".encode()
        )
        sent = 0
        deadline = time.monotonic() + 70
        while b"RESUME_OK:codex:" not in session.output:
            session.pump()
            matches = list(prompts.finditer(session.output))
            while sent < len(matches) and sent < len(replies):
                os.write(session.master, replies[sent].encode() + b"\n")
                sent += 1
            self.assertIsNone(session.process.poll(), session.output)
            self.assertLess(time.monotonic(), deadline, session.output)
        session.run = (repo / ".agent-runs/latest").resolve()
        self.assertEqual(session.finish(seconds=60), 0, session.output)
        self.assertIn("wizard を使わずに同じ起動をするコマンド:".encode(), session.output)
        self.assertNotEqual(self.ended(session), seed)

    def test_stuck_host_finalizer_is_bounded_and_native_history_can_resume(self):
        repo = self.repo("stuck-finalizer")
        binary = repo / "host tools"
        binary.mkdir()
        wrapper = binary / "python3"
        wrapper.write_text("""#!/usr/bin/python3
import os,signal,sys,time
if len(sys.argv)>2 and sys.argv[1].endswith('/sessions.py') and sys.argv[2]=='finalize':
    signal.signal(signal.SIGTERM,signal.SIG_IGN)
    while True: time.sleep(1)
os.execv('/usr/bin/python3',['/usr/bin/python3',*sys.argv[1:]])
""")
        wrapper.chmod(0o755)
        env = dict(os.environ, PATH=str(binary) + ":" + os.environ["PATH"])
        first = self.session(
            repo,
            [
                "assist",
                "--agent",
                "codex",
                "--mem",
                "512M",
                "--cpus",
                "1",
                "--time",
                "00:03:00",
                "--no-gh-broker",
            ],
            env,
        )
        run = first.until(b"AGENT_READY:codex:")
        self.assertEqual(first.finish(seconds=45), 0, first.output)
        self.ended(first)
        self.assertIn("終了記録を完了できません".encode(), first.output)
        resumed = self.session(
            repo,
            ["resume", str(run), "--mem", "512M", "--cpus", "1", "--time", "00:03:00"],
        )
        resumed.until(b"RESUME_OK:codex:")
        self.assertEqual(resumed.finish(), 0, resumed.output)
        self.ended(resumed)

    def test_auth_import_login_reset_and_shared_skills(self):
        repo = self.repo("auth-skills")
        binary = repo / "host tools"
        binary.mkdir()
        for cli in ("codex", "claude", "agy"):
            shutil.copyfile("/opt/cluster-test/fixtures/agent.py", binary / cli)
            (binary / cli).chmod(0o755)
        env = dict(os.environ, PATH=str(binary) + ":" + os.environ["PATH"])
        self.addCleanup(self.seed_auth)
        for agent in AGENTS:
            self.cli(repo, "auth", "reset", "--agent", agent)
        self.cli(repo, "auth", "login", "--all", env=env)
        self.cli(repo, "auth", "import", "--all")
        status = self.cli(repo, "auth", "status").stdout
        self.assertIn("store:present", status)
        self.batch(repo, agent="claude")
        source = repo / "skill source/skills/docker-fixture"
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text(
            "---\nname: docker-fixture\ndescription: Offline fixture.\n---\nfirst\n"
        )
        target = CAPSULE / "common/skills/docker-fixture"
        self.addCleanup(shutil.rmtree, target, True)
        self.cli(repo, "skill-install", source.parent.parent)
        (source / "SKILL.md").write_text("second\n")
        self.cli(repo, "skill-install", source.parent.parent)
        self.assertIn("first", (target / "SKILL.md").read_text())
        self.cli(repo, "skill-install", source.parent.parent, "--force")
        self.assertEqual((target / "SKILL.md").read_text(), "second\n")
        self.cli(repo, "sync-claude")
        self.cli(repo, "sync-codex")
        self.cli(repo, "validate")

    def test_overlap_starts_separate_capsule_inside_running_job(self):
        first_repo = self.repo("overlap-first")
        self.options(first_repo, hold=True)
        first = self.assist(first_repo)
        first_run = first.until(b"AGENT_READY:codex:")
        job = (first_run / "live/slurm_job_id.txt").read_text().strip()
        helper = [
            "python3",
            str(CAPSULE / "runtime/agentrun/overlap.py"),
        ]
        listed = command([*helper, "jobs", str(first_repo / ".agent-runs")])
        self.assertEqual(listed.returncode, 0, listed.stderr)
        entry = next(
            line for line in listed.stdout.splitlines() if line.split()[0] == job
        )
        self.assertIn("CPU=1", entry)
        self.assertIn("agentrun=" + first_run.name, entry)
        info = command([*helper, "info", job])
        self.assertEqual(info.stdout.splitlines()[:4], [job, "1", "0", "agent"])
        same = self.session(
            first_repo,
            ["assist", "--overlap", job, "--repo", str(first_repo), "--no-gh-broker"],
        )
        self.assertEqual(same.finish(seconds=30), 1, same.output)
        self.assertIn(b"git worktree", same.output)
        second_repo = self.repo("overlap-second")
        data = Path(tempfile.mkdtemp(prefix="overlap data ", dir="/shared/work"))
        (data / "source.txt").write_text("host data")
        self.options(second_repo, mounts=[{"path": "/overlap-data", "writable": False}])
        second = self.session(
            second_repo,
            [
                "assist",
                "--agent",
                "claude",
                "--overlap",
                job,
                "--repo",
                str(second_repo),
                "--bind",
                f"{data}:/overlap-data:ro",
                "--no-gh-broker",
            ],
        )
        second_run = second.until(b"AGENT_READY:claude:")
        self.assertEqual(second.finish(), 0, second.output)
        self.ended(second)
        self.assertNotEqual(second_run, first_run)
        self.assertEqual((second_run / "live/slurm_job_id.txt").read_text().strip(), job)
        self.assertIn("/overlap-data", (second_run / "apptainer_exec.sh").read_text())
        self.assertNotIn("/overlap-data", (first_run / "apptainer_exec.sh").read_text())
        self.assertTrue((second_repo / "workspace-write.txt").is_file())
        self.archived(second_run)
        # Leaving the extra step keeps the original session and its job.
        self.assertIsNone(first.process.poll(), first.output)
        self.assertTrue((first_run / "home").exists())
        self.assertIn(
            "RUNNING", command(["squeue", "-h", "-j", job, "-o", "%T"]).stdout
        )
        self.assertEqual(command(["scancel", job]).returncode, 0)
        self.assertNotEqual(first.finish(), 0)
        self.ended(first)

    def test_shared_resources_every_parent_and_role(self):
        registry = Path(tempfile.mkdtemp(dir="/shared/work")) / "extensions.json"
        registry.write_text(json.dumps({"extensions": ["/opt/agent-procwatch"]}))
        env = dict(os.environ, AGENTRUN_EXTENSIONS_FILE=str(registry))
        base = self.repo("resource-base")
        self.cli(base, "hold", "start", "--time", "00:10:00")
        job, = command(["squeue", "-h", "--name", "agentrun-hold", "-o", "%A"]).stdout.split()

        def release():
            command(["scancel", job])
            self.wait(lambda: not command(["squeue", "-h", "-j", job, "-o", "%T"]).stdout.strip(), 60)

        self.addCleanup(release)
        for role in ("worker", "orchestrator"):
            sessions = []
            for index, agent in enumerate(AGENTS):
                repo = self.repo("resources-" + agent + "-" + role)
                self.options(repo, cpus=4, resource_peers=index, expected_role=role)
                args = ["assist", "--agent", agent, "--repo", str(repo), "--no-gh-broker", "--role", role]
                session = self.session(repo, args, env=env)
                session.until(("RESERVATION_OK:" + agent).encode(), seconds=75)
                sessions.append((agent, session))

            def all_reserved():
                raw = self.cli(base, "hold", "resources", job, "--json").stdout
                self.assertNotRegex(raw, r"ticket|other-private|/shared|resources-(codex|claude)")
                data = json.loads(raw)
                rows = list(data["steps"].values())
                if (len(rows) == 3 and all(row["memory_reserved"] == 64 * 2**20 for row in rows)
                        and 0 < data["memory_reserved"] < 3 * 64 * 2**20
                        and all(row["processes"] == 1 and row["foreground"] == 0 and row["delegates"] == 0
                                and (row["memory_used"] or 0) > 0 and row["cpu_cores"] is not None for row in rows)):
                    return data
                time.sleep(.6)

            data = self.wait(all_reserved, 30)
            self.assertEqual({r["agent"] for r in data["steps"].values()}, set(AGENTS))
            self.assertIn("RAM", self.cli(base, "hold", "resources").stdout)
            for _, session in sessions:
                (session.repo / "end-sample").touch()
            for agent, session in sessions:
                session.until(("AGENT_READY:" + agent + ":").encode())
                self.assertEqual(session.finish(), 0, session.output)
                self.ended(session)

    def test_hold_job_keeps_sessions_independent_and_runs_batch_inside(self):
        import re

        first_repo = self.repo("hold-first")
        started = self.cli(first_repo, "hold", "start", "--time", "00:08:00")
        self.assertIn("が動き始めました", started.stdout)
        holds = command(["squeue", "-h", "--name", "agentrun-hold", "-o", "%A"]).stdout.split()
        self.assertEqual(len(holds), 1, holds)
        hold = holds[0]

        def release():
            command(["scancel", hold])
            self.wait(lambda: not command(["squeue", "-h", "-j", hold, "-o", "%T"]).stdout.strip(), 60)

        self.addCleanup(release)
        record = command(["scontrol", "show", "job", hold]).stdout
        self.assertIn("NumCPUs=4", record)  # the whole node
        self.assertIn("TimeLimit=00:08:00", record)
        # Sessions go into the hold job without --overlap.
        self.options(first_repo, hold=True, cpus=4)  # sessions share the whole node
        first = self.session(first_repo, ["assist", "--agent", "codex", "--repo", str(first_repo), "--no-gh-broker"])
        first_run = first.until(b"AGENT_READY:codex:")
        self.assertIn(f"確保ジョブ {hold} に載せます".encode(), first.output)
        self.assertEqual((first_run / "live/slurm_job_id.txt").read_text().strip(), hold)
        self.assertTrue((first_run / "live/slurm_step_id.txt").read_text().strip().isdigit())
        # The step is named after the run, and the hold job's comment lists its sessions.
        steps = command(["squeue", "-h", "--steps", "-j", hold, "-o", "%j"]).stdout
        self.assertIn(f"agentrun-{first_run.name}"[:120], steps)
        comment = self.wait(lambda: (lambda c: c if "(codex,interactive)" in c else None)(
            command(["scontrol", "show", "job", hold]).stdout), 60)
        self.assertIn("Comment=agentrun sessions 1:", comment)
        second_repo = self.repo("hold-second")
        self.options(second_repo, cpus=4)
        second = self.session(second_repo, ["assist", "--agent", "claude", "--repo", str(second_repo), "--no-gh-broker"])
        second_run = second.until(b"AGENT_READY:claude:")
        self.assertEqual(second.finish(), 0, second.output)
        self.assertIn("Slurm のステップが閉じ".encode(), second.output)
        self.ended(second)
        self.archived(second_run)
        self.assertEqual((second_run / "live/slurm_job_id.txt").read_text().strip(), hold)
        # Closing one session leaves the hold job and the other session running.
        self.assertIsNone(first.process.poll(), first.output)
        self.assertIn("RUNNING", command(["squeue", "-h", "-j", hold, "-o", "%T"]).stdout)
        # A batch run is queued in the hold job and started there as a step.
        batch_repo = self.repo("hold-batch")
        self.options(batch_repo, cpus=4)
        result = self.cli(batch_repo, "experiment", "--agent", "codex", "--repo", batch_repo, "--no-gh-broker",
                          "--submit", "offline fixture")
        self.assertIn(f"確保ジョブ {hold} に投入しました", result.stdout)
        self.assertIsNone(re.search(r"バッチジョブを投入しました: job", result.stdout))
        def finished():
            # A finished batch run is renamed after its title; follow latest each time.
            run = (batch_repo / ".agent-runs/latest").resolve()
            return run if (run / "live/session_finished.txt").is_file() else None

        batch_run = self.wait(finished, 150)
        diagnostic = (batch_run / "live/slurm.err").read_text() + (batch_run / "live/stderr.log").read_text()
        self.assertEqual(int((batch_run / "live/exit_code.txt").read_text()), 0, diagnostic)
        self.assertEqual((batch_run / "live/slurm_job_id.txt").read_text().strip(), hold)
        self.archived(batch_run)
        self.unlocked(batch_repo)
        status = self.cli(first_repo, "hold", "status").stdout
        self.assertIn(f"job {hold}", status)
        self.assertIn(first_run.name, status)
        ps = self.cli(first_repo, "ps").stdout
        self.assertIn("確保ジョブ。agentrun hold stop で解放", ps)
        # Stopping one session is its step only.
        self.assertIn("確保ジョブとほかのセッションはそのまま", self.cli(first_repo, "hold", "cancel", first_run.name).stdout)
        self.assertNotEqual(first.finish(), 0)
        self.ended(first)
        self.assertIn("RUNNING", command(["squeue", "-h", "-j", hold, "-o", "%T"]).stdout)
        self.assertIn("解放しました", self.cli(first_repo, "hold", "stop", "--yes").stdout)
        self.wait(lambda: not command(["squeue", "-h", "-j", hold, "-o", "%T"]).stdout.strip(), 60)

    def test_sessions_cut_off_by_a_hold_job_resume_in_a_new_one_in_tmux(self):
        repo = self.repo("hold-again")
        self.cli(repo, "hold", "start", "--time", "00:08:00")
        old = command(["squeue", "-h", "--name", "agentrun-hold", "-o", "%A"]).stdout.split()
        self.assertEqual(len(old), 1, old)

        def release_all():
            command(["tmux", "kill-server"])
            for job in command(["squeue", "-h", "--name", "agentrun-hold", "-o", "%A"]).stdout.split():
                command(["scancel", job])
            self.wait(lambda: not command(["squeue", "-h", "--name", "agentrun-hold", "-o", "%A"]).stdout.strip(), 60)

        self.addCleanup(release_all)
        self.options(repo, hold=True, cpus=4)
        first = self.session(repo, ["assist", "--agent", "codex", "--repo", str(repo), "--no-gh-broker"])
        cut = first.until(b"AGENT_READY:codex:")
        # The hold job ends (its time is up, or it is cancelled) under the running session.
        command(["scancel", old[0]])
        self.assertNotEqual(first.finish(), 0, first.output)
        self.ended(first)
        self.wait(lambda: not command(["squeue", "-h", "-j", old[0], "-o", "%T"]).stdout.strip(), 60)
        result = self.cli(repo, "hold", "resume", "--yes", "--no-attach")
        self.assertIn("途中で切れた対話セッション 1 件", result.stdout)
        window = window_name(repo, "codex")
        self.assertIn(f"[{window}]", result.stdout)
        holds = command(["squeue", "-h", "--name", "agentrun-hold", "-o", "%A"]).stdout.split()
        self.assertEqual(len(holds), 1, holds)
        self.assertNotEqual(holds[0], old[0])
        self.assertIn("TimeLimit=00:08:00", command(["scontrol", "show", "job", holds[0]]).stdout)
        # v1.0.2: the windows join agentrun's tmux session, after its shell window.
        windows = command(["tmux", "list-windows", "-t", "=agentrun", "-F", "#{window_name}"]).stdout.splitlines()
        self.assertEqual(windows, ["shell", window])
        pane = self.wait(lambda: (lambda text: text if "RESUME_OK:codex:" in text else None)(
            command(["tmux", "capture-pane", "-p", "-S", "-200", "-t", f"=agentrun:{window}"]).stdout), 120)
        self.assertIn("再開: " + cut.name, pane)
        resumed = (repo / ".agent-runs/latest").resolve()
        self.assertNotEqual(resumed, cut)
        # The window resumed in itself, and says which run it shows (agentrun attach, agentrun ps).
        self.assertEqual(command(["tmux", "show-options", "-wv", "-t", f"=agentrun:{window}",
                                  "@agentrun_run"]).stdout.strip(), str(resumed))
        self.assertEqual((resumed / "live/slurm_job_id.txt").read_text().strip(), holds[0])
        # Run again: the session was resumed already, so nothing is left to resume.
        self.assertIn("再開する対話セッションはありません", self.cli(repo, "hold", "resume", "--yes", "--no-attach",
                                                               "--from", old[0]).stdout)

    def test_stop_all_records_and_stops_everything_then_resume_all_brings_the_session_back(self):
        self.stop_and_resume_all("codex")

    def test_claude_trust_survives_stop_all_and_resume_all(self):
        self.stop_and_resume_all("claude")

    def stop_and_resume_all(self, agent):
        repo = self.repo("stop-all")
        records = Path.home() / ".agentrun/stop-all"
        before = set(records.glob("*.json")) if records.is_dir() else set()

        def release_all():
            command(["tmux", "kill-server"])
            for path in (repo / ".agent-runs").glob("*/live/slurm_job_id.txt"):
                if path.read_text().strip().isdigit():
                    command(["scancel", path.read_text().strip()])
            for job in command(["squeue", "-h", "--name", "agentrun-hold", "-o", "%A"]).stdout.split():
                command(["scancel", job])
            self.wait(lambda: not command(["squeue", "-h", "--name", "agentrun-hold", "-o", "%A"]).stdout.strip(), 60)

        self.addCleanup(release_all)
        # A session in a job of its own (it runs until it is stopped), and a hold job that waits for the
        # node it uses (a hold job takes the whole node): stop-all releases a waiting hold job too.
        # The session ends on SIGTERM, so stopping it does not wait for Slurm's KillWait.
        trust = {"claude_trust": False} if agent == "claude" else {}
        self.options(repo, hold=True, ends_on_term=True, **trust)
        first = self.assist(repo, agent, limit="00:08:00")
        cut = first.until(f"AGENT_READY:{agent}:".encode())
        job = (cut / "live/slurm_job_id.txt").read_text().strip()
        self.assertIn(f"agentrun-{cut.name}"[:120], command(["squeue", "-h", "-j", job, "-o", "%j"]).stdout)
        # stop-all takes only sessions the launcher registered as it started them (no container sees
        # ~/.agentrun/active-runs).
        registry = Path.home() / ".agentrun/active-runs"
        self.assertIn(str(cut.resolve()), {os.path.realpath(link) for link in registry.iterdir()})
        self.cli(repo, "hold", "start", "--no-wait", "--time", "00:08:00")
        holds = command(["squeue", "-h", "--name", "agentrun-hold", "-o", "%A"]).stdout.split()
        self.assertEqual(len(holds), 1, holds)
        plan = self.cli(repo, "stop-all", "--dry-run").stdout
        self.assertIn("確保ジョブ 1 件", plan)
        self.assertIn("専用のジョブで動いている対話セッション 1 件", plan)
        self.assertIn(f"job {job}  {cut.name}", plan)
        self.assertEqual(set(records.glob("*.json")) if records.is_dir() else set(), before)
        # stop-all writes its record, stops both and waits for the session's clean-up (its terminal
        # is read meanwhile, as a person's would be).
        with tempfile.TemporaryFile() as log:
            stopping = subprocess.Popen([str(LAUNCHER), "stop-all", "--yes", "--wait", "300"], cwd=repo,
                                        stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
            self.assertNotEqual(first.finish(240), 0, first.output)
            self.assertEqual(stopping.wait(timeout=300), 0)
            log.seek(0)
            output = log.read().decode("utf-8", errors="replace")
        self.assertIn(f"{cut.name}（job {job}）を止めました", output)
        self.assertIn(f"確保ジョブ {holds[0]} を解放しました", output)
        self.assertIn("後片付けが終わりました", output)
        self.assertIn("agentrun resume-all を実行すると再開します", output)
        self.ended(first)
        for ended in (job, holds[0]):
            self.wait(lambda: not command(["squeue", "-h", "-j", ended, "-o", "%T"]).stdout.strip(), 60)
        record_path, = set(records.glob("*.json")) - before
        record = json.loads(record_path.read_text())
        self.assertEqual([entry["job"] for entry in record["hold_jobs"]], [holds[0]])
        self.assertEqual([(entry["run"], entry["kind"]) for entry in record["sessions"]], [(str(cut), "own")])
        # After the shutdown: the session comes back in a window of agentrun's tmux session, in a
        # job of its own, keeping its conversation while switching from worker to orchestrator.
        self.assertEqual(json.loads((cut / "launch.json").read_text()).get("role", "worker"), "worker")
        if agent == "claude":
            self.assertIn(b"CLAUDE_TRUST_PROMPT", first.output)
            self.assertIn("信頼済み", self.cli(repo, "claude-trust").stdout)
            trust["claude_trust"] = True
        self.options(repo, hold=True, ends_on_term=True, expected_role="orchestrator", **trust)
        result = self.cli(repo, "resume-all", "--role", "orchestrator", "--yes", "--no-attach")
        self.assertIn("[role: orchestrator]", result.stdout)
        window = window_name(repo, agent)
        self.assertIn("専用のジョブで動いていた対話セッション 1 件", result.stdout)
        self.assertIn(f"[{window}]", result.stdout)
        self.assertIn("tmux のセッション agentrun に 1 個の窓を作りました", result.stdout)
        self.assertEqual(command(["squeue", "-h", "--name", "agentrun-hold", "-o", "%A"]).stdout.strip(), "")
        windows = command(["tmux", "list-windows", "-t", "=agentrun", "-F", "#{window_name}"]).stdout.splitlines()
        self.assertEqual(windows, ["shell", window])
        pane = self.wait(lambda: (lambda text: text if f"RESUME_OK:{agent}:" in text else None)(
            command(["tmux", "capture-pane", "-p", "-S", "-200", "-t", f"=agentrun:{window}"]).stdout), 120)
        self.assertIn("再開: " + cut.name, pane)
        if agent == "claude":
            self.assertIn("CLAUDE_TRUST_RESTORED", pane)
        resumed = (repo / ".agent-runs/latest").resolve()
        self.assertNotEqual(resumed, cut)
        self.assertEqual(json.loads((resumed / "launch.json").read_text())["role"], "orchestrator")
        self.assertIn("# Interactive role: orchestrator", (resumed / "container_config/rules.md").read_text())
        before_resume = json.loads((cut / "session.json").read_text())
        after_resume = json.loads((resumed / "session.json").read_text())
        for key in ("session_key", "native_id"):
            self.assertEqual(after_resume[key], before_resume[key])
        new_job = (resumed / "live/slurm_job_id.txt").read_text().strip()
        self.assertNotEqual(new_job, job)
        self.assertIn(f"agentrun-{resumed.name}"[:120], command(["squeue", "-h", "-j", new_job, "-o", "%j"]).stdout)
        self.assertIsNotNone(json.loads(record_path.read_text())["resumed_at"])
        # The record was resumed: going over it again resumes nothing.
        again = self.cli(repo, "resume-all", "--from", record_path, "--dry-run").stdout
        self.assertIn("この記録で再開済みです", again)
        self.assertIn("再開するものはありません", again)

    def test_an_interactive_session_starts_in_a_window_of_agentruns_tmux_session(self):
        import shlex
        repo = self.repo("tmux-window")
        self.options(repo, hold=True)  # the session runs until it is stopped
        env = dict(os.environ, AGENTRUN_TMUX="on")  # the other tests start sessions in place
        self.addCleanup(command, ["tmux", "kill-server"])
        started = subprocess.run(["tmux", "new-session", "-d", "-s", "mine", "-x", "220", "-y", "50", "-c", str(repo)],
                                 env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(started.returncode, 0, started.stderr)
        launch = (f"{shlex.quote(str(LAUNCHER))} assist --agent codex --repo . --mem 512M --cpus 1 "
                  "--time 00:03:00 --no-gh-broker")
        command(["tmux", "send-keys", "-t", "=mine:0", launch, "Enter"])

        def windows():
            return command(["tmux", "list-windows", "-t", "=agentrun", "-F", "#{window_id} #{window_name}"]).stdout.split("\n")

        listed = self.wait(lambda: (lambda lines: lines if len([l for l in lines if l]) == 2 else None)(windows()), 60)
        window, name = listed[1].split(" ", 1)
        self.assertEqual(name, window_name(repo, "codex"))
        self.wait(lambda: "AGENT_READY:codex:" in command(
            ["tmux", "capture-pane", "-p", "-J", "-S", "-200", "-t", window]).stdout, 120)
        run = (repo / ".agent-runs/latest").resolve()
        self.assertEqual(command(["tmux", "show-options", "-wv", "-t", window, "@agentrun_run"]).stdout.strip(), str(run))
        self.assertTrue((run / "home").exists())
        self.assertIn("tmux の窓: agentrun:1", self.cli(repo, "ps").stdout)
        job = (run / "live/slurm_job_id.txt").read_text().strip()
        self.assertTrue(command(["squeue", "-h", "-j", job, "-o", "%T"]).stdout.strip())
        # The shell it was typed in is free again; closing the session's window ends the session and its job,
        # and the launcher still cleans up (the terminal is gone: messages go to live/post_exit.log).
        command(["tmux", "kill-window", "-t", window])
        self.wait(lambda: not (run / "home").exists(), 90)
        self.wait(lambda: not command(["squeue", "-h", "-j", job, "-o", "%T"]).stdout.strip(), 90)
        self.assertIn("一時 home を削除しています", (run / "live/post_exit.log").read_text())
        self.wait(lambda: (run / "live/history_export.json").exists(), 60)
        self.unlocked(repo)

    def test_group_chat_runs_three_overseers_and_a_moderator_in_a_hold_job(self):
        work = Path(tempfile.mkdtemp(prefix="group chat ", dir="/shared/work"))
        extension = work / "agent-groupchat"
        shutil.copytree("/opt/agent-groupchat", extension)
        registry = work / "extensions.json"
        registry.write_text(json.dumps({"extensions": [str(extension)]}))
        shared = work / "shared"
        shared.mkdir()
        env = dict(os.environ, AGENTRUN_SHARED_DIR=str(shared), AGENTRUN_EXTENSIONS_FILE=str(registry))
        workspace = shared / "overseer"
        workspace.mkdir()
        self.options(workspace, group=True, cpus=4)
        self.cli(work, "hold", "start", "--time", "00:10:00", env=env)

        def release_all():
            # Stop the sessions the way the user does, so they clean up (their reader services' /tmp
            # folders) before the hold job goes.
            subprocess.run([str(LAUNCHER), "group", "stop", "--yes"], cwd=work, env=env, capture_output=True, timeout=200)
            command(["tmux", "kill-server"])
            for job in command(["squeue", "-h", "--name", "agentrun-hold", "-o", "%A"]).stdout.split():
                command(["scancel", job])
            self.wait(lambda: not command(["squeue", "-h", "--name", "agentrun-hold", "-o", "%A"]).stdout.strip(), 60)

        self.addCleanup(release_all)
        started = self.cli(work, "group", "start", "--no-attach", env=env)
        self.assertIn("tmux attach -t agentrun-group", started.stdout)
        windows = command(["tmux", "list-windows", "-t", "agentrun-group", "-F", "#{window_name}"]).stdout.split()
        self.assertEqual(windows, ["chat", "claude", "codex", "antigravity"])
        group = next((shared / "groups").iterdir())

        def ready():
            runs = [group / "members" / f"{agent}.run" for agent in ("claude", "codex", "antigravity")]
            if not all(path.exists() for path in runs):
                return False
            # After a resume a member's .run is empty until the new run reports its folder.
            folders = [path.read_text().strip() for path in runs]
            return all(folders) and all((Path(folder) / "live/.agent_stopped_at").exists() for folder in folders)

        self.wait(ready, 240)
        # The user speaks in the input pane (the active pane of the chat window).
        command(["tmux", "send-keys", "-t", "agentrun-group:chat", "-l", "CLUSTER GROUP QUESTION"])
        command(["tmux", "send-keys", "-t", "agentrun-group:chat", "Enter"])

        def concluded():
            lines = [json.loads(line) for line in (group / "chat.jsonl").read_text().splitlines() if line.strip()]
            return lines if any(line["kind"] == "conclusion" for line in lines) else None

        lines = self.wait(concluded, 240)
        said = [(line["who"], line["kind"], line["text"]) for line in lines if line["kind"] != "note"]
        self.assertEqual(said, [
            ("user", "say", "CLUSTER GROUP QUESTION"),
            ("claude", "say", "FIXTURE OPENING BY claude"),
            ("codex", "say", "FIXTURE VIEW FROM codex"),
            ("antigravity", "say", "FIXTURE VIEW FROM antigravity"),
            ("claude", "conclusion", "FIXTURE CONCLUSION BY claude AFTER codex,antigravity"),
        ])
        # Each member is an overseer of the group, which may not send messages; all ran in the hold job.
        hold = command(["squeue", "-h", "--name", "agentrun-hold", "-o", "%A"]).stdout.split()[0]
        for agent in ("claude", "codex", "antigravity"):
            run = Path((group / "members" / f"{agent}.run").read_text().strip())
            self.assertEqual(json.loads((run / "overseer.json").read_text())["group"], str(group))
            self.assertEqual((run / "live/slurm_job_id.txt").read_text().strip(), hold)
            self.assertEqual(len(list((run / "live/inbox/delivered").glob("*.json"))), 2 if agent == "claude" else 1)
        pane = command(["tmux", "capture-pane", "-p", "-S", "-200", "-t", "agentrun-group:chat.0"]).stdout
        self.assertIn("FIXTURE CONCLUSION BY claude", pane)
        shown = self.cli(work, "group", "show", env=env).stdout
        self.assertIn("CLUSTER GROUP QUESTION", shown)
        self.assertIn("【結論】", shown)
        self.assertIn("動いている", self.cli(work, "group", "list", env=env).stdout)
        # Closing the tmux session ends every session; resume brings the group back where it was.
        stopped = subprocess.run([str(LAUNCHER), "group", "stop", "--yes"], cwd=work, env=env, capture_output=True,
                                 text=True, timeout=200)
        self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        self.assertIn("グループを止めました", stopped.stdout)
        self.assertNotIn("後片付けが終わっていない", stopped.stdout)
        first = {agent: (group / "members" / f"{agent}.run").read_text() for agent in ("claude", "codex", "antigravity")}
        for path in first.values():  # each launcher saved the conversation and removed the home
            self.assertFalse((Path(path.strip()) / "home").exists(), path)
            self.assertTrue((Path(path.strip()) / "live/history_export.json").exists(), path)
        self.wait(lambda: not (group / "moderator.alive").exists(), 60)
        self.assertNotEqual(command(["tmux", "has-session", "-t", "=agentrun-group"]).returncode, 0)
        resumed = self.cli(work, "group", "resume", "--no-attach", env=env)
        self.assertIn("tmux attach -t agentrun-group", resumed.stdout)
        self.wait(lambda: all((group / "members" / f"{agent}.run").read_text() != first[agent]
                              for agent in first) and ready(), 240)
        # The resumed sessions' reader services removed the folders the stopped ones left in /tmp.
        def node_folders():
            listed = command(["srun", f"--jobid={hold}", "--overlap", "--ntasks=1", "bash", "-c",
                              "ls -d /tmp/agentrun-overseer.* 2>/dev/null || true"])
            self.assertEqual(listed.returncode, 0, listed.stderr)
            return listed.stdout.split()

        self.wait(lambda: len(node_folders()) == 3, 120)  # one per resumed session, the stopped ones' gone
        command(["tmux", "send-keys", "-t", "agentrun-group:chat", "-l", "SECOND QUESTION"])
        command(["tmux", "send-keys", "-t", "agentrun-group:chat", "Enter"])
        self.wait(lambda: (lambda lines: sum(line["kind"] == "conclusion" for line in lines) == 2)(
            [json.loads(line) for line in (group / "chat.jsonl").read_text().splitlines() if line.strip()]), 240)
        claude = Path((group / "members/claude.run").read_text().strip())
        self.assertIn("_resume-", claude.name)

    def test_validate_doctor_goal_dry_run_smoke_and_run_commands(self):
        repo = self.repo("commands")
        for args in [("validate",), ("doctor", "--all"), ("agents",), ("init-goal",)]:
            self.cli(repo, *args)
        self.cli(repo, "init-goal", expected=2)
        for mode in ("assist", "experiment", "campaign"):
            self.cli(repo, "dry-run", mode, "--show-mounts", "fixture")
        self.assertFalse((repo / ".agent-runs").exists())
        run = self.batch(repo)
        for args in [
            ("status",),
            ("logs",),
            ("list-runs",),
            ("open-run",),
            ("verify-run", run),
            ("resume", "--list"),
        ]:
            self.cli(repo, *args)
        self.cli(repo, "smoke-test", "--mem", "512M", "--submit")
        self.wait(
            lambda: (repo / ".agent-runs/latest/live/exit_code.txt").read_text().strip()
        )
        self.cli(repo, "verify-run", repo / ".agent-runs/latest")


class ImmediateResult(unittest.TextTestResult):
    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err:
            self.stream.write("".join(traceback.format_exception(*err)))


class Runner(unittest.TextTestRunner):
    resultclass = ImmediateResult


# Seconds each test took on a CI runner (2026-12): CLUSTER_TEST_SHARD splits the tests into groups of
# about the same length. A test missing here counts as DEFAULT_SECONDS; a stale figure only makes
# the groups less even, never drops a test.
SECONDS = {
    "test_shared_resources_every_parent_and_role": 65,
    "test_orchestrator_matrix": 120,  # Initial estimate from local Docker with Slurm and Apptainer.
    "test_cross_review_every_provider_cli_mcp_and_central_archive": 112,
    "test_scheduler_timeout_restores_terminal_and_allows_resume_for_every_agent": 75,
    "test_group_chat_runs_three_overseers_and_a_moderator_in_a_hold_job": 62,
    "test_all_agents_all_profiles_real_batch_and_required_outputs": 51,
    "test_hold_job_keeps_sessions_independent_and_runs_batch_inside": 42,
    "test_agent_download_and_installer_failures_allow_retry": 35,
    "test_reviewer_timeout_is_reported_and_worker_continues": 23,
    "test_absent_node_local_ssd_is_not_created_and_run_still_starts": 18,
    "test_stuck_host_finalizer_is_bounded_and_native_history_can_resume": 16,
    "test_missing_peer_auth_does_not_prevent_worker_startup": 16,
    "test_resume_inherits_settings_and_decline_never_submits_a_job": 14,
    "test_interactive_completion_history_preview_and_resume_every_agent": 12,
    "test_overseer_reads_other_projects_through_its_service_on_the_compute_node": 12,
    "test_sessions_cut_off_by_a_hold_job_resume_in_a_new_one_in_tmux": 11,
    # Not measured on a CI runner yet: a session is stopped, cleans up and resumes in a tmux window.
    "test_stop_all_records_and_stops_everything_then_resume_all_brings_the_session_back": 35,
    "test_claude_trust_survives_stop_all_and_resume_all": 35,
    "test_an_interactive_session_starts_in_a_window_of_agentruns_tmux_session": 12,
    "test_interactive_helpers_leave_terminal_quiet_after_exit": 11,
}
DEFAULT_SECONDS = 5


def shard(tests, index, count):
    """The tests of group index (1-based) of count: the longest first, each to the shortest group."""
    groups = [[] for _ in range(count)]
    totals = [0] * count
    for test in sorted(tests, key=lambda t: (-SECONDS.get(t._testMethodName, DEFAULT_SECONDS), t.id())):
        least = totals.index(min(totals))
        groups[least].append(test)
        totals[least] += SECONDS.get(test._testMethodName, DEFAULT_SECONDS)
    return groups[index - 1], totals[index - 1]


def flat(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flat(item)
        else:
            yield item


if __name__ == "__main__":
    wanted = os.environ.get("CLUSTER_TEST_SHARD", "")
    if wanted and len(sys.argv) == 1:
        index, count = (int(part) for part in wanted.split("/"))
        tests, seconds = shard(list(flat(unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__]))),
                               index, count)
        print(f"group {index}/{count}: {len(tests)} tests, about {seconds} s", flush=True)
        result = Runner(verbosity=2).run(unittest.TestSuite(tests))
        sys.exit(0 if result.wasSuccessful() else 1)
    unittest.main(verbosity=2, testRunner=Runner)

