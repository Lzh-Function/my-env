"""Snapshot, work copy, diff, apply and collect for delegations, with real Git in temporary repositories."""

import errno
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import tracemalloc
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime/agentrun"))
import delegate_tree as tree
from delegate_tree import TreeError

PNG = bytes(range(256)) * 4
# A large, incompressible file for the memory-bound tests (the patch base85-encodes it).
LARGE = 16 * 1024 * 1024


def peak_allocation(function, *args, **kwargs):
    """(result, peak bytes allocated by Python while function ran)."""
    tracemalloc.start()
    try:
        result = function(*args, **kwargs)
        return result, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def run_git(repo, *args, env=None, input=None):
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, check=True, env=env, input=input
    )
    return result.stdout


def directory_state(path):
    """Every file under path with its content hash (symlinks by target)."""
    state = {}
    for current, directories, names in os.walk(path):
        for name in names:
            full = Path(current) / name
            relative = str(full.relative_to(path))
            if full.is_symlink():
                state[relative] = "link:" + os.readlink(full)
            else:
                state[relative] = hashlib.sha256(full.read_bytes()).hexdigest()
    return state


class TreeTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="delegate tree ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        # A space and a colon: the alternates variable is colon-separated.
        self.repo = self.root / "work: space"
        self.repo.mkdir()
        self.objects = self.root / "delegation/objects"
        self.work = self.root / "delegation/work"
        run_git(self.repo, "init", "-q", "-b", "main")
        run_git(self.repo, "config", "user.name", "Fixture")
        run_git(self.repo, "config", "user.email", "fixture@example.invalid")
        # Keep the fixtures independent of the developer's mount table.
        mounts = patch.object(tree, "mount_points", return_value=[])
        self.mount_points = mounts.start()
        self.addCleanup(mounts.stop)

    def write(self, relative, content, root=None):
        path = (root or self.repo) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content)
        return path

    def commit(self, message="commit"):
        run_git(self.repo, "add", "-A")
        run_git(self.repo, "commit", "-qm", message)
        return run_git(self.repo, "rev-parse", "HEAD").decode().strip()

    def snapshot_env(self):
        return dict(os.environ, GIT_OBJECT_DIRECTORY=str(self.objects),
                    GIT_ALTERNATE_OBJECT_DIRECTORIES='"{}"'.format(self.repo / ".git/objects"))

    def snapshot_files(self, commit):
        listing = run_git(self.repo, "ls-tree", "-r", "-z", "--full-tree", commit, env=self.snapshot_env())
        files = {}
        for record in filter(None, listing.split(b"\0")):
            info, path = record.split(b"\t", 1)
            mode, _, sha = info.decode().split(" ")
            content = run_git(self.repo, "cat-file", "-p", sha, env=self.snapshot_env()) if mode != "160000" else None
            files[os.fsdecode(path)] = (mode, content)
        return files

    def prepared(self):
        """Snapshot the repository and check it out into the work copy."""
        base = tree.snapshot(self.repo, self.objects)
        tree.checkout(self.repo, self.objects, base, self.work)
        return base


class SnapshotTests(TreeTestCase):
    def test_working_tree_changes_are_captured_without_ignored_or_excluded_files(self):
        self.write(".gitignore", "*.log\nbuild/\n")
        self.write("modified.txt", "old\n")
        self.write("deleted.txt", "gone\n")
        self.write("sub/kept.txt", "kept\n")
        head = self.commit()
        self.write("modified.txt", "new\n")
        (self.repo / "deleted.txt").unlink()
        self.write("untracked.txt", "fresh\n")
        self.write("deep/dir/untracked.py", "x = 1\n")
        self.write("debug.log", "ignored\n")
        self.write("build/out.bin", b"\0ignored")
        self.write(".agentrun.lock", "lock\n")
        self.write(".agent-runs/run/live/status.json", "{}\n")
        (self.repo / "script.sh").write_text("#!/bin/sh\n")
        (self.repo / "script.sh").chmod(0o755)
        commit = tree.snapshot(self.repo, self.objects)
        files = self.snapshot_files(commit)
        self.assertEqual(
            sorted(files),
            [".gitignore", "deep/dir/untracked.py", "modified.txt", "script.sh", "sub/kept.txt", "untracked.txt"],
        )
        self.assertEqual(files["modified.txt"], ("100644", b"new\n"))
        self.assertEqual(files["script.sh"][0], "100755")
        parent = run_git(self.repo, "rev-parse", commit + "^", env=self.snapshot_env()).decode().strip()
        self.assertEqual(parent, head)
        author = run_git(self.repo, "log", "-1", "--format=%an <%ae>", commit, env=self.snapshot_env())
        self.assertEqual(author.decode().strip(), "agentrun-delegate <agentrun-delegate@invalid>")

    def test_tracked_excluded_paths_are_removed(self):
        self.write("code.py", "x = 1\n")
        self.write(".agent-runs/tracked.txt", "should not travel\n")
        self.commit()
        files = self.snapshot_files(tree.snapshot(self.repo, self.objects))
        self.assertEqual(sorted(files), ["code.py"])

    def test_private_paths_are_never_copied(self):
        # The work copy is another provider's working directory; credentials stay out of it, as in
        # cross-review's snapshot (review_snapshot.private), tracked or not.
        self.write("code.py", "x = 1\n")
        self.write("config/.env.example", "TRACKED=1\n")
        self.commit()
        secrets = [".envrc", ".netrc", "auth.json", "deploy.pem", "app.env", "gcp-credentials.json",
                   "secrets/db_password.txt", ".kube/config", "sub/.claude/settings.local.json",
                   ".delegate/codex/auth.json", "node_modules/pkg/index.js", "pkg/__pycache__/m.pyc"]
        for name in secrets:
            self.write(name, "SYNTHETIC_SECRET\n")
        self.write("src/secretary.py", "kept = 1\n")
        excluded = []
        commit = tree.snapshot(self.repo, self.objects, excluded)
        files = self.snapshot_files(commit)
        self.assertEqual(sorted(files), ["code.py", "src/secretary.py"])
        # Only the tracked private path is reported (.env* matches the example file too).
        self.assertEqual(excluded, ["config/.env.example"])

    def test_untracked_private_paths_keep_the_history(self):
        self.write("code.py", "x = 1\n")
        head = self.commit()
        self.write("secrets/token.txt", "SYNTHETIC_SECRET\n")
        self.write("node_modules/pkg/index.js", "x\n")
        excluded = []
        commit = tree.snapshot(self.repo, self.objects, excluded)
        self.assertEqual(excluded, [])
        self.assertEqual(sorted(self.snapshot_files(commit)), ["code.py"])
        parent = run_git(self.repo, "rev-parse", commit + "^", env=self.snapshot_env()).decode().strip()
        self.assertEqual(parent, head)

    def test_tracked_private_paths_are_reported_and_cut_the_history(self):
        # A tracked private file would show up as a removed file in `git show HEAD` or `git log -p`
        # of the work copy if the snapshot kept HEAD as its parent.
        self.write("code.py", "x = 1\n")
        self.write(".env", "API_KEY=SYNTHETIC_TRACKED_SECRET\n")
        self.write(".claude/commands/review.md", "SYNTHETIC_TRACKED_SECRET\n")
        self.write(".claude/settings.json", "{}\n")
        self.write("tests/fixtures/server.key", "SYNTHETIC_TRACKED_SECRET\n")
        self.commit("first")
        self.write("code.py", "x = 2\n")
        self.commit("second")
        self.write("secrets/untracked.txt", "SYNTHETIC_UNTRACKED_SECRET\n")
        excluded = ["kept"]
        base = tree.snapshot(self.repo, self.objects, excluded)
        self.assertEqual(excluded, ["kept", ".claude", ".env", "tests/fixtures/server.key"])
        self.assertEqual(sorted(self.snapshot_files(base)), ["code.py"])
        tree.checkout(self.repo, self.objects, base, self.work)
        self.assertEqual(run_git(self.work, "rev-list", "--count", "HEAD"), b"1\n")
        for args in (["show", "HEAD"], ["log", "-p", "--all"], ["log", "--stat", "HEAD"]):
            output = run_git(self.work, *args)
            self.assertNotIn(b"SYNTHETIC", output, args)
            self.assertNotIn(b".env", output, args)
        self.assertEqual(sorted(os.listdir(self.work)), [".git", "code.py"])

    def test_tracked_private_paths_leave_no_object_of_the_parent_in_the_work_copy(self):
        # Without the parent's object store as an alternate, an older commit named in a task (`git
        # show <sha>`, `git diff <sha>`) and a dump of every object find nothing of the private files.
        self.write("code.py", "x = 1\n")
        self.write(".env", "API_KEY=SYNTHETIC_TRACKED_SECRET\n")
        self.write("secrets/old.txt", "SYNTHETIC_DELETED_SECRET\n")
        first = self.commit("first")
        (self.repo / "secrets/old.txt").unlink()
        self.write("code.py", "x = 2\n")
        second = self.commit("second")
        self.write("pending.txt", "uncommitted\n")
        private_blobs = {run_git(self.repo, "rev-parse", f"{first}:{name}").decode().strip()
                         for name in (".env", "secrets/old.txt")}
        before = directory_state(self.repo / ".git")
        excluded = []
        base = tree.snapshot(self.repo, self.objects, excluded)
        self.assertEqual(excluded, [".env"])
        tree.checkout(self.repo, self.objects, base, self.work)
        alternates = (self.work / ".git/objects/info/alternates").read_text().splitlines()
        self.assertEqual(alternates, [f'"{self.objects}"'])
        for old in (first, second):
            for args in (["cat-file", "-e", old], ["show", old, "--", ".env"], ["diff", old, "HEAD", "--stat"]):
                result = subprocess.run(["git", "-C", str(self.work), *args], capture_output=True, check=False)
                self.assertNotEqual(result.returncode, 0, args)
                self.assertNotIn(b"SYNTHETIC", result.stdout, args)
        fsck = subprocess.run(["git", "-C", str(self.work), "fsck", "--unreachable", "--no-reflogs"],
                              capture_output=True, check=True)
        listed = run_git(self.work, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)")
        for blob in private_blobs:
            self.assertNotIn(blob.encode(), fsck.stdout + fsck.stderr)
            self.assertNotIn(blob.encode(), listed)
        self.assertNotIn(first.encode(), listed)
        self.assertNotIn(b"SYNTHETIC", run_git(self.work, "cat-file", "--batch-all-objects", "--batch"))
        # Every object of the snapshot is there: diff and apply work as with the parent's store.
        self.assertEqual(run_git(self.work, "status", "--porcelain"), b"")
        self.write("code.py", "x = 3\n", root=self.work)
        self.write("added.txt", "by the delegate\n", root=self.work)
        result = tree.diff(self.work, base)
        self.assertEqual(sorted(f["path"] for f in result["files"]), ["added.txt", "code.py"])
        tree.apply(self.repo, result["patch"], base, self.objects)
        self.assertEqual((self.repo / "code.py").read_text(), "x = 3\n")
        self.assertEqual((self.repo / "added.txt").read_text(), "by the delegate\n")
        self.assertEqual(directory_state(self.repo / ".git"), before)

    def test_without_tracked_private_paths_the_whole_history_stays_visible(self):
        # The fast path: the work copy borrows the parent's objects, so every commit stays readable,
        # including a private file committed once and deleted since (as for anyone with the repository).
        self.write("code.py", "x = 1\n")
        self.write(".env", "API_KEY=SYNTHETIC_DELETED_SECRET\n")
        first = self.commit("first")
        (self.repo / ".env").unlink()
        self.write("code.py", "x = 2\n")
        second = self.commit("second")
        excluded = []
        base = tree.snapshot(self.repo, self.objects, excluded)
        self.assertEqual(excluded, [])
        tree.checkout(self.repo, self.objects, base, self.work)
        self.assertEqual(run_git(self.work, "rev-list", "HEAD").decode().split(), [base, second, first])
        self.assertIn(b"SYNTHETIC_DELETED_SECRET", run_git(self.work, "show", first, "--", ".env"))
        self.write("code.py", "x = 3\n", root=self.work)
        tree.apply(self.repo, tree.diff(self.work, base)["patch"], base, self.objects)
        self.assertEqual((self.repo / "code.py").read_text(), "x = 3\n")

    def test_excluded_must_be_a_list(self):
        self.write("code.py", "x = 1\n")
        with self.assertRaises(TypeError):
            tree.snapshot(self.repo, self.objects, excluded=())

    def test_unborn_head(self):
        self.write("first.txt", "hello\n")
        self.write("dir/second.txt", "world\n")
        commit = tree.snapshot(self.repo, self.objects)
        files = self.snapshot_files(commit)
        self.assertEqual(sorted(files), ["dir/second.txt", "first.txt"])
        parents = run_git(self.repo, "log", "-1", "--format=%P", commit, env=self.snapshot_env())
        self.assertEqual(parents.strip(), b"")
        tree.checkout(self.repo, self.objects, commit, self.work)
        self.assertEqual((self.work / "first.txt").read_text(), "hello\n")

    def test_unborn_head_copies_objects_the_parent_store_already_holds(self):
        # A parentless snapshot never borrows the parent's store, so a blob that is already there (and
        # that hash-object therefore does not write again) is copied into the snapshot's own store.
        self.write("first.txt", "hello\n")
        run_git(self.repo, "hash-object", "-w", "first.txt")
        run_git(self.repo, "hash-object", "-w", "--stdin", input=b"SYNTHETIC_DANGLING\n")
        commit = tree.snapshot(self.repo, self.objects)
        tree.checkout(self.repo, self.objects, commit, self.work)
        self.assertEqual((self.work / "first.txt").read_text(), "hello\n")
        self.assertEqual((self.work / ".git/objects/info/alternates").read_text().splitlines(),
                         [f'"{self.objects}"'])
        self.assertNotIn(b"SYNTHETIC", run_git(self.work, "cat-file", "--batch-all-objects", "--batch"))

    def test_unborn_head_without_files(self):
        commit = tree.snapshot(self.repo, self.objects)
        self.assertEqual(self.snapshot_files(commit), {})

    def test_binary_symlink_and_unusual_names(self):
        self.write("image.png", PNG)
        self.commit()
        self.write("image.png", PNG[::-1])
        os.symlink("image.png", self.repo / "alias.png")
        names = ["new\nline.txt", 'quote"d.txt', "back\\slash.txt", "tab\tname.txt", "日本語.txt"]
        for name in names:
            self.write(name, name + "\n")
        os.mkfifo(self.repo / "pipe")
        files = self.snapshot_files(tree.snapshot(self.repo, self.objects))
        self.assertEqual(files["image.png"], ("100644", PNG[::-1]))
        self.assertEqual(files["alias.png"], ("120000", b"image.png"))
        for name in names:
            self.assertEqual(files[name], ("100644", (name + "\n").encode()))
        self.assertNotIn("pipe", files)

    def test_file_replaced_by_directory(self):
        self.write("thing", "a file\n")
        self.commit()
        (self.repo / "thing").unlink()
        self.write("thing/inside.txt", "now a folder\n")
        files = self.snapshot_files(tree.snapshot(self.repo, self.objects))
        self.assertEqual(sorted(files), ["thing/inside.txt"])

    def test_nested_repository_is_not_captured(self):
        self.write("code.py", "x = 1\n")
        self.commit()
        nested = self.repo / "vendor/lib"
        nested.mkdir(parents=True)
        run_git(nested, "init", "-q")
        self.write("vendor/lib/file.txt", "nested\n")
        self.assertEqual(sorted(self.snapshot_files(tree.snapshot(self.repo, self.objects))), ["code.py"])

    def test_mount_points_inside_the_repository_are_excluded(self):
        self.write("code.py", "x = 1\n")
        self.write("data/mnt/tracked.txt", "tracked under a mount\n")
        self.commit()
        self.write("data/mnt/untracked.txt", "untracked under a mount\n")
        self.write("data/other.txt", "kept\n")
        self.mount_points.return_value = ["data/mnt"]
        files = self.snapshot_files(tree.snapshot(self.repo, self.objects))
        self.assertEqual(sorted(files), ["code.py", "data/other.txt"])
        self.mount_points.assert_called_with(self.repo.resolve())

    def test_parent_git_directory_is_not_written(self):
        self.write("a.txt", "a\n")
        self.write("b.txt", "b\n")
        self.commit()
        self.write("a.txt", "changed\n")
        self.write("c.txt", "untracked\n")
        # Make the index stat-dirty, so a status that may write would refresh it.
        os.utime(self.repo / "b.txt", ns=(1, 1))
        before = directory_state(self.repo / ".git")
        base = self.prepared()
        tree.fingerprint(self.repo)
        self.write("b.txt", "edited by the delegate\n", root=self.work)
        self.write("d.txt", "added by the delegate\n", root=self.work)
        result = tree.diff(self.work, base)
        tree.apply(self.repo, result["patch"], base, self.objects, tree=result["tree"])
        self.assertEqual(directory_state(self.repo / ".git"), before)
        self.assertEqual((self.repo / "d.txt").read_text(), "added by the delegate\n")
        self.assertTrue(any((self.objects).rglob("*")))

    def test_sha256_repository_round_trip(self):
        repo = self.root / "sha256"
        repo.mkdir()
        run_git(repo, "init", "-q", "--object-format=sha256")
        self.write("gone.txt", "gone\n", root=repo)
        self.write("kept.txt", "kept\n", root=repo)
        run_git(repo, "add", "-A")
        run_git(repo, "-c", "user.name=F", "-c", "user.email=f@x.invalid", "commit", "-qm", "base")
        (repo / "gone.txt").unlink()
        base = tree.snapshot(repo, self.objects)
        self.assertEqual(len(base), 64)
        tree.checkout(repo, self.objects, base, self.work)
        self.assertFalse((self.work / "gone.txt").exists())
        self.write("kept.txt", "changed\n", root=self.work)
        result = tree.diff(self.work, base)
        self.assertEqual([f["path"] for f in result["files"]], ["kept.txt"])
        tree.apply(repo, result["patch"], base, self.objects)
        self.assertEqual((repo / "kept.txt").read_text(), "changed\n")

    def test_not_a_repository(self):
        plain = self.root / "plain"
        plain.mkdir()
        with self.assertRaises(TreeError) as caught:
            tree.snapshot(plain, self.objects)
        self.assertEqual(caught.exception.kind, "not_git")
        (self.repo / "sub").mkdir()
        with self.assertRaises(TreeError) as caught:
            tree.snapshot(self.repo / "sub", self.objects)
        self.assertEqual(caught.exception.kind, "not_git")

    def test_objects_inside_the_repository_are_refused(self):
        with self.assertRaises(TreeError) as caught:
            tree.snapshot(self.repo, self.repo / ".git/delegate-objects")
        self.assertEqual(caught.exception.kind, "snapshot_failed")

    def test_tree_error_is_a_value_error_with_a_known_kind(self):
        self.assertTrue(issubclass(TreeError, ValueError))
        with self.assertRaises(ValueError):
            TreeError("nonsense", "x")


class MountInfoTests(unittest.TestCase):
    MOUNTINFO = (
        "22 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
        "2018 1867 8:0 /li/env /work\\040space rw,nosuid master:841 - ext4 /dev/sda rw\n"
        "2032 2018 8:0 /li/env/.agent-runs/r/view /work\\040space/.agent-runs ro,nosuid master:841 - ext4 /dev/sda rw\n"
        "2047 2032 8:0 /li/env/a /work\\040space/.agent-runs/r/artifacts ro master:841 - ext4 /dev/sda rw\n"
        "2050 2018 0:50 / /work\\040space/data/scratch\\011tab rw - tmpfs tmpfs rw\n"
        "2051 1 0:51 / /work\\040space2/x rw - tmpfs tmpfs rw\n"
        "2052 1 0:52 / /elsewhere rw shared:3 master:4 - nfs server:/export rw\n"
    )

    def test_parses_mount_points_inside_the_repository(self):
        with patch("os.path.realpath", return_value="/work space"):
            self.assertEqual(
                tree.mount_points("/work space", self.MOUNTINFO),
                [".agent-runs", ".agent-runs/r/artifacts", "data/scratch\ttab"],
            )

    def test_bytes_and_real_mountinfo(self):
        with patch("os.path.realpath", return_value="/elsewhere"):
            self.assertEqual(tree.mount_points("/elsewhere", self.MOUNTINFO.encode()), [])
        # The live table parses without error.
        self.assertIsInstance(tree.mount_points("/"), list)

    def test_malformed_line(self):
        with self.assertRaises(TreeError) as caught:
            tree.mount_points("/work", "1 2 3:4 / /work/x rw\n")
        self.assertEqual(caught.exception.kind, "snapshot_failed")


class CheckoutDiffTests(TreeTestCase):
    def setUp(self):
        super().setUp()
        self.write(".gitignore", "*.log\n")
        self.write("keep.txt", "keep\n")
        self.write("edit.txt", "line 1\nline 2\n")
        self.write("remove.txt", "remove\n")
        self.write("move.txt", "a stable body that git will detect as renamed\n" * 4)
        self.write("swap.txt", "becomes a link\n")
        self.write("image.png", PNG)
        self.commit()
        self.write("pending.txt", "uncommitted in the parent\n")

    def test_checkout_creates_detached_copy_with_alternates(self):
        base = self.prepared()
        self.assertEqual((self.work / "pending.txt").read_text(), "uncommitted in the parent\n")
        self.assertEqual(run_git(self.work, "rev-parse", "HEAD").decode().strip(), base)
        detached = subprocess.run(["git", "-C", str(self.work), "symbolic-ref", "-q", "HEAD"], capture_output=True,
                                  check=False)
        self.assertEqual(detached.returncode, 1)
        alternates = (self.work / ".git/objects/info/alternates").read_text().splitlines()
        self.assertEqual(alternates, [f'"{self.objects}"', '"{}"'.format((self.repo / ".git/objects").resolve())])
        self.assertEqual(run_git(self.work, "status", "--porcelain"), b"")
        self.assertEqual(tree.diff(self.work, base)["files"], [])
        # No hook templates are copied into the work copy.
        self.assertFalse((self.work / ".git/hooks").exists())

    def test_checkout_refuses_an_existing_work_copy(self):
        base = tree.snapshot(self.repo, self.objects)
        self.work.mkdir(parents=True)
        with self.assertRaises(TreeError) as caught:
            tree.checkout(self.repo, self.objects, base, self.work)
        self.assertEqual(caught.exception.kind, "snapshot_failed")
        with self.assertRaises(TreeError):
            tree.checkout(self.repo, self.objects, "HEAD", self.root / "other")

    def test_checkout_ignores_conversion_attributes(self):
        self.write(".gitattributes", "*.txt text eol=crlf\n")
        base = self.prepared()
        self.assertEqual((self.work / "keep.txt").read_bytes(), b"keep\n")
        self.assertEqual(tree.diff(self.work, base)["files"], [])

    def test_diff_reports_every_kind_of_change(self):
        base = self.prepared()
        index_before = (self.work / ".git/index").read_bytes()
        self.write("edit.txt", "line 1\nline 2 changed\n", root=self.work)
        (self.work / "remove.txt").unlink()
        (self.work / "move.txt").rename(self.work / "moved.txt")
        (self.work / "swap.txt").unlink()
        os.symlink("keep.txt", self.work / "swap.txt")
        self.write("image.png", PNG[::-1], root=self.work)
        self.write("added/new.txt", "new\n", root=self.work)
        self.write("noise.log", "ignored\n", root=self.work)
        self.write(".agentrun.lock", "excluded\n", root=self.work)
        self.write(".agent-runs/x.txt", "excluded\n", root=self.work)
        result = tree.diff(self.work, base)
        files = {f["path"]: f for f in result["files"]}
        self.assertEqual(files["edit.txt"]["status"], "modified")
        self.assertEqual(files["remove.txt"]["status"], "deleted")
        self.assertEqual(files["moved.txt"]["status"], "renamed")
        self.assertEqual(files["moved.txt"]["old_path"], "move.txt")
        self.assertEqual(files["swap.txt"]["status"], "type_changed")
        self.assertTrue(files["swap.txt"]["symlink"])
        self.assertEqual(files["image.png"]["status"], "modified")
        self.assertTrue(files["image.png"]["binary"])
        self.assertFalse(files["edit.txt"]["binary"])
        self.assertEqual(files["added/new.txt"]["status"], "added")
        self.assertIsNone(files["added/new.txt"]["old_path"])
        self.assertEqual(set(files), {"edit.txt", "remove.txt", "moved.txt", "swap.txt", "image.png",
                                      "added/new.txt"})
        patch_text = result["patch"]
        self.assertIn(b"diff --git a/edit.txt b/edit.txt", patch_text)
        self.assertIn(b"GIT binary patch", patch_text)
        self.assertNotIn(b".agentrun.lock", patch_text)
        self.assertNotIn(b".agent-runs", patch_text)
        self.assertNotIn(b"noise.log", patch_text)
        self.assertNotIn(b"\x1b[", patch_text)
        self.assertEqual(run_git(self.work, "cat-file", "-t", result["tree"]).strip(), b"tree")
        self.assertEqual((self.work / ".git/index").read_bytes(), index_before)
        self.assertEqual(run_git(self.work, "diff", "--cached", "--name-only"), b"")
        self.assertFalse(list((self.work / ".git").glob("agentrun-diff-*")))

    def test_diff_streams_the_patch_to_a_file(self):
        base = self.prepared()
        self.write("edit.txt", "line 1\nline 2 changed\n", root=self.work)
        self.write("model.bin", os.urandom(LARGE), root=self.work)
        target = self.root / "result.patch"
        result, peak = peak_allocation(tree.diff, self.work, base, patch_file=target)
        self.assertNotIn("patch", result)
        self.assertLess(peak, LARGE // 4, "the patch was held in memory")
        content = target.read_bytes()
        self.assertGreater(len(content), LARGE)
        self.assertEqual(result["patch_file"], str(target))
        self.assertEqual(result["patch_size"], len(content))
        self.assertEqual(result["patch_sha256"], hashlib.sha256(content).hexdigest())
        self.assertFalse((self.root / "result.patch.tmp").exists())
        in_memory = tree.diff(self.work, base)
        self.assertEqual(in_memory["patch"], content)
        self.assertEqual(in_memory["files"], result["files"])
        self.assertEqual(sorted(f["path"] for f in result["files"]), ["edit.txt", "model.bin"])
        self.assertFalse(list((self.work / ".git").glob("agentrun-diff-*")))
        del content, in_memory
        tree.apply(self.repo, target.read_bytes(), base, self.objects, tree=result["tree"])
        self.assertEqual((self.repo / "model.bin").read_bytes(), (self.work / "model.bin").read_bytes())

    def test_diff_rejects_a_bad_base(self):
        self.prepared()
        with self.assertRaises(TreeError) as caught:
            tree.diff(self.work, "0" * 40)
        self.assertEqual(caught.exception.kind, "diff_failed")


class PartialDiffTests(TreeTestCase):
    def test_a_partial_diff_leaves_no_object_behind(self):
        self.write("tracked.txt", "tracked\n")
        self.commit()
        base = self.prepared()
        work_objects = self.work / ".git/objects"
        before = directory_state(work_objects)
        self.write("grown.bin", os.urandom(4096), root=self.work)
        partial = tree.diff(self.work, base, patch_file=self.root / "partial.patch", unless="base")
        self.assertIn(b"grown.bin", (self.root / "partial.patch").read_bytes())
        self.assertEqual([entry["path"] for entry in partial["files"]], ["grown.bin"])
        self.assertEqual(directory_state(work_objects), before)
        self.assertEqual(tree.diff(self.work, base, unless=partial["tree"]), {"tree": partial["tree"], "unchanged": True})
        self.assertEqual(directory_state(work_objects), before)
        # The final patch keeps its objects, as before; its tree is the one the partial diff saw.
        self.assertEqual(tree.diff(self.work, base)["tree"], partial["tree"])
        # In place, neither the snapshot's objects nor the repository's are written.
        objects = self.root / "in-place/objects"
        snapshot = tree.snapshot(self.repo, objects)
        self.write("grown.bin", os.urandom(4096))
        stores = directory_state(objects), directory_state(self.repo / ".git/objects")
        partial = tree.diff(self.repo, snapshot, objects=objects, unless="base")
        self.assertEqual([entry["path"] for entry in partial["files"]], ["grown.bin"])
        self.assertEqual((directory_state(objects), directory_state(self.repo / ".git/objects")), stores)


class ApplyTests(TreeTestCase):
    def setUp(self):
        super().setUp()
        self.write("one.txt", "one\n")
        self.write("two.txt", "two\n")
        self.write("image.png", PNG)
        self.commit()

    def delegate(self, changes):
        self.base = self.prepared()
        for relative, content in changes.items():
            if content is None:
                (self.work / relative).unlink()
            else:
                self.write(relative, content, root=self.work)
        result = tree.diff(self.work, self.base)
        self.tree = result["tree"]
        return result["patch"]

    def apply(self, patch_bytes):
        """The patch applied to the repository from the base of the last delegate() (or prepared())."""
        return tree.apply(self.repo, patch_bytes, self.base, self.objects)

    def test_apply_writes_the_working_tree_only(self):
        head = run_git(self.repo, "rev-parse", "HEAD")
        index = (self.repo / ".git/index").read_bytes()
        patch_bytes = self.delegate({"two.txt": "two changed\n", "three.txt": "three\n", "image.png": PNG[:100],
                                     "one.txt": None})
        result = self.apply(patch_bytes)
        self.assertTrue(result["applied"])
        self.assertEqual(sorted(result["files"]), ["image.png", "one.txt", "three.txt", "two.txt"])
        self.assertEqual((self.repo / "two.txt").read_text(), "two changed\n")
        self.assertEqual((self.repo / "three.txt").read_text(), "three\n")
        self.assertEqual((self.repo / "image.png").read_bytes(), PNG[:100])
        self.assertFalse((self.repo / "one.txt").exists())
        self.assertEqual(run_git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual((self.repo / ".git/index").read_bytes(), index)

    def test_apply_rename_reports_both_paths(self):
        body = "a body long enough to be detected as a rename\n" * 5
        self.write("long.txt", body)
        self.commit()
        base = self.base = self.prepared()
        (self.work / "long.txt").rename(self.work / "renamed.txt")
        patch_bytes = tree.diff(self.work, base)["patch"]
        self.assertIn(b"rename from long.txt", patch_bytes)
        self.assertEqual(self.apply(patch_bytes)["files"], ["long.txt", "renamed.txt"])
        self.assertEqual((self.repo / "renamed.txt").read_text(), body)

    def test_conflict_applies_nothing(self):
        patch_bytes = self.delegate({"one.txt": "one by the delegate\n", "two.txt": "two by the delegate\n"})
        self.write("two.txt", "two by the parent meanwhile\n")
        with self.assertRaises(TreeError) as caught:
            self.apply(patch_bytes)
        self.assertEqual(caught.exception.kind, "conflict")
        self.assertIn("two.txt", str(caught.exception))
        self.assertEqual((self.repo / "one.txt").read_text(), "one\n")
        self.assertEqual((self.repo / "two.txt").read_text(), "two by the parent meanwhile\n")

    def test_added_file_that_already_exists_conflicts(self):
        patch_bytes = self.delegate({"new.txt": "from the delegate\n"})
        self.write("new.txt", "from the parent\n")
        with self.assertRaises(TreeError) as caught:
            self.apply(patch_bytes)
        self.assertEqual(caught.exception.kind, "conflict")

    def test_symlink_created_by_the_delegate_is_refused(self):
        base = self.base = self.prepared()
        os.symlink("/etc/passwd", self.work / "link")
        patch_bytes = tree.diff(self.work, base)["patch"]
        with self.assertRaises(TreeError) as caught:
            self.apply(patch_bytes)
        self.assertEqual(caught.exception.kind, "unsafe_patch")
        self.assertFalse(os.path.lexists(self.repo / "link"))

    def test_unsafe_patches_are_refused(self):
        def added(path, header_path=None):
            header_path = header_path or path
            return (
                f"diff --git a/{header_path} b/{header_path}\nnew file mode 100644\nindex 0000000..e69de29\n"
                f"--- /dev/null\n+++ b/{header_path}\n@@ -0,0 +1 @@\n+x\n"
            ).encode()

        cases = {
            "git directory": added(".git/hooks/pre-commit"),
            "nested git directory": added("sub/.GIT/config"),
            "lock file": added(".agentrun.lock"),
            "runs folder": added(".agent-runs/run/live/status.json"),
            "parent path": b"--- a/x\n+++ b/../outside.txt\n@@ -0,0 +1 @@\n+x\n",
            "symlink": (
                b"diff --git a/link b/link\nnew file mode 120000\nindex 0000000..1234567\n"
                b"--- /dev/null\n+++ b/link\n@@ -0,0 +1 @@\n+/etc/passwd\n\\ No newline at end of file\n"
            ),
            "submodule": (
                b"diff --git a/sub b/sub\nnew file mode 160000\nindex 0000000..1234567\n"
                b"--- /dev/null\n+++ b/sub\n@@ -0,0 +1 @@\n+Subproject commit " + b"1" * 40 + b"\n"
            ),
            "mode change to symlink": (
                b"diff --git a/one.txt b/one.txt\nold mode 100644\nnew mode 120000\n"
            ),
            "rename out of git": (
                b"diff --git a/.git/config b/moved\nsimilarity index 100%\n"
                b"rename from .git/config\nrename to moved\n"
            ),
            "quoted rename": (
                b'diff --git "a/.git/x\\ty" b/moved\nsimilarity index 100%\n'
                b'rename from ".git/x\\ty"\nrename to moved\n'
            ),
        }
        self.base = self.prepared()
        before = directory_state(self.repo)
        for name, patch_bytes in cases.items():
            with self.subTest(name), self.assertRaises(TreeError) as caught:
                self.apply(patch_bytes)
            self.assertEqual(caught.exception.kind, "unsafe_patch", name)
        self.assertEqual(directory_state(self.repo), before)

    def test_patch_under_a_mount_point_is_refused(self):
        self.base = self.prepared()
        self.mount_points.return_value = ["data/mnt"]
        patch_bytes = (b"diff --git a/data/mnt/f b/data/mnt/f\nnew file mode 100644\nindex 0000000..e69de29\n"
                       b"--- /dev/null\n+++ b/data/mnt/f\n@@ -0,0 +1 @@\n+x\n")
        with self.assertRaises(TreeError) as caught:
            self.apply(patch_bytes)
        self.assertEqual(caught.exception.kind, "unsafe_patch")

    def test_apply_does_not_run_the_repository_clean_or_smudge_filter(self):
        # A clean filter that replaces the content, as git-lfs clean does; every run leaves a mark.
        marker = self.root / "filter-ran"
        for name in ("clean", "smudge"):
            run_git(self.repo, "config", "filter.ptr." + name,
                    f"sh -c 'cat >/dev/null; echo {name} >>\"$0\"; echo pointer' '{marker}'")
        self.write(".gitattributes", "*.bin filter=ptr\n")
        self.commit()
        # The parent's file holds the smudged (raw) bytes; the snapshot hashes them unfiltered.
        self.write("data.bin", b"raw bytes v1\n")
        if marker.exists():
            marker.unlink()
        patch_bytes = self.delegate({"data.bin": b"raw bytes v2\n", "plain.bin": b"new raw\n"})
        self.assertFalse(marker.exists())
        result = self.apply(patch_bytes)
        self.assertEqual(sorted(result["files"]), ["data.bin", "plain.bin"])
        self.assertEqual((self.repo / "data.bin").read_bytes(), b"raw bytes v2\n")
        self.assertEqual((self.repo / "plain.bin").read_bytes(), b"new raw\n")
        self.assertFalse(marker.exists(), "a filter configured by the repository ran")

    def test_apply_does_not_convert_line_endings(self):
        self.write(".gitattributes", "*.txt text eol=crlf\n")
        self.commit()
        # The working tree holds CRLF (the checked-out form); the patch is made from those raw bytes.
        self.write("crlf.txt", b"first\r\nsecond\r\n")
        self.write("lf.txt", b"kept as LF\n")
        patch_bytes = self.delegate({"crlf.txt": b"first\r\nsecond changed\r\n", "lf.txt": b"kept as LF v2\n",
                                     "new.txt": b"added\n"})
        self.apply(patch_bytes)
        self.assertEqual((self.repo / "crlf.txt").read_bytes(), b"first\r\nsecond changed\r\n")
        self.assertEqual((self.repo / "lf.txt").read_bytes(), b"kept as LF v2\n")
        self.assertEqual((self.repo / "new.txt").read_bytes(), b"added\n")

    def test_private_files_created_by_the_delegate_are_left_out_and_listed(self):
        base = self.prepared()
        self.write("two.txt", "two changed\n", root=self.work)
        self.write(".env", "API_KEY=SYNTHETIC\n", root=self.work)
        self.write("secrets/token", "SYNTHETIC\n", root=self.work)
        self.write("secrets/more/token", "SYNTHETIC\n", root=self.work)
        self.write("pkg/__pycache__/m.pyc", b"\0SYNTHETIC", root=self.work)
        result = tree.diff(self.work, base)
        self.assertEqual([f["path"] for f in result["files"]], ["two.txt"])
        self.assertEqual(result["excluded"], [".env", "pkg/__pycache__", "secrets"])
        self.assertNotIn(b"SYNTHETIC", result["patch"])
        tree.apply(self.repo, result["patch"], base, self.objects)
        self.assertEqual((self.repo / "two.txt").read_text(), "two changed\n")
        self.assertFalse((self.repo / ".env").exists())

    def test_patch_that_adds_a_private_path_is_refused(self):
        def added(path):
            return (f"diff --git a/{path} b/{path}\nnew file mode 100644\nindex 0000000..587be6b\n"
                    f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+x\n").encode()

        self.base = self.prepared()
        before = directory_state(self.repo)
        for path in (".envrc", "deploy/.netrc", "secrets/token", "keys/server.pem", ".delegate/codex/auth.json",
                     "config/.env.local"):
            with self.subTest(path), self.assertRaises(TreeError) as caught:
                self.apply(added(path))
            self.assertEqual(caught.exception.kind, "unsafe_patch")
            self.assertIn("private path", str(caught.exception))
        rename = b"diff --git a/one.txt b/.envrc\nsimilarity index 100%\nrename from one.txt\nrename to .envrc\n"
        with self.assertRaises(TreeError) as caught:
            self.apply(rename)
        self.assertEqual(caught.exception.kind, "unsafe_patch")
        self.assertEqual(directory_state(self.repo), before)
        # An ordinary name that only contains a private word is applied.
        self.apply(added("src/secretary.py"))
        self.assertEqual((self.repo / "src/secretary.py").read_text(), "x\n")

    def test_apply_does_not_write_beyond_a_symlinked_folder(self):
        self.base = self.prepared()
        outside = self.root / "outside"
        outside.mkdir()
        os.symlink(outside, self.repo / "linkdir")
        patch_bytes = (b"diff --git a/linkdir/x b/linkdir/x\nnew file mode 100644\nindex 0000000..587be6b\n"
                       b"--- /dev/null\n+++ b/linkdir/x\n@@ -0,0 +1 @@\n+x\n")
        with self.assertRaises(TreeError) as caught:
            self.apply(patch_bytes)
        self.assertEqual(caught.exception.kind, "conflict")
        self.assertEqual(list(outside.iterdir()), [])

    def test_empty_and_garbage_patches(self):
        self.base = self.prepared()
        with self.assertRaises(TreeError) as caught:
            self.apply(b"")
        self.assertEqual(caught.exception.kind, "apply_failed")
        with self.assertRaises(TreeError) as caught:
            self.apply(b"this is not a patch\n")
        self.assertEqual(caught.exception.kind, "apply_failed")
        with self.assertRaises(TypeError):
            self.apply("text")


LINES = "".join(f"line {n}\n" for n in range(1, 13))


class ThreeWayApplyTests(TreeTestCase):
    """apply() decides file by file between the base, the delegation's result and the working tree now."""

    def setUp(self):
        super().setUp()
        self.write("story.txt", LINES)
        self.write("other.txt", "other\n")
        self.write("image.png", PNG)
        self.write("sub/only.txt", "only\n")
        self.commit()

    def delegate(self, changes):
        """Snapshot, let the "delegate" change the work copy (None deletes, a callable is called with the work
        copy) and diff it; the patch."""
        self.base = self.prepared()
        for relative, content in changes.items():
            if content is None:
                (self.work / relative).unlink()
            elif callable(content):
                content(self.work)
            else:
                self.write(relative, content, root=self.work)
        result = tree.diff(self.work, self.base)
        self.tree = result["tree"]
        return result["patch"]

    def apply(self, patch_bytes):
        return tree.apply(self.repo, patch_bytes, self.base, self.objects, tree=self.tree)

    def conflict(self, patch_bytes):
        before = directory_state(self.repo)
        with self.assertRaises(TreeError) as caught:
            self.apply(patch_bytes)
        self.assertEqual(caught.exception.kind, "conflict", caught.exception)
        self.assertEqual(directory_state(self.repo), before, "a conflict wrote something")
        self.assertEqual(self.leftovers(), [])
        return caught.exception

    def leftovers(self):
        return sorted(str(p.relative_to(self.repo)) for p in self.repo.rglob(tree.APPLY_TEMPORARY + "*"))

    def test_clean_apply_takes_the_delegates_files(self):
        patch_bytes = self.delegate({"story.txt": LINES + "line 13\n", "new/deep/file.txt": "new\n",
                                     "other.txt": None})
        result = self.apply(patch_bytes)
        self.assertEqual(result, {"applied": True, "files": ["new/deep/file.txt", "other.txt", "story.txt"],
                                  "merged": []})
        self.assertEqual((self.repo / "story.txt").read_text(), LINES + "line 13\n")
        self.assertEqual((self.repo / "new/deep/file.txt").read_text(), "new\n")
        self.assertFalse(os.path.lexists(self.repo / "other.txt"))
        self.assertEqual(self.leftovers(), [])

    def test_leftovers_of_an_interrupted_apply_stay_out_of_the_trees_and_stop_the_next_apply_beside_them(self):
        self.write(".gitignore", "build/\n")
        self.commit()
        fingerprint = tree.fingerprint(self.repo)
        # What a crash midway through an apply leaves: a temporary file, a backup and a folder set aside (with
        # its backups), here and in an ignored folder; and a file that only looks like one.
        leftovers = ["sub/" + tree.APPLY_TEMPORARY + "0123456789ab.orig", tree.APPLY_TEMPORARY + "abcdef012345.tmp",
                     tree.APPLY_TEMPORARY + "00112233aabb.dir/" + tree.APPLY_TEMPORARY + "445566778899.orig",
                     "build/" + tree.APPLY_TEMPORARY + "fedcba987654.tmp"]
        for relative in leftovers:
            self.write(relative, "left\n")
        self.assertEqual(tree.fingerprint(self.repo), fingerprint)
        self.write(tree.APPLY_TEMPORARY + "notes.txt", "mine\n")
        before = directory_state(self.repo)

        def delegate(work):
            self.assertEqual(tree.copy_ignored(self.repo, work)["files"], 0)
            self.write("sub/" + tree.APPLY_TEMPORARY + "999999999999.tmp", "made by the delegate\n", root=work)

        patch_bytes = self.delegate({"sub/only.txt": "changed\n", "story.txt": LINES + "line 13\n",
                                     "copied": delegate})
        self.assertEqual(sorted(path for path in directory_state(self.work) if not path.startswith(".git/")),
                         [tree.APPLY_TEMPORARY + "notes.txt", ".gitignore", "image.png", "other.txt", "story.txt",
                          "sub/" + tree.APPLY_TEMPORARY + "999999999999.tmp", "sub/only.txt"])
        self.assertNotIn(tree.APPLY_TEMPORARY.encode() + b"9", patch_bytes)
        self.assertEqual(sorted(f["path"] for f in tree.diff(self.work, self.base)["files"]),
                         ["story.txt", "sub/only.txt"])
        with self.assertRaises(TreeError) as caught:
            self.apply(patch_bytes)
        self.assertEqual(caught.exception.kind, "apply_failed")
        message = str(caught.exception)
        self.assertIn("3 file(s) or folder(s) left by an earlier apply", message)
        for relative in (leftovers[0], leftovers[1], tree.APPLY_TEMPORARY + "00112233aabb.dir"):
            self.assertIn(json.dumps(relative), message)
        self.assertNotIn("build/", message)  # not beside a file the patch changes
        self.assertNotIn("notes.txt", message)
        self.assertIn("Restore or remove them first", message)
        self.assertEqual(directory_state(self.repo), before)
        # Once they are gone (one in a folder the patch does not touch may stay), the patch applies.
        for relative in leftovers[:3]:
            (self.repo / relative).unlink()
        (self.repo / (tree.APPLY_TEMPORARY + "00112233aabb.dir")).rmdir()
        self.assertEqual(self.apply(patch_bytes)["files"], ["story.txt", "sub/only.txt"])
        self.assertEqual((self.repo / "sub/only.txt").read_text(), "changed\n")
        self.assertEqual(self.leftovers(), [tree.APPLY_TEMPORARY + "notes.txt",
                                            "build/" + tree.APPLY_TEMPORARY + "fedcba987654.tmp"])

    def test_a_file_the_parent_edited_meanwhile_is_kept(self):
        patch_bytes = self.delegate({"story.txt": LINES + "line 13\n"})
        self.write("other.txt", "edited by the parent\n")
        self.assertEqual(self.apply(patch_bytes)["merged"], [])
        self.assertEqual((self.repo / "other.txt").read_text(), "edited by the parent\n")
        self.assertEqual((self.repo / "story.txt").read_text(), LINES + "line 13\n")

    def test_non_overlapping_edits_of_one_file_are_merged_keeping_its_mode(self):
        patch_bytes = self.delegate({"story.txt": LINES.replace("line 10\n", "line 10 by the delegate\n")})
        self.write("story.txt", LINES.replace("line 2\n", "line 2 by the parent\n"))
        os.chmod(self.repo / "story.txt", 0o640)
        result = self.apply(patch_bytes)
        self.assertEqual((result["files"], result["merged"]), (["story.txt"], ["story.txt"]))
        self.assertEqual((self.repo / "story.txt").read_text(),
                         LINES.replace("line 2\n", "line 2 by the parent\n").replace("line 10\n",
                                                                                     "line 10 by the delegate\n"))
        self.assertEqual(stat_mode(self.repo / "story.txt"), 0o640)
        self.assertEqual(self.leftovers(), [])

    def test_a_merge_keeps_the_raw_bytes(self):
        crlf = LINES.replace("\n", "\r\n").encode()
        self.write(".gitattributes", "*.txt text eol=lf\n")
        self.write("story.txt", crlf)
        self.commit()
        patch_bytes = self.delegate({"story.txt": crlf.replace(b"line 10\r\n", b"line 10 delegate\r\n")})
        self.write("story.txt", crlf.replace(b"line 2\r\n", b"line 2 parent\r\n"))
        self.assertEqual(self.apply(patch_bytes)["merged"], ["story.txt"])
        self.assertEqual((self.repo / "story.txt").read_bytes(),
                         crlf.replace(b"line 2\r\n", b"line 2 parent\r\n").replace(b"line 10\r\n",
                                                                                   b"line 10 delegate\r\n"))

    def test_overlapping_edits_conflict_and_nothing_is_written(self):
        patch_bytes = self.delegate({"story.txt": LINES.replace("line 5\n", "line 5 by the delegate\n"),
                                     "added.txt": "added\n", "other.txt": "other by the delegate\n"})
        self.write("story.txt", LINES.replace("line 5\n", "line 5 by the parent\n"))
        error = self.conflict(patch_bytes)
        self.assertEqual(error.paths, ["story.txt"])
        self.assertIn('"story.txt": the delegate\'s changes overlap those made here', str(error))
        self.assertFalse((self.repo / "added.txt").exists())

    def test_binary_files_changed_on_both_sides_conflict(self):
        patch_bytes = self.delegate({"image.png": PNG[:100]})
        self.write("image.png", PNG[::-1])
        error = self.conflict(patch_bytes)
        self.assertEqual(error.paths, ["image.png"])
        self.assertIn("binary", str(error))
        # Unchanged here, a binary file is simply replaced.
        self.write("image.png", PNG)
        self.assertEqual(self.apply(patch_bytes)["files"], ["image.png"])
        self.assertEqual((self.repo / "image.png").read_bytes(), PNG[:100])

    def test_deletion_and_edit_conflict_both_ways(self):
        patch_bytes = self.delegate({"other.txt": None, "story.txt": LINES + "line 13\n"})
        self.write("other.txt", "edited by the parent\n")
        (self.repo / "story.txt").unlink()
        error = self.conflict(patch_bytes)
        self.assertEqual(error.paths, ["other.txt", "story.txt"])
        self.assertIn('"other.txt": the delegate deleted it, and it changed here', str(error))
        self.assertIn('"story.txt": the delegate changed it, and here it is missing', str(error))

    def test_rename_needs_the_old_file_unchanged(self):
        body = "a body long enough to be detected as a rename\n" * 5
        self.write("long.txt", body)
        self.commit()
        patch_bytes = self.delegate({"long.txt": lambda work: (work / "long.txt").rename(work / "moved.txt")})
        self.assertIn(b"rename from long.txt", patch_bytes)
        self.write("long.txt", body + "and a line by the parent\n")
        self.assertEqual(self.conflict(patch_bytes).paths, ["long.txt"])
        self.write("long.txt", body)
        self.assertEqual(self.apply(patch_bytes)["files"], ["long.txt", "moved.txt"])
        self.assertEqual((self.repo / "moved.txt").read_text(), body)
        self.assertFalse(os.path.lexists(self.repo / "long.txt"))

    def test_a_mode_change_needs_the_file_unchanged(self):
        os.chmod(self.repo / "story.txt", 0o640)  # not tracked by Git: kept as it is
        patch_bytes = self.delegate({"story.txt": lambda work: os.chmod(work / "story.txt", 0o755)})
        self.assertIn(b"new mode 100755", patch_bytes)
        self.write("story.txt", LINES.replace("line 1\n", "line 1 by the parent\n"))
        error = self.conflict(patch_bytes)
        self.assertIn("changed its mode", str(error))
        self.write("story.txt", LINES)
        self.apply(patch_bytes)
        self.assertEqual(stat_mode(self.repo / "story.txt"), 0o750)
        self.assertEqual((self.repo / "story.txt").read_text(), LINES)

    def test_an_added_file_that_appeared_here_conflicts_unless_identical(self):
        patch_bytes = self.delegate({"added.txt": "from the delegate\n"})
        self.write("added.txt", "from the delegate\n")
        self.assertEqual(self.apply(patch_bytes), {"applied": True, "files": ["added.txt"], "merged": []})
        self.write("added.txt", "from the parent\n")
        self.assertIn("a different file is here", str(self.conflict(patch_bytes)))
        (self.repo / "added.txt").unlink()
        (self.repo / "added.txt").mkdir()
        self.assertIn("a folder is here", str(self.conflict(patch_bytes)))

    def test_a_file_can_become_a_folder_and_emptied_folders_go(self):
        patch_bytes = self.delegate({
            "other.txt": lambda work: ((work / "other.txt").unlink(), self.write("other.txt/inner.txt", "in\n",
                                                                                root=work)),
            "sub/only.txt": None})
        self.apply(patch_bytes)
        self.assertEqual((self.repo / "other.txt/inner.txt").read_text(), "in\n")
        self.assertFalse(os.path.lexists(self.repo / "sub"))

    def test_a_folder_can_become_a_file_unless_it_holds_more_than_the_patch_deletes(self):
        def replace(work):
            shutil.rmtree(work / "sub")
            self.write("sub", "now a file\n", root=work)

        self.write("sub/deep/more.txt", "more\n")
        self.commit()
        patch_bytes = self.delegate({"sub": replace})
        self.write("sub/deep/untracked.txt", "kept\n")
        error = self.conflict(patch_bytes)
        self.assertEqual(error.paths, ["sub"])
        self.assertIn("holds more than the files the patch deletes", str(error))
        (self.repo / "sub/deep/untracked.txt").unlink()
        result = self.apply(patch_bytes)
        self.assertEqual(result["files"], ["sub", "sub/deep/more.txt", "sub/only.txt"])
        self.assertEqual((self.repo / "sub").read_text(), "now a file\n")
        self.assertEqual(self.leftovers(), [])

    def test_a_failure_after_a_folder_became_a_file_puts_the_folder_back(self):
        def replace(work):
            shutil.rmtree(work / "sub")
            self.write("sub", "now a file\n", root=work)

        patch_bytes = self.delegate({"sub": replace, "zzz.txt": "last\n"})
        before = directory_state(self.repo)
        place = tree._place

        def failing(root, step, done, object_format):
            if step["path"] == b"zzz.txt":
                raise OSError(errno.ENOSPC, "No space left on device")
            return place(root, step, done, object_format)

        with patch.object(tree, "_place", side_effect=failing), self.assertRaises(TreeError) as caught:
            self.apply(patch_bytes)
        self.assertEqual(caught.exception.kind, "apply_failed")
        self.assertEqual(directory_state(self.repo), before)
        self.assertEqual((self.repo / "sub/only.txt").read_text(), "only\n")
        self.assertEqual(self.leftovers(), [])

    def test_hard_linked_files_can_both_be_changed(self):
        os.link(self.repo / "other.txt", self.repo / "linked.txt")
        patch_bytes = self.delegate({"other.txt": "other by the delegate\n", "linked.txt": "linked by the delegate\n"})
        self.assertEqual(self.apply(patch_bytes)["files"], ["linked.txt", "other.txt"])
        self.assertEqual((self.repo / "other.txt").read_text(), "other by the delegate\n")
        self.assertEqual((self.repo / "linked.txt").read_text(), "linked by the delegate\n")
        self.assertEqual(self.leftovers(), [])

    def test_one_of_two_hard_linked_files_can_be_deleted_and_the_other_changed(self):
        os.link(self.repo / "other.txt", self.repo / "linked.txt")
        patch_bytes = self.delegate({"other.txt": None, "linked.txt": "linked by the delegate\n"})
        self.apply(patch_bytes)
        self.assertFalse(os.path.lexists(self.repo / "other.txt"))
        self.assertEqual((self.repo / "linked.txt").read_text(), "linked by the delegate\n")
        self.assertEqual(self.leftovers(), [])

    def test_a_text_line_that_reads_like_a_submodule_is_applied(self):
        line = "Subproject commit " + "1" * 40 + "\n"
        patch_bytes = self.delegate({"doc.md": "Git prints:\n" + line})
        self.assertIn(b"+" + line.encode(), patch_bytes)
        self.assertEqual(self.apply(patch_bytes), {"applied": True, "files": ["doc.md"], "merged": []})
        self.assertEqual((self.repo / "doc.md").read_text(), "Git prints:\n" + line)

    def test_symlinked_folders_are_never_written_through(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "only.txt").write_text("only\n")
        patch_bytes = self.delegate({"sub/only.txt": "changed by the delegate\n", "linked/new.txt": "new\n"})
        shutil.rmtree(self.repo / "sub")
        os.symlink(outside, self.repo / "sub")
        os.symlink(outside, self.repo / "linked")
        error = self.conflict(patch_bytes)
        self.assertEqual(error.paths, ["linked/new.txt", "sub/only.txt"])
        self.assertIn("a symbolic link is in its path", str(error))
        self.assertEqual(sorted(p.name for p in outside.iterdir()), ["only.txt"])
        self.assertEqual((outside / "only.txt").read_text(), "only\n")

    def test_a_symlink_where_a_file_is_expected_conflicts(self):
        patch_bytes = self.delegate({"other.txt": "changed\n"})
        (self.repo / "other.txt").unlink()
        os.symlink(self.root / "outside.txt", self.repo / "other.txt")
        self.assertIn("here it is a symbolic link", str(self.conflict(patch_bytes)))
        self.assertFalse((self.root / "outside.txt").exists())

    def test_a_file_changed_between_the_check_and_its_replacement_stops_everything(self):
        patch_bytes = self.delegate({"other.txt": None, "added.txt": "added\n", "image.png": PNG[:10],
                                     "story.txt": LINES + "line 13\n", "new/dir/file.txt": "new\n"})
        before = directory_state(self.repo)
        inode = os.stat(self.repo / "image.png").st_ino
        place = tree._place

        def racing(root, step, done, object_format):
            if step["path"] == b"story.txt":  # the last one written: the others are done by now
                self.write("story.txt", LINES.replace("line 1\n", "line 1 meanwhile\n"))
            return place(root, step, done, object_format)

        with patch.object(tree, "_place", side_effect=racing), self.assertRaises(TreeError) as caught:
            self.apply(patch_bytes)
        self.assertEqual((caught.exception.kind, caught.exception.paths), ("conflict", ["story.txt"]))
        self.assertIn("changed after it was checked", str(caught.exception))
        expected = dict(before, **{"story.txt": hashlib.sha256(
            LINES.replace("line 1\n", "line 1 meanwhile\n").encode()).hexdigest()})
        self.assertEqual(directory_state(self.repo), expected)
        self.assertEqual(os.stat(self.repo / "image.png").st_ino, inode)  # the very file, put back
        self.assertFalse(os.path.lexists(self.repo / "new"))
        self.assertEqual(self.leftovers(), [])

    def test_any_failure_midway_undoes_what_was_done(self):
        patch_bytes = self.delegate({"other.txt": None, "added.txt": "added\n", "image.png": PNG[:10],
                                     "story.txt": LINES + "line 13\n", "new/dir/file.txt": "new\n"})
        before = directory_state(self.repo)
        place = tree._place

        def failing(root, step, done, object_format):
            if step["path"] == b"story.txt":
                raise OSError(errno.ENOSPC, "No space left on device")
            return place(root, step, done, object_format)

        with patch.object(tree, "_place", side_effect=failing), self.assertRaises(TreeError) as caught:
            self.apply(patch_bytes)
        self.assertEqual(caught.exception.kind, "apply_failed")
        self.assertIn("nothing was changed", str(caught.exception))
        self.assertEqual(directory_state(self.repo), before)
        self.assertFalse(os.path.lexists(self.repo / "new"))
        self.assertEqual(self.leftovers(), [])

    def test_what_is_applied_comes_from_the_patch_not_the_work_copy(self):
        patch_bytes = self.delegate({"added.txt": "as in the patch\n"})
        self.write("added.txt", "edited in the work copy later\n", root=self.work)
        self.apply(patch_bytes)
        self.assertEqual((self.repo / "added.txt").read_text(), "as in the patch\n")

    def test_a_patch_that_does_not_give_the_recorded_tree_is_refused(self):
        patch_bytes = self.delegate({"added.txt": "added\n"})
        self.tree = run_git(self.repo, "rev-parse", "HEAD^{tree}").decode().strip()
        before = directory_state(self.repo)
        with self.assertRaises(TreeError) as caught:
            self.apply(patch_bytes)
        self.assertEqual(caught.exception.kind, "apply_failed")
        self.assertIn("that the runtime recorded", str(caught.exception))
        self.assertEqual(directory_state(self.repo), before)

    def test_nothing_is_written_to_the_snapshot_or_the_parents_git(self):
        patch_bytes = self.delegate({"story.txt": LINES + "line 13\n", "big.bin": os.urandom(4096)})
        snapshot_before = directory_state(self.objects)
        git_before = directory_state(self.repo / ".git")
        self.apply(patch_bytes)
        self.assertEqual(directory_state(self.objects), snapshot_before)
        self.assertEqual(directory_state(self.repo / ".git"), git_before)
        self.assertEqual(sorted(p.name for p in self.objects.parent.iterdir()), ["objects", "work"])


def stat_mode(path):
    return os.stat(path).st_mode & 0o777


class FingerprintTests(TreeTestCase):
    def setUp(self):
        super().setUp()
        self.write(".gitignore", "*.log\n")
        self.write("code.py", "x = 1\n")
        self.commit()

    def test_changes_are_detected(self):
        first = tree.fingerprint(self.repo)
        self.assertEqual(tree.fingerprint(self.repo), first)
        self.write(".agentrun.lock", "lock\n")
        self.write(".agent-runs/run/live/heartbeat.txt", "beat\n")
        self.assertEqual(tree.fingerprint(self.repo), first)

        self.write("new/untracked.txt", "a\n")
        second = tree.fingerprint(self.repo)
        self.assertNotEqual(second, first)
        self.write("new/untracked.txt", "b\n")  # same size, new content and mtime
        os.utime(self.repo / "new/untracked.txt", ns=(10**18, 10**18))
        third = tree.fingerprint(self.repo)
        self.assertNotEqual(third, second)

        self.write("code.py", "x = 2\n")
        os.utime(self.repo / "code.py", ns=(2 * 10**18, 2 * 10**18))
        fourth = tree.fingerprint(self.repo)
        self.assertNotEqual(fourth, third)
        self.write("code.py", "x = 3\n")
        os.utime(self.repo / "code.py", ns=(3 * 10**18, 3 * 10**18))
        self.assertNotEqual(tree.fingerprint(self.repo), fourth)

        (self.repo / "new/untracked.txt").unlink()
        self.write("code.py", "x = 1\n")
        before_commit = tree.fingerprint(self.repo)
        self.write("other.py", "y = 1\n")
        self.commit()
        self.assertNotEqual(tree.fingerprint(self.repo), before_commit)

    def test_changes_to_ignored_files_are_detected(self):
        # A delegate's script may write ignored outputs or data in /workspace (S6).
        self.write(".gitignore", "*.log\noutputs/\n")
        self.write("outputs/run/model.ckpt", "weights\n")
        self.write("outputs/run/cache/data.bin", "cached\n")
        self.commit()
        first = tree.fingerprint(self.repo)
        self.assertEqual(tree.fingerprint(self.repo), first)
        steps = [
            lambda: self.write("debug.log", "ignored\n"),  # created at the top
            lambda: self.write("outputs/run/new/deep.txt", "new\n"),  # created deep inside an ignored folder
            lambda: self.write("outputs/run/model.ckpt", "clobbered weights\n"),  # overwritten
            lambda: (self.repo / "outputs/run/cache/data.bin").unlink(),  # deleted
            lambda: (self.repo / "outputs/run/model.ckpt").rename(self.repo / "outputs/run/moved.ckpt"),
        ]
        seen = {first}
        for step in steps:
            step()
            current = tree.fingerprint(self.repo)
            self.assertNotIn(current, seen)
            seen.add(current)

    def test_same_size_rewrite_of_an_ignored_file_is_detected(self):
        self.write("debug.log", "aaaa\n")
        os.utime(self.repo / "debug.log", ns=(10**18, 10**18))
        first = tree.fingerprint(self.repo)
        self.write("debug.log", "bbbb\n")
        os.utime(self.repo / "debug.log", ns=(2 * 10**18, 2 * 10**18))
        self.assertNotEqual(tree.fingerprint(self.repo), first)

    def test_mount_points_are_ignored(self):
        first = tree.fingerprint(self.repo)
        self.mount_points.return_value = ["mounted"]
        self.write("mounted/data.bin", "busy\n")
        self.assertEqual(tree.fingerprint(self.repo), first)

    def test_mount_points_inside_ignored_folders_are_ignored(self):
        self.write(".gitignore", "*.log\ndata/\n")
        self.write("data/local.bin", "local\n")
        self.commit()
        self.mount_points.return_value = ["data/mounted"]
        self.write("data/mounted/a.bin", "a\n")
        first = tree.fingerprint(self.repo)
        self.write("data/mounted/b.bin", "busy\n")
        self.write("data/mounted/a.bin", "changed\n")
        self.assertEqual(tree.fingerprint(self.repo), first)
        self.write("data/local.bin", "changed locally\n")
        self.assertNotEqual(tree.fingerprint(self.repo), first)

    def test_a_mount_point_holding_a_repository_is_ignored(self):
        # Git lists a nested repository as its folder even when a pathspec excludes that folder.
        self.write(".gitignore", "*.log\ndata/\n")
        self.commit()
        run_git(self.root, "init", "-q", str(self.repo / "data/mounted"))
        self.mount_points.return_value = ["data/mounted"]
        first = tree.fingerprint(self.repo)
        self.write("data/mounted/new.bin", "busy\n")
        os.utime(self.repo / "data/mounted", ns=(10**18, 10**18))
        self.assertEqual(tree.fingerprint(self.repo), first)

    def test_unborn_repository(self):
        empty = self.root / "empty"
        empty.mkdir()
        run_git(empty, "init", "-q")
        first = tree.fingerprint(empty)
        (empty / "file").write_text("x")
        self.assertNotEqual(tree.fingerprint(empty), first)


class CollectTests(TreeTestCase):
    def setUp(self):
        super().setUp()
        self.work.mkdir(parents=True)
        self.dest = self.root / "outputs"
        outside = self.root / "outside"
        self.write("secret.txt", "outside the work copy\n", root=outside)
        self.write("out/a.txt", "a\n", root=self.work)
        self.write("out/sub/b.csv", "b\n", root=self.work)
        self.write("out/.hidden", "h\n", root=self.work)
        self.write("top.txt", "top\n", root=self.work)
        self.write("deep/x/y/z.csv", "z\n", root=self.work)
        self.write(".git/config", "[core]\n", root=self.work)
        self.write(".agent-runs/r.txt", "excluded\n", root=self.work)
        os.symlink(outside / "secret.txt", self.work / "out/link.txt")
        os.symlink(outside, self.work / "out/linkdir")
        os.symlink(outside, self.work / "linkdir")

    def test_matching_regular_files_are_copied(self):
        copied = tree.collect(self.work, ["out/**", "*.txt", "**/*.csv", "linkdir/*", ".git/*"], self.dest)
        self.assertEqual(sorted(copied), ["deep/x/y/z.csv", "out/.hidden", "out/a.txt", "out/sub/b.csv", "top.txt"])
        self.assertEqual((self.dest / "out/sub/b.csv").read_text(), "b\n")
        self.assertFalse((self.dest / "out/link.txt").exists())
        self.assertFalse((self.dest / "linkdir").exists())
        self.assertFalse((self.dest / ".git").exists())
        # Collecting again replaces the earlier copies.
        self.write("top.txt", "top v2\n", root=self.work)
        tree.collect(self.work, ["top.txt"], self.dest)
        self.assertEqual((self.dest / "top.txt").read_text(), "top v2\n")

    def test_single_star_stays_in_one_folder(self):
        self.assertEqual(tree.collect(self.work, ["out/*"], self.dest), ["out/.hidden", "out/a.txt"])
        self.assertEqual(tree.collect(self.work, [], self.dest), [])

    def test_large_files_are_streamed(self):
        content = os.urandom(LARGE)
        self.write("out/model.bin", content, root=self.work)
        copied, peak = peak_allocation(tree.collect, self.work, ["out/*.bin"], self.dest)
        self.assertEqual(copied, ["out/model.bin"])
        self.assertLess(peak, LARGE // 4, "the file was read whole into memory")
        self.assertEqual((self.dest / "out/model.bin").read_bytes(), content)
        self.assertFalse((self.dest / "out/model.bin.collect-tmp").exists())

    def test_bad_patterns_are_rejected(self):
        for pattern in ["/etc/passwd", "../outside/*", "out/../../x", "", ".", None]:
            with self.subTest(pattern=pattern), self.assertRaises(ValueError):
                tree.collect(self.work, [pattern], self.dest)
        with self.assertRaises(ValueError):
            tree.collect(self.work, "out/*", self.dest)
        with self.assertRaises(ValueError):
            tree.collect(self.work, ["*"], self.work / "inside")
        self.assertFalse(self.dest.exists())


    def test_pruned_folders_are_not_walked(self):
        self.write("mnt/data/x.txt", "mounted\n", root=self.work)
        self.assertEqual(tree.collect(self.work, ["**/*.txt"], self.dest, pruned=("mnt/data", "out")), ["top.txt"])


class ProjectRulesTests(TreeTestCase):
    """project_rules(): the repository's instruction files as the snapshot holds them."""

    def test_rules_come_from_the_snapshot_deduplicated_and_capped(self):
        self.write("CLAUDE.md", "committed\n")
        self.commit()
        self.write("CLAUDE.md", "uncommitted rule\n")  # the snapshot takes the working tree
        (self.repo / "AGENTS.md").symlink_to("CLAUDE.md")
        self.write("GEMINI.md", "x" * (tree.PROJECT_RULES_LIMIT + 10))
        base = tree.snapshot(self.repo, self.objects)
        self.write("CLAUDE.md", "changed after the snapshot\n")
        before = directory_state(self.repo / ".git")
        rules = tree.project_rules(self.repo, self.objects, base)
        self.assertEqual(directory_state(self.repo / ".git"), before)
        self.assertEqual([(r["path"], r["source"], r["same_as"], r["truncated"]) for r in rules],
                         [("CLAUDE.md", "CLAUDE.md", None, False), ("AGENTS.md", "CLAUDE.md", "CLAUDE.md", False),
                          ("GEMINI.md", "GEMINI.md", None, True)])
        self.assertEqual(rules[0]["text"], "uncommitted rule\n")
        self.assertIsNone(rules[1]["text"])
        self.assertEqual((len(rules[2]["text"]), rules[2]["size"]),
                         (tree.PROJECT_RULES_LIMIT, tree.PROJECT_RULES_LIMIT + 10))

    def test_links_out_of_the_tree_private_paths_and_folders_are_left_out(self):
        outside = self.root / "outside.md"
        outside.write_text("OUTSIDE\n")
        (self.repo / "CLAUDE.md").symlink_to(outside)  # absolute: leads outside
        (self.repo / "AGENTS.md").symlink_to("../outside.md")
        self.write(".claude/CLAUDE.md", "PRIVATE\n")
        (self.repo / "GEMINI.md").symlink_to(".claude/CLAUDE.md")  # private: not in the snapshot
        self.write("docs/rules.md", "linked inside\n")
        (self.repo / "loop.md").symlink_to("loop.md")
        self.write("README.md", "readme\n")
        base = tree.snapshot(self.repo, self.objects)
        self.assertEqual(tree.project_rules(self.repo, self.objects, base), [])
        self.assertEqual(tree.project_rules(self.repo, self.objects, base, names=("loop.md", "docs", "missing.md")),
                         [])
        for name in ("CLAUDE.md", "AGENTS.md", "GEMINI.md"):
            (self.repo / name).unlink()
        (self.repo / "CLAUDE.md").symlink_to("docs/rules.md")
        self.write("AGENTS.md/nested.md", "a folder named AGENTS.md\n")
        base = tree.snapshot(self.repo, self.objects)
        rules = tree.project_rules(self.repo, self.objects, base)
        self.assertEqual([(r["path"], r["source"], r["text"]) for r in rules],
                         [("CLAUDE.md", "docs/rules.md", "linked inside\n")])

    def test_a_snapshot_without_history_is_read_from_its_own_objects(self):
        self.write("CLAUDE.md", "rule\n")
        self.write("node_modules/pkg/index.js", "x\n")  # tracked and private: the snapshot has no parent
        self.commit()
        excluded = []
        base = tree.snapshot(self.repo, self.objects, excluded)
        self.assertEqual(excluded, ["node_modules"])
        rules = tree.project_rules(self.repo, self.objects, base)
        self.assertEqual([r["text"] for r in rules], ["rule\n"])
        with self.assertRaises(TreeError):
            tree.project_rules(self.repo, self.root / "missing", base)
        with self.assertRaises(TreeError):
            tree.project_rules(self.repo, self.objects, "HEAD")


class InPlaceDiffTests(TreeTestCase):
    """diff() of the repository itself against its snapshot (an in_place delegation)."""

    def test_the_repository_is_diffed_against_its_snapshot_without_writing_its_git_directory(self):
        self.write(".gitignore", "*.log\n")
        self.write("a.txt", "a\n")
        self.write("b.txt", "b\n")
        self.commit()
        self.write("pending.txt", "uncommitted before the start\n")
        self.write(".env", "TOKEN=before\n")  # private and present before: not the delegate's doing
        private = []
        base = tree.snapshot(self.repo, self.objects, private=private)
        self.assertEqual(private, [".env"])
        self.write("a.txt", "changed in place\n")
        (self.repo / "b.txt").unlink()
        self.write("new/c.txt", "c\n")
        self.write("noise.log", "ignored\n")
        self.write("secrets/key.txt", "made by the delegate\n")
        before = directory_state(self.repo / ".git")
        target = self.root / "delegation/result.patch"
        result = tree.diff(self.repo, base, patch_file=target, objects=self.objects)
        self.assertEqual(directory_state(self.repo / ".git"), before)
        self.assertEqual({f["path"]: f["status"] for f in result["files"]},
                         {"a.txt": "modified", "b.txt": "deleted", "new/c.txt": "added"})
        self.assertEqual(result["excluded"], [".env", "secrets"])
        self.assertFalse(list(self.objects.parent.glob("agentrun-diff-*")))
        # The patch reverts the changes with git apply -R.
        run_git(self.repo, "apply", "-R", str(target))
        self.assertEqual((self.repo / "a.txt").read_text(), "a\n")
        self.assertEqual((self.repo / "b.txt").read_text(), "b\n")
        self.assertFalse((self.repo / "new/c.txt").exists())
        self.assertEqual((self.repo / "pending.txt").read_text(), "uncommitted before the start\n")

    def test_mount_points_are_left_out_and_a_missing_object_folder_fails(self):
        self.write("a.txt", "a\n")
        self.commit()
        base = tree.snapshot(self.repo, self.objects)
        self.write("data/huge.bin", "mounted\n")
        self.write("a.txt", "b\n")
        self.mount_points.return_value = ["data"]
        result = tree.diff(self.repo, base, objects=self.objects)
        self.assertEqual([f["path"] for f in result["files"]], ["a.txt"])
        with self.assertRaises(TreeError) as caught:
            tree.diff(self.repo, base, objects=self.root / "missing")
        self.assertEqual(caught.exception.kind, "diff_failed")


class IgnoredFilesTests(TreeTestCase):
    """copy_ignored(): the files Git ignores, copied into a new work copy (include_ignored)."""

    def setUp(self):
        super().setUp()
        self.write(".gitignore", "data/\n*.log\nbuild/\n.venv/\nlinks/\nkeys/\n")
        self.write("code.py", "x = 1\n")
        self.commit()
        self.outside = self.root / "outside"
        self.write("secret.txt", "outside the repository\n", root=self.outside)

    def test_ignored_files_are_copied_but_private_paths_and_outward_links_are_not(self):
        self.write("data/train.csv", "a,b\n")
        self.write("data/sub/big.bin", os.urandom(1024))
        self.write("run.log", "log\n")
        script = self.write("build/tool.sh", "#!/bin/sh\n")
        script.chmod(0o750)
        os.utime(self.repo / "data/train.csv", ns=(1_000_000_000, 1_000_000_000))
        self.write(".venv/lib/site.py", "cache\n")
        self.write("keys/server.key", "private\n")
        (self.repo / "links").mkdir()
        os.symlink("../data/train.csv", self.repo / "links/inside.csv")
        os.symlink(self.outside / "secret.txt", self.repo / "links/outside.txt")
        os.symlink("../../outside/secret.txt", self.repo / "links/climbs.txt")
        os.mkfifo(self.repo / "data/pipe")
        base = self.prepared()
        result = tree.copy_ignored(self.repo, self.work)
        self.assertEqual((self.work / "data/train.csv").read_text(), "a,b\n")
        self.assertEqual((self.work / "data/sub/big.bin").read_bytes(), (self.repo / "data/sub/big.bin").read_bytes())
        self.assertEqual((self.work / "run.log").read_text(), "log\n")
        self.assertEqual(os.stat(self.work / "build/tool.sh").st_mode & 0o777, 0o750)
        self.assertEqual(os.stat(self.work / "data/train.csv").st_mtime_ns, 1_000_000_000)
        self.assertEqual(os.readlink(self.work / "links/inside.csv"), "../data/train.csv")
        for path in (".venv", "keys", "links/outside.txt", "links/climbs.txt", "data/pipe"):
            self.assertFalse(os.path.lexists(self.work / path), path)
        self.assertEqual(result["files"], 5)
        self.assertEqual(result["bytes"], 4 + 1024 + 4 + 10)
        reasons = {entry["path"]: entry["reason"] for entry in result["skipped_paths"]}
        self.assertEqual(result["skipped"], len(reasons))
        # Git does not list special files such as the pipe at all.
        self.assertEqual(set(reasons), {".venv", "keys/server.key", "links/outside.txt", "links/climbs.txt"})
        self.assertIn("private", reasons[".venv"])
        self.assertIn("outside the work copy", reasons["links/outside.txt"])
        # Ignored files never enter the patch.
        self.assertEqual(tree.diff(self.work, base)["files"], [])
        self.assertEqual(sorted(result["paths"]), [b"build/tool.sh", b"data/sub/big.bin", b"data/train.csv",
                                                   b"links/inside.csv", b"run.log"])

    def test_copied_ignored_files_stay_out_of_the_patch_when_the_copy_no_longer_ignores_them(self):
        self.write("data/big.bin", os.urandom(64))
        base = self.prepared()
        copied = tree.copy_ignored(self.repo, self.work)["paths"]
        (self.work / ".gitignore").write_text("")  # the delegate un-ignores them
        self.write("data/new.csv", "made by the delegate\n", root=self.work)
        changes = tree.diff(self.work, base, ignored=frozenset(copied))
        self.assertEqual([f["path"] for f in changes["files"]], [".gitignore", "data/new.csv"])
        self.assertNotIn(b"big.bin", changes["patch"])
        # A partial patch (unless) leaves them out too.
        self.assertEqual(tree.diff(self.work, base, unless=changes["tree"], ignored=frozenset(copied)),
                         {"tree": changes["tree"], "unchanged": True})

    def test_a_link_in_the_work_copy_never_leads_a_copy_out(self):
        self.write("build/out.txt", "built\n")
        self.write("data/x.txt", "x\n")
        base = tree.snapshot(self.repo, self.objects)
        tree.checkout(self.repo, self.objects, base, self.work)
        os.symlink(self.outside, self.work / "build")  # as if the checkout held a link there
        result = tree.copy_ignored(self.repo, self.work)
        self.assertEqual(sorted(os.listdir(self.outside)), ["secret.txt"])
        self.assertEqual([e["path"] for e in result["skipped_paths"]], ["build/out.txt"])
        self.assertEqual((self.work / "data/x.txt").read_text(), "x\n")
        self.assertEqual(result["files"], 1)

    def test_a_source_folder_that_is_a_link_is_not_followed(self):
        os.symlink(self.outside, self.repo / "data")
        self.write("cache2/ok.txt", "ok\n")
        (self.repo / ".gitignore").write_text("data\ncache2/\n")
        self.commit("ignore data")
        self.prepared()
        result = tree.copy_ignored(self.repo, self.work)
        self.assertFalse(os.path.lexists(self.work / "data"))
        self.assertEqual((self.work / "cache2/ok.txt").read_text(), "ok\n")
        self.assertEqual([e["path"] for e in result["skipped_paths"]], ["data"])

    def test_large_files_are_streamed_and_a_cancel_stops_the_copy(self):
        content = os.urandom(LARGE)
        self.write("data/model.bin", content)
        self.prepared()
        result, peak = peak_allocation(tree.copy_ignored, self.repo, self.work)
        self.assertLess(peak, LARGE // 4, "the file was read whole into memory")
        self.assertEqual((result["files"], result["bytes"]), (1, LARGE))
        cancelled = threading.Event()
        cancelled.set()
        with self.assertRaises(InterruptedError):
            tree.copy_ignored(self.repo, self.work, cancelled)

    def test_mount_points_and_agentrun_files_are_left_out_and_listings_are_capped(self):
        self.write("data/mnt/x.txt", "mounted\n")
        self.write(".agentrun.lock", "lock\n")
        for number in range(tree.IGNORED_LISTED + 5):
            os.symlink("/nowhere", self.repo / "data" / f"link{number:03}")
        self.mount_points.return_value = ["data/mnt"]
        self.prepared()
        result = tree.copy_ignored(self.repo, self.work)
        self.assertFalse((self.work / "data/mnt").exists())
        self.assertFalse((self.work / ".agentrun.lock").exists())
        self.assertEqual(result["skipped"], tree.IGNORED_LISTED + 5)
        self.assertEqual(len(result["skipped_paths"]), tree.IGNORED_LISTED)


class IntegrityTests(TreeTestCase):
    """integrity(): the Git, agent and instruction files of a work folder, hashed without following links."""

    def changes(self, before, after):
        return [(c["path"], c["change"]) for c in tree.delegate_config.changes(before, after)]

    def test_sensitive_files_at_the_top_and_instruction_files_at_any_depth(self):
        self.write("README.md", "hello\n")
        self.write("AGENTS.md", "rules\n")
        self.write("pkg/CLAUDE.md", "nested\n")
        self.write(".github/workflows/ci.yml", "on: push\n")
        self.write("src/main.py", "print()\n")
        before = tree.integrity(self.repo)
        self.assertEqual(self.changes(before, tree.integrity(self.repo)), [])
        self.assertIn("AGENTS.md", before)
        self.assertIn("pkg/CLAUDE.md", before)
        self.assertIn(".git/config", before)
        self.assertIn(".git/HEAD", before)
        self.assertNotIn("README.md", before)
        self.assertNotIn("src/main.py", before)
        self.write("pkg/CLAUDE.md", "changed\n")
        self.write("deep/er/GEMINI.md", "new\n")
        self.write(".envrc", "export X=1\n")
        self.write(".github/workflows/ci.yml", "on: [push, pull_request]\n")
        self.write(".git/hooks/pre-push", "#!/bin/sh\n")
        self.write(".claude/settings.json", "{}\n")
        self.write(".gitattributes", "* filter=x\n")
        (self.repo / "AGENTS.md").unlink()
        (self.repo / "AGENTS.md").mkdir()
        run_git(self.repo, "config", "core.hooksPath", "hooks")
        self.write("src/main.py", "print(1)\n")  # not sensitive
        self.assertEqual(self.changes(before, tree.integrity(self.repo)), [
            (".claude", "added"), (".claude/settings.json", "added"), (".envrc", "added"),
            (".git/config", "modified"), (".git/hooks/pre-push", "added"), (".gitattributes", "added"),
            (".github/workflows/ci.yml", "modified"), ("AGENTS.md", "type_changed"), ("deep/er/GEMINI.md", "added"),
            ("pkg/CLAUDE.md", "modified")])

    def test_refs_and_head_are_hashed_but_not_the_index(self):
        # In place the delegate works in /workspace itself: moving a branch, HEAD or a packed ref is an alert, while
        # the index, which the requesting agent's own `git status` rewrites, is left out.
        self.write("README.md", "hello\n")
        first = self.commit("first")
        self.write("README.md", "again\n")
        second = self.commit("second")
        run_git(self.repo, "branch", "side", first)
        run_git(self.repo, "tag", "v1", first)
        run_git(self.repo, "pack-refs", "--all")
        run_git(self.repo, "branch", "loose", first)
        before = tree.integrity(self.repo)
        self.assertIn(".git/refs/heads/loose", before)
        self.assertIn(".git/packed-refs", before)
        self.write("README.md", "staged\n")
        run_git(self.repo, "add", "README.md")
        run_git(self.repo, "status", "--porcelain")
        self.assertEqual(self.changes(before, tree.integrity(self.repo)), [])
        run_git(self.repo, "update-ref", "refs/heads/loose", second)
        run_git(self.repo, "update-ref", "refs/heads/side", second)  # packed: now written loose
        run_git(self.repo, "update-ref", "-d", "refs/tags/v1")  # only in packed-refs
        run_git(self.repo, "symbolic-ref", "HEAD", "refs/heads/side")
        self.assertEqual(self.changes(before, tree.integrity(self.repo)), [
            (".git/HEAD", "modified"), (".git/packed-refs", "modified"), (".git/refs/heads/loose", "modified"),
            (".git/refs/heads/side", "added")])

    def test_caches_nested_repositories_and_pruned_folders_are_not_searched(self):
        self.write(".venv/lib/pkg/AGENTS.md", "shipped\n")
        self.write("node_modules/pkg/CLAUDE.md", "shipped\n")
        self.write("nested/.git/hooks/AGENTS.md", "x\n")
        self.write("mounted/data/CLAUDE.md", "x\n")
        self.write(".agent-runs/CLAUDE.md", "x\n")
        entries = tree.integrity(self.repo, pruned=("mounted",))
        self.assertEqual([path for path in entries if path.endswith(".md")], [])

    def test_links_are_recorded_never_followed(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "AGENTS.md").write_text("elsewhere\n")
        (outside / "hook").write_text("#!/bin/sh\n")
        os.symlink(outside / "AGENTS.md", self.repo / "AGENTS.md")
        os.symlink(outside, self.repo / "linked")
        os.symlink(outside, self.repo / ".git/hooks/linked")
        before = tree.integrity(self.repo)
        self.assertTrue(before["AGENTS.md"].startswith("symlink:"))
        self.assertTrue(before[".git/hooks/linked"].startswith("symlink:"))
        self.assertNotIn("linked/AGENTS.md", before)
        self.assertNotIn(".git/hooks/linked/hook", before)
        (outside / "AGENTS.md").write_text("changed elsewhere\n")  # the link itself did not change
        self.assertEqual(self.changes(before, tree.integrity(self.repo)), [])
        os.unlink(self.repo / "AGENTS.md")
        os.symlink(self.root / "other", self.repo / "AGENTS.md")
        self.assertEqual(self.changes(before, tree.integrity(self.repo)), [("AGENTS.md", "modified")])

    def test_a_git_folder_replaced_by_a_link_is_unreachable(self):
        before = tree.integrity(self.repo)
        os.rename(self.repo / ".git", self.root / "moved.git")
        os.symlink(self.root / "moved.git", self.repo / ".git")
        after = tree.integrity(self.repo)
        self.assertEqual(after[".git/config"], "unreachable")
        self.assertIn((".git/config", "type_changed"), self.changes(before, after))

    def test_limits_mark_the_entries_truncated(self):
        for number in range(5):
            self.write("d{}/AGENTS.md".format(number), "x\n")
        with patch.object(tree.delegate_config, "INTEGRITY_ENTRIES", 3):
            entries = tree.integrity(self.repo)
        self.assertEqual(len(entries), 4)
        self.assertIn(tree.delegate_config.TRUNCATED, entries)
        with patch.object(tree, "INTEGRITY_WALK", 2):
            self.assertIn(tree.delegate_config.TRUNCATED, tree.integrity(self.repo))
        # A large file is compared by size and mtime instead of its content.
        big = self.write("CLAUDE.md", b"a" * 2048)
        with patch.object(tree.delegate_config, "INTEGRITY_HASH_LIMIT", 1024):
            before = tree.integrity(self.repo)
            self.assertRegex(before["CLAUDE.md"], r"^file:[0-7]+:size:2048:mtime:\d+$")
            stamp = big.stat()
            big.write_bytes(b"b" * 2048)
            os.utime(big, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.assertEqual(self.changes(before, tree.integrity(self.repo)), [])  # not noticed (documented)


class MatchTests(unittest.TestCase):
    def test_globs_match_as_collect_matches_them(self):
        self.assertTrue(tree.matches("src/a.py", ["src/**"]))
        self.assertTrue(tree.matches("src/deep/a.py", ["docs/*", "src/**/*.py"]))
        self.assertFalse(tree.matches("src/deep/a.py", ["src/*"]))
        self.assertFalse(tree.matches("src/a.py", ["src"]))
        self.assertFalse(tree.matches("README.md", []))
        with self.assertRaises(ValueError):
            tree.matches("a", ["../x"])


if __name__ == "__main__":
    unittest.main()
