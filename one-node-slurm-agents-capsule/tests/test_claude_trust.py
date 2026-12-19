"""Host-only workspace decisions for interactive Claude launches. No credentials or model needed."""

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

RUNTIME = Path(__file__).resolve().parents[1] / "runtime/agentrun"
sys.path.insert(0, str(RUNTIME))

import claude_trust as trust

FLAG = "hasTrustDialogAccepted"


class WorkspaceTrust(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="claude trust ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "host"
        self.home.mkdir()
        environment = patch.dict(os.environ, HOME=str(self.home), PYTHONDONTWRITEBYTECODE="1")
        environment.start()
        self.addCleanup(environment.stop)
        self.repo = self.root / '作業 "one"'
        (self.repo / ".git").mkdir(parents=True)
        self.other = self.root / "elsewhere" / self.repo.name
        (self.other / ".git").mkdir(parents=True)
        self.store = self.home / ".agentrun/claude-trust"
        self.config = self.home / ".agentrun/auth/claude/.claude.json"
        self.config.parent.mkdir(parents=True)
        self.seed = {"theme": "dark", "oauthAccount": {"emailAddress": "private@example.invalid"},
                     "projects": {"/": {FLAG: True}, "/workspace": {FLAG: True, "other": 42},
                                  "/workspace/lib": {FLAG: True}, "/unrelated": {FLAG: True}}}
        self.config.write_text(json.dumps(self.seed))

    def run_dir(self, repo=None, binds=(), agent="claude"):
        repo = str((repo or self.repo).resolve())
        run = Path(tempfile.mkdtemp(dir=self.root))
        (run / "home").mkdir()
        if self.config.is_file():
            shutil.copyfile(self.config, run / "home/.claude.json")
        (run / "session.json").write_text(json.dumps({"agent": agent, "repo": repo}))
        (run / "launch.json").write_text(json.dumps(
            dict(version=1, options={"repo": repo}, binds=list(binds), allow_fuse=False,
                 review_env={}, secrets_file="", gh_env_file="")))
        return run

    def cli(self, *args, cwd=None):
        result = subprocess.run([str(RUNTIME / "agentrun"), "claude-trust", *args],
                                cwd=cwd or self.repo, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def decide(self, run, value=True, project="/workspace"):
        file = run / "home/.claude.json"
        data = trust.config(run)
        data.setdefault("projects", {}).setdefault(project, {})[FLAG] = value
        data.update(private="session-only-secret", theme="light")
        temp = file.with_suffix(".new")
        temp.write_text(json.dumps(data))
        temp.replace(file)

    def trusted(self, run):
        return trust.config(run).get("projects", {}).get("/workspace", {}).get(FLAG) is True

    def approve(self, repo=None):
        repo = repo or self.repo
        run = self.run_dir(repo)
        pending = trust.prepare(run, repo)
        self.assertFalse(self.trusted(run))
        self.decide(run)
        trust.finish(run, pending)
        self.assertIn("信頼済み", self.cli("status", "--repo", repo))

    def test_fresh_run_restores_only_one_bit_and_never_changes_auth(self):
        original = self.config.read_bytes()
        run = self.run_dir()
        pending = trust.prepare(run, self.repo)
        self.assertFalse(self.trusted(run))
        for name in ("/", "/workspace/lib"):
            self.assertNotIn(FLAG, trust.config(run)["projects"][name])
        self.decide(run)
        trust.finish(run, pending)
        shutil.rmtree(run)
        alias = self.root / "alias"
        alias.symlink_to(self.repo)
        run = self.run_dir(alias, binds=["/host/data:/data:ro", "/x:/workspace/data:ro"])
        self.assertIsNone(trust.prepare(run, alias))
        self.assertTrue(self.trusted(run))
        prefs = trust.config(run)
        self.assertEqual(prefs["projects"]["/workspace"], {FLAG: True, "other": 42})
        self.assertEqual(prefs["projects"]["/unrelated"], {FLAG: True})
        self.assertEqual(prefs["theme"], "dark")
        self.assertNotIn("private", prefs)
        self.assertEqual(self.config.read_bytes(), original)
        self.assertFalse((self.home / ".claude.json").exists())
        self.assertEqual(stat.S_IMODE(self.store.stat().st_mode), 0o700)
        for item in self.store.iterdir():
            self.assertEqual(stat.S_IMODE(item.stat().st_mode), 0o600)
            for text in ("session-only-secret", "private@example", str(self.repo), "other"):
                self.assertNotIn(text, item.read_text())

    def test_no_approval_from_cancel_other_project_wrong_type_or_unrelated_agent(self):
        for value in (False, "true", 1, None, {"accepted": True}):
            run = self.run_dir()
            pending = trust.prepare(run, self.repo)
            self.decide(run, value)
            trust.finish(run, pending)
        run = self.run_dir()
        pending = trust.prepare(run, self.repo)
        self.decide(run, project="/workspace/lib")
        trust.finish(run, pending)
        for agent in ("codex", "antigravity"):
            run = self.run_dir(agent=agent)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertIsNone(trust.prepare(run, self.repo))
            self.assertFalse(self.trusted(run))
        self.assertIn("未承認", self.cli())

    def test_same_basename_nested_repo_and_new_checkout_do_not_inherit_trust(self):
        self.approve()
        child = self.repo / "child"
        (child / ".git").mkdir(parents=True)
        for path in (child, self.other):
            run = self.run_dir(path)
            trust.prepare(run, path)
            self.assertFalse(self.trusted(run))
        (self.repo / ".git").rename(self.repo / "old-git")
        (self.repo / ".git").mkdir()
        self.assertIn("未承認", self.cli())
        self.approve()
        self.repo.rename(self.root / "previous")
        (self.repo / ".git").mkdir(parents=True)
        self.assertIn("未承認", self.cli())

    def test_recycled_inodes_and_repointed_worktrees_need_new_approval(self):
        self.approve()
        (self.repo / "draft").write_text("normal change")
        (self.repo / ".git/HEAD").write_text("ref: refs/heads/main\n")
        with patch.dict(os.environ, TZ="America/New_York"):
            self.assertIn("信頼済み", self.cli())
        with patch.object(trust, "birth_times", return_value=b"other birth times"):
            run = self.run_dir()
            self.assertIsNotNone(trust.prepare(run, self.repo))
            self.assertFalse(self.trusted(run))
        shutil.rmtree(self.repo / ".git")
        pointer = self.repo / ".git"
        pointer.write_text("gitdir: ../a/.git/worktrees/one\n")
        self.approve()
        pointer.write_text("gitdir: ../b/.git/worktrees/one\n")
        self.assertIn("未承認", self.cli())

    def test_unknown_birth_times_are_stable_but_a_failed_check_cannot_grant_trust(self):
        with patch.object(trust, "birth_times", return_value=b"-\n-\n"):
            first = self.run_dir()
            pending = trust.prepare(first, self.repo)
            self.decide(first)
            trust.finish(first, pending)
            same = self.run_dir()
            self.assertIsNone(trust.prepare(same, self.repo))
            self.assertTrue(self.trusted(same))
        with patch.object(trust, "birth_times", side_effect=subprocess.TimeoutExpired("stat", 2)):
            run = self.run_dir()
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertIsNone(trust.prepare(run, self.repo))
            self.assertFalse(self.trusted(run))

    def test_decision_cannot_move_to_a_different_host_repo_or_follow_retargeted_links(self):
        link = self.root / "link"
        link.symlink_to(self.repo)
        run = self.run_dir(link)
        pending = trust.prepare(run, link)
        self.decide(run)
        link.unlink()
        link.symlink_to(self.other)
        trust.finish(run, pending)
        for repo in self.repo, self.other:
            self.assertIn("未承認", self.cli("--repo", repo))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(trust.prepare(run, self.other))
        self.assertFalse(self.trusted(run))
        run = self.run_dir()
        pending = trust.prepare(run, self.repo)
        self.decide(run)
        (run / "session.json").write_text(json.dumps(dict(agent="claude", repo=str(self.other))))
        (run / "launch.json").unlink()
        trust.finish(run, pending)
        self.assertIn("信頼済み", self.cli())
        self.assertIn("未承認", self.cli("--repo", self.other))

    def test_overlay_neither_reads_nor_grants_the_underlying_approval(self):
        self.approve()
        for mount in ("/", "/workspace", "/workspace/data/../.git", "/workspace/.claude/settings.json",
                      "/home/sandbox", "/home/sandbox/.claude.json", "/workspace/.mcp.json"):
            for repo in (self.repo, self.other):
                run = self.run_dir(repo, ["/something:" + mount + ":ro"])
                with contextlib.redirect_stderr(io.StringIO()):
                    pending = trust.prepare(run, repo)
                self.assertIsNone(pending)
                self.assertFalse(self.trusted(run))
                self.decide(run)
                trust.finish(run, pending)
        self.assertIn("信頼済み", self.cli())
        self.assertIn("未承認", self.cli("--repo", self.other))

    def test_reset_while_running_beats_late_first_approval_and_previously_trusted_run(self):
        self.approve(self.other)
        first, parallel = self.run_dir(), self.run_dir()
        pending = trust.prepare(first, self.repo)
        concurrent = trust.prepare(parallel, self.repo)
        self.decide(first)
        self.decide(parallel)
        self.assertIn("解除", self.cli("reset"))
        trust.finish(first, pending)
        trust.finish(parallel, concurrent)
        self.assertIn("未承認", self.cli())
        self.approve()
        running = self.run_dir()
        pending = trust.prepare(running, self.repo)
        self.assertTrue(self.trusted(running))
        self.cli("reset", "--repo", self.repo, cwd=self.other)
        self.assertTrue(self.trusted(running))
        trust.finish(running, pending)
        self.assertIn("未承認", self.cli())
        self.assertIn("信頼済み", self.cli(cwd=self.other))
        self.approve()

    def test_missing_seed_empty_folder_and_non_git_checkout(self):
        self.config.unlink()
        (self.repo / ".git").rmdir()
        self.approve()
        run = self.run_dir()
        trust.prepare(run, self.repo)
        self.assertEqual(trust.config(run), {"projects": {"/workspace": {FLAG: True}}})
        self.config.write_text("  \n")
        run = self.run_dir()
        trust.prepare(run, self.repo)
        self.assertTrue(self.trusted(run))
        (self.repo / ".git").write_text("gitdir: /other/project\n")
        self.assertIn("未承認", self.cli())

    def test_untrusted_end_of_session_files_never_grant_approval_or_read_links(self):
        for case in ("link", "hardlink", "parent", "fifo", "bad", "over", "missing"):
            with self.subTest(case=case):
                run = self.run_dir()
                pending = trust.prepare(run, self.repo)
                path = run / "home/.claude.json"
                path.unlink()
                if case == "link":
                    path.symlink_to(self.config)
                elif case == "hardlink":
                    os.link(self.config, path)
                elif case == "parent":
                    path.parent.rmdir()
                    path.parent.symlink_to(self.config.parent)
                elif case == "fifo":
                    os.mkfifo(path)
                elif case == "bad":
                    path.write_text("{secret")
                elif case == "over":
                    path.write_bytes(b" " * 400 + self.config.read_bytes())
                with contextlib.redirect_stderr(io.StringIO()) as error, patch.object(trust, "MAX_CONFIG", 400):
                    trust.finish(run, pending)
                self.assertNotIn("secret", error.getvalue())
                self.assertIn("未承認", self.cli())

    def test_unsafe_cache_falls_back_to_a_prompt_even_with_imported_approval(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.store.symlink_to(outside)
        run = self.run_dir()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(trust.prepare(run, self.repo))
        self.assertFalse(self.trusted(run))
        self.assertFalse(list(outside.iterdir()))


if __name__ == "__main__":
    unittest.main()
