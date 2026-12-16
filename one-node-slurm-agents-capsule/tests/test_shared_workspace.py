import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime/agentrun"))
from shared_workspace import MAX_BYTES, evidence


class Evidence(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name)
        subprocess.run(["git", "init", "-q", folder.name], check=True)
        (self.repo / "unrelated").write_text("keep")
        (self.repo / "target").write_text("original")

    def test_targeted(self):
        paths = ["target", "missing", "a/b"]
        before, data = evidence(self.repo, paths)
        self.assertEqual(data, {"target": b"original"})
        self.assertEqual(before["status"], "?? target\0")
        (self.repo / "missing").write_text("new")
        self.assertNotEqual(before, evidence(self.repo, paths)[0])
        self.assertEqual(evidence(self.repo, [])[0]["hashes"], {})

    def test_parent_logs_use_exact_regular_paths_and_never_alias_private_files(self):
        import os
        import parent_artifact
        from review_snapshot import MAX_FILE
        for name in ("train.log", "slurm-12.out", "job.err", "results/metrics.csv", "outputs/data.tsv",
                     "logs/eval.jsonl"):
            path = self.repo / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"elapsed=12")
            self.assertEqual(parent_artifact.read(self.repo, name), b"elapsed=12")
        for name in ("../train.log", "/tmp/train.log", "logs//eval.jsonl", "logs/./eval.jsonl",
                     "logs/../train.log", r"logs\train.log", ":/train.log"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                parent_artifact.read(self.repo, name)
        for name in (".env.log", ".ssh/key.log", "SECRETS/train.log", "logs/credentials.log", "id_rsa.log",
                     "results/auth.json", "logs/API_KEY.log", "env.pem", "my.csv", "logs/notes.txt",
                     "logs/*.log", "logs/name?.log", "logs/m[12].log", "logs/{a,b}.log"):
            path = self.repo / name
            path.parent.mkdir(exist_ok=True)
            path.write_text("private")
            with self.subTest(name=name), self.assertRaises(ValueError):
                parent_artifact.read(self.repo, name)
        (self.repo / "link.log").symlink_to("train.log")
        (self.repo / "linked").symlink_to("logs")
        os.link(self.repo / "target", self.repo / "hard.log")
        (self.repo / "directory.log").mkdir()
        os.mkfifo(self.repo / "pipe.log")
        with (self.repo / "large.log").open("wb") as f:
            f.truncate(MAX_FILE + 1)
        for name in ("link.log", "linked/eval.jsonl", "hard.log", "directory.log", "pipe.log", "large.log"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                parent_artifact.read(self.repo, name)

    def test_parent_log_checks_the_whole_file_even_on_tail_and_later_pages(self):
        import parent_artifact
        from review_snapshot import digest
        for sample in (b"\xff", b"\0", b"PASSWORD = withheld", b'{"access_token": "withheld"}',
                       b"Authorization: Bearer withheld", b"API_KEY=withheld", b"-----BEGIN PRIVATE KEY-----",
                       b"AWS_SECRET_ACCESS_KEY=withheld", b"https://user:withheld@example.invalid/log"):
            raw = b"x" * (parent_artifact.PAGE - 2) + b"\n" + sample + b"\nElapsed: 5s"
            for args in (dict(), dict(tail=5), dict(offset=parent_artifact.PAGE, sha256=digest(raw))):
                with self.subTest(sample=sample, args=args), self.assertRaises(ValueError) as error:
                    parent_artifact.page(raw, "run.log", **args)
                self.assertNotIn("withheld", str(error.exception))
        self.assertEqual(parent_artifact.page(b"", "job.log", tail=10)["content"], "")

    def test_maximum_scope_audit_manifest_is_line_addressable(self):
        import json
        from unittest.mock import patch
        import safe_files
        import task_review
        from review_snapshot import canonical
        from shared_turn import supply
        paths = [f"{'a'*245}/{'b'*245}/file-{n:02}.txt" for n in range(64)]
        for name in paths:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x")
        snapshot, files = evidence(self.repo, paths)
        with patch.object(safe_files, "write", wraps=safe_files.write) as write:
            task_review.remember(self.repo, snapshot, files)
            task_review.remember(self.repo, snapshot, files)
            write.assert_called_once()
        spec = dict(paths=paths, original=snapshot, expected=snapshot)
        manifest, sections = task_review.inputs(self.repo, spec, snapshot, files)
        self.assertEqual(manifest["unchanged"], paths)
        self.assertEqual(sections["before"], {})
        self.assertGreater(len(canonical(manifest)), 128 * 1024)
        supply(self.repo / "input", manifest, sections)
        raw = (self.repo / "input/manifest.json").read_bytes()
        self.assertEqual(json.loads(raw), manifest)
        self.assertLess(max(map(len, raw.splitlines())), 128 * 1024)
        self.assertTrue(any(line.strip().startswith(b'"target_id":') for line in raw.splitlines()))

    def test_refuse(self):
        (self.repo / "link").symlink_to(self.repo)
        (self.repo / ".gitignore").write_text("ignored\n")
        (self.repo / "big").write_bytes(b"x" * MAX_BYTES)
        for paths in [["link/target"], ["/etc/hosts"], ["../other"], [".env"], [".venv/py"],
                      ["ignored"], ["target", "big"], [".git"], ["."], ["target", "target"]]:
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                evidence(self.repo, paths)

    def test_scoped_publication_preserves_permissions_and_rejects_stale_or_ambiguous_edits(self):
        import threading
        import scoped_edits
        from agent_cli import ProviderError
        target = self.repo / "target"
        target.chmod(0o751)
        paths = ["target", "next"]
        before, files = evidence(self.repo, paths)
        modes = scoped_edits.file_modes(self.repo, paths)
        for old in ("missing", "", "i"):
            with self.assertRaises(ValueError):
                scoped_edits.prepare(paths, files, [dict(path="target", old=old, new="after")])
        changes = scoped_edits.prepare(paths, files, [dict(path="target", old="original", new="after"),
                                                      dict(path="next", old="", new="another")])
        stop = threading.Event()
        args = (self.repo, before, modes, changes, stop, lambda **kw: None)
        target.write_text("external")
        with self.assertRaises(ProviderError):
            scoped_edits.publish(*args)
        self.assertFalse((self.repo / "next").exists())
        self.assertEqual(target.read_text(), "external")
        target.write_text("original")
        stop.set()
        with self.assertRaises(InterruptedError):
            scoped_edits.publish(*args)
        stop.clear()
        scoped_edits.publish(*args)
        self.assertEqual(target.stat().st_mode & 0o777, 0o751)
        self.assertEqual(target.read_text(), "after")
        self.assertEqual((self.repo / "next").read_text(), "another")
        (self.repo / "link").hardlink_to(target)
        with self.assertRaises(ValueError):
            scoped_edits.file_modes(self.repo, ["link"])


class Lease(unittest.TestCase):
    def test_failure_releases_only_matching_call_and_does_not_prove_hooks(self):
        from shared_lease import end_parent_turn, hooks_ready, parent_hook, parent_state
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            payload = dict(tool_name="Bash", tool_input={"command": "pwd"}, session_id="one", tool_use_id="a")
            parent_hook(payload, True, run)
            parent_hook(dict(payload, hook_event_name="PostToolUseFailure", tool_use_id="b"), False, run)
            self.assertIn("active", parent_state(run))
            parent_hook(dict(payload, hook_event_name="PostToolUseFailure"), False, run)
            self.assertFalse(hooks_ready(run))
            parent_hook(payload, True, run)
            end_parent_turn(dict(session_id="other"), run)
            self.assertIn("active", parent_state(run))
            end_parent_turn(dict(session_id="one"), run)
            self.assertNotIn("active", parent_state(run))
            self.assertFalse(hooks_ready(run))

    def test_short_contention_does_not_lose_post_or_fail_child(self):
        import threading
        from shared_lease import child_lease, gate, parent_hook, parent_state
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            payload = dict(tool_name="Bash", tool_input={"command": "pwd"})
            parent_hook(payload, True, run)
            for exclusive in (False, True):
                ready = threading.Event()

                def hold():
                    with gate(run, exclusive):
                        ready.set()
                        threading.Event().wait(.15)

                thread = threading.Thread(target=hold)
                thread.start()
                self.assertTrue(ready.wait(2))
                if exclusive:
                    with child_lease(run, False, threading.Event(), timeout=2):
                        self.assertTrue(parent_state(run)["ready"])
                else:
                    parent_hook(payload, False, run)
                    self.assertNotIn("active", parent_state(run))
                thread.join(2)

    def test_native_reads_survive_last_reader_and_exclude_all_writers(self):
        import threading
        from shared_lease import WorkspaceBusy, child_lease, end_parent_turn, parent_hook
        with tempfile.TemporaryDirectory() as folder:
            run, stop = Path(folder), threading.Event()
            payload = dict(tool_name="Bash", tool_input={"command": "pwd"})
            parent_hook(payload, True, run)
            parent_hook(payload, False, run)
            for name in ("Read", "Glob", "Grep", "read_file"):
                read = dict(tool_name=name, session_id="one", tool_use_id="1", tool_input={"file_path": "a"})
                with child_lease(run, False, stop):
                    parent_hook(read, True, run)
                    parent_hook(dict(read, tool_use_id="2"), True, run)
                    parent_hook(read, False, run)
                for scoped in (True, False):
                    with self.assertRaises(WorkspaceBusy), child_lease(run, not scoped, stop, scoped=scoped, timeout=0):
                        self.fail()
                end_parent_turn(dict(session_id="one"), run)
                with child_lease(run, False, stop, scoped=True):
                    with self.assertRaises(WorkspaceBusy):
                        parent_hook(read, True, run)

    def test_native_post_and_stop_release_markers_during_an_older_service_lookup(self):
        from shared_lease import end_parent_turn, gate, parent_hook
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            read = dict(tool_name="Read", session_id="one", tool_use_id="1", tool_input={"file_path": "a"})
            parent_hook(read, True, run)
            parent_hook(dict(read, tool_use_id="2"), True, run)
            with gate(run, False), gate(run, True, name="native-reads"):
                parent_hook(read, False, run)
                self.assertEqual(len(list((run / "orchestration").glob("reader-*"))), 1)
                end_parent_turn(dict(session_id="one"), run)
                self.assertFalse(any((run / "orchestration").glob("reader-*")))
            shell = dict(tool_name="Bash", tool_input={"command": "pwd"})
            parent_hook(shell, True, run)
            parent_hook(shell, False, run)

    def test_first_matching_foreground_shell_pair_arms_the_parent(self):
        from shared_lease import PROBE, hooks_ready, parent_hook
        for command in ("pwd", "agent-delegate policy", PROBE + "; agent-delegate policy", PROBE + " && pwd"):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as folder:
                run = Path(folder)
                payload = dict(tool_name="Bash", tool_input={"command": command}, tool_use_id="1")
                parent_hook(payload, True, run)
                self.assertFalse(hooks_ready(run))
                parent_hook(dict(payload, tool_use_id="2"), False, run)
                self.assertFalse(hooks_ready(run))
                notice = parent_hook(payload, False, run)
                self.assertIn("hooks_ready=true", notice)
                self.assertTrue(hooks_ready(run))

    def test_hooks_exclude_children_and_keep_control_available(self):
        import threading
        from shared_lease import PROBE, child_lease, parent_hook
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        run = Path(folder.name)
        probe = dict(tool_name="Bash", tool_input={"command": PROBE})
        edit = dict(tool_name="Edit", tool_input={"file_path": "a"})
        stop = threading.Event()
        with self.assertRaises(ValueError), child_lease(run, True, stop):
            self.fail()
        parent_hook(probe, True, run)
        parent_hook(probe, False, run)
        with child_lease(run, False, stop), child_lease(run, False, stop):
            read = dict(tool_name="Read", tool_input={"file_path": "a"})
            parent_hook(read, True, run)
            parent_hook(read, False, run)
            parent_hook(dict(tool_name="Bash", tool_input={"command": "agent-delegate read a"}), True, run)
            artifact = "agent-delegate read-artifact 'results/time 1.log' --tail 500"
            parent_hook(dict(tool_name="Bash", tool_input={"command": artifact}), True, run)
            # A scoped writer shares locks with other scoped writers. It still excludes the parent.
            marker = run / "orchestration/owner-d-writer"
            marker.touch()
            with self.assertRaises(ValueError):
                parent_hook(read, True, run)
            marker.unlink()
            with self.assertRaises(ValueError):
                parent_hook(edit, True, run)
            parent_hook(dict(tool_name="Bash", tool_input={"command": "agent-delegate task-status"}), True, run)
            for command in ("agent-delegate task-wait t-1 t-2", "agent-delegate session-log '調査を依頼'",
                            "agent-delegate list docs/ --recursive", "agent-delegate search '第1章' docs",
                            "agent-delegate process cell64 --tail 50"):
                parent_hook(dict(tool_name="Bash", tool_input={"command": command}), True, run)
            confirm = 'agent-delegate task-control t-1 confirm --message "テスト 3 件成功"'
            parent_hook(dict(tool_name="Bash", tool_input={"command": confirm}), True, run)
            for command in ("agent-delegate policy; touch a", "agent-delegate read a > b", "cat a",
                            artifact + " > x", artifact + "; touch a", artifact + " | cat",
                            "agent-delegate read-artifact $(touch a)", "agent-delegate read-artifact logs/*.log",
                            "agent-delegate session-log 'ok' >> a", "agent-delegate session-log \"$(touch a)\"",
                            "agent-delegate task-wait t-1; touch a", "echo ok >> /runs/live/session_log.md",
                            "agent-delegate list docs/ > result", "agent-delegate process foo && touch a",
                            'agent-delegate search "$(touch a)"', confirm + " > a", confirm + ' "$(touch a)"',
                            confirm + ' "`touch a`"'):
                with self.assertRaises(ValueError):
                    parent_hook(dict(tool_name="Bash", tool_input={"command": command}), True, run)
        parent_hook(edit, True, run)
        parent_hook(probe, False, run)
        with self.assertRaises(ValueError):
            parent_hook(probe, True, run)
        parent_hook(edit, False, run)
        with child_lease(run, True, stop):
            with self.assertRaises(ValueError):
                parent_hook(read, True, run)
            with self.assertRaises(ValueError), child_lease(run, False, stop, timeout=0):
                self.fail()
