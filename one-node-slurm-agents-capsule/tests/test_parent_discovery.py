"""Exercise parent discovery against real Git ignore rules and live workspace entries."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime/agentrun"))
import parent_discovery as discovery
from parent_discovery import expand_inputs, list_files, search_files
from shared_workspace import READ_BYTES, READ_FILES, evidence
from test_orchestrate import MODELS, Configured, Reviewer


class Discovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name) / "workspace"
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)

    def put(self, name, data="hit"):
        path = self.repo / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(data.encode() if isinstance(data, str) else data)
        return path

    def test_bounded_directory_expansion_and_ignored_files(self):
        self.put("docs/a.tex")
        subprocess.run(["git", "-C", str(self.repo), "add", "--", "docs/a.tex"], check=True)
        self.put("docs/chapters/第 2 章.tex")
        self.put("docs/.gitignore", "build/\n*.aux\n!saved.aux\n")
        self.put("docs/build/plan.tex")
        self.put("docs/chapters/discard.aux")
        self.put("docs/chapters/saved.aux")
        self.put(".git/info/exclude", "docs/generated.txt\n")
        self.put("docs/generated.txt")
        selected = ["docs/.gitignore", "docs/a.tex", "docs/chapters/saved.aux", "docs/chapters/第 2 章.tex"]
        with patch.object(discovery, "read_file", side_effect=AssertionError("metadata only")):
            direct = list_files(self.repo, "docs/")
            recursive = list_files(self.repo, "docs", recursive=True)
            for inputs in (["docs/", "docs/a.tex", "docs/chapters"], ["docs/chapters", "docs/"]):
                with self.subTest(inputs=inputs), patch.object(os, "scandir", wraps=os.scandir) as walk:
                    self.assertCountEqual(expand_inputs(self.repo, inputs), selected)
                    self.assertEqual(walk.call_count, 2)
        self.assertIn({"path": "docs/chapters", "type": "directory"}, direct["entries"])
        self.assertEqual([e["path"] for e in recursive["entries"]], selected)
        self.assertEqual(recursive["skipped"]["ignored"], 3)
        self.assertEqual(set(evidence(self.repo, selected, reading=True)[1]), set(selected))
        self.assertEqual([m["path"] for m in search_files(self.repo, "hit", "docs")["matches"]], selected[1:])
        self.assertEqual(expand_inputs(self.repo, ["missing"]), ["missing"])
        self.assertEqual(expand_inputs(self.repo, []), [])

    def test_never_follows_or_discloses_private_and_excluded_entries(self):
        self.put(".gitignore", "ignored/\n*.log\n")
        secret = self.put("docs/.ENV.local")
        os.link(secret, self.repo / "docs/hard")
        os.mkfifo(self.repo / "docs/pipe")
        outside = self.put("../outside/visible")
        (self.repo / "docs/sym").symlink_to(outside)
        (self.repo / "docs/link").symlink_to(outside.parent)
        self.put("docs/nested/.git", "gitdir: elsewhere")
        self.put("docs/repo/.git/HEAD")
        forbidden = ["docs/.ENV.local", "docs/.mcp.json", "docs/.bashrc", "docs/.workspace_rc",
                     "docs/secrets/file", "docs/old.PEM",
                     "docs/.ssh/key", "docs/out.log", "docs/ignored/file", "docs/nested/file",
                     "docs/repo/file", "docs/credentials.json", "docs/line\nbreak"]
        for name in forbidden:
            self.put(name)
        self.put("docs/ok")
        expected = [{"path": "docs/ok", "type": "file", "size": 3}]
        with patch.object(discovery, "read_file", wraps=discovery.read_file) as read:
            for recursive in (False, True):
                self.assertEqual(list_files(self.repo, "docs", recursive=recursive)["entries"], expected)
            self.assertEqual(expand_inputs(self.repo, ["docs"]), ["docs/ok"])
            self.assertEqual(len(search_files(self.repo, "hit", "docs")["matches"]), 1)
        self.assertEqual([c.args[0] for c in read.call_args_list], [self.repo / "docs/ok"])
        for name in forbidden + ["docs/sym", "docs/link/visible", "docs/hard", "docs/pipe",
                                 "/etc/passwd", "../outside", "docs/../docs/ok", ".git", "docs//ok", ""]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                search_files(self.repo, "hit", name)
            with self.subTest(name=name), self.assertRaises(ValueError):
                expand_inputs(self.repo, [name])
        for name in ("docs/sym", "docs/ignored", "docs/nested", "docs/repo", "../outside", "docs/.ssh"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                list_files(self.repo, name)

    def test_inherited_git_worktree_and_index_cannot_change_the_selection(self):
        self.put(".gitignore", "*.log\n")
        self.put("docs/excluded.log")
        self.put("docs/normal.txt")
        other = self.repo.parent / "other"
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        with patch.dict(os.environ, GIT_DIR=str(other / ".git"), GIT_WORK_TREE=str(other),
                        GIT_INDEX_FILE=str(other / ".git/index")):
            self.assertEqual(expand_inputs(self.repo, ["docs"]), ["docs/normal.txt"])
            self.assertEqual(list_files(self.repo, "docs")["skipped"], {"ignored": 1})
            self.assertEqual(len(search_files(self.repo, "hit")["matches"]), 1)

    def test_sensitive_names_are_never_selected_implicitly(self):
        for name in ("src/Auth.py", "src/session_log.md", "src/api-key.txt", "src/token/file", "src/metrics"):
            self.put(name)
        page = list_files(self.repo, "src", recursive=True)
        self.assertEqual([e["path"] for e in page["entries"]], ["src/metrics"])
        self.assertEqual(page["skipped"]["sensitive_name"], 4)
        self.assertEqual(expand_inputs(self.repo, ["src"]), ["src/metrics"])
        self.assertEqual([m["path"] for m in search_files(self.repo, "hit", "src")["matches"]], ["src/metrics"])
        self.assertEqual(expand_inputs(self.repo, ["src/Auth.py"]), ["src/Auth.py"])
        self.assertEqual(len(search_files(self.repo, "hit", "src/Auth.py")["matches"]), 1)

    def test_exact_pathspecs_and_search_are_literal(self):
        self.put(":(glob)*.txt", "x\n計測値📚a.*[0]a.*[0]\r\nAB\na.*[0]")
        self.put("other.txt", "Axx0")
        page = search_files(self.repo, "a.*[0]", ":(glob)*.txt", limit=1)
        self.assertEqual(page["matches"][0], {"path": ":(glob)*.txt", "line": 2, "column": 5,
                                                  "text": "計測値📚a.*[0]a.*[0]"})
        last = search_files(self.repo, "a.*[0]", ":(glob)*.txt", offset=page["next_offset"])
        self.assertEqual([m["line"] for m in last["matches"]], [4])
        self.assertFalse(last["truncated"])
        self.assertEqual(expand_inputs(self.repo, [":(glob)*.txt"]), [":(glob)*.txt"])
        self.put("long", "x" * 100000 + "hit" + "y" * 100000)
        match, = search_files(self.repo, "hit", "long")["matches"]
        self.assertEqual(match["column"], 100001)
        self.assertIn("hit", match["text"])
        self.assertLessEqual(len(match["text"]), 768)

    def test_paging_by_result_count_file_count_and_bytes(self):
        for i in range(5):
            self.put(f"src/{i}", f"測定{i}")
        entries, cursor = [], 0
        while cursor is not None:
            page = list_files(self.repo, "src", offset=cursor, limit=2)
            entries.extend(page["entries"])
            cursor = page["next_offset"]
        self.assertEqual([e["path"] for e in entries], [f"src/{i}" for i in range(5)])
        for bound, value in (("SEARCH_FILES", 2), ("SEARCH_BYTES", 14)):
            with self.subTest(bound=bound), patch.object(discovery, bound, value), \
                    patch.object(discovery, "read_file", wraps=discovery.read_file) as read:
                cursor, matches = 0, []
                for _ in range(3):
                    page = search_files(self.repo, "測", "src", offset=cursor)
                    self.assertLessEqual(len(page["matches"]), 2)
                    matches.extend(page["matches"])
                    cursor = page["next_offset"]
                self.assertIsNone(cursor)
                self.assertEqual([m["path"] for m in matches], [e["path"] for e in entries])
                self.assertEqual(read.call_count, 5)
        self.put("dense", ("a" + "文" * 765 + "\n") * 200)
        page = search_files(self.repo, "a", "dense", limit=200)
        self.assertLessEqual(len(json.dumps(page)), discovery.MAX_OUTPUT)
        self.assertTrue(page["truncated"])
        self.assertTrue(page["matches"])
        continued = search_files(self.repo, "a", "dense", offset=page["next_offset"])
        self.assertEqual(continued["matches"][0]["line"], len(page["matches"]) + 1)

    def test_ineligible_text_and_limits_are_visible(self):
        self.put("docs/bin", b"hit\0")
        self.put("docs/not-utf8", b"hit\xff")
        self.put("docs/ok")
        with self.put("docs/large").open("wb") as stream:
            stream.truncate(READ_BYTES + 1)
        page = search_files(self.repo, "hit")
        self.assertEqual(page["skipped"]["binary"], 2)
        self.assertEqual(page["skipped"]["too_large"], 1)
        self.assertIn("delegate_read", page["warning"])
        self.assertEqual([m["path"] for m in page["matches"]], ["docs/ok"])
        with self.assertRaisesRegex(ValueError, "MiB"):
            expand_inputs(self.repo, ["docs"])
        for i in range(READ_FILES + 1):
            self.put(f"many/p{i}.txt")
        with self.assertRaisesRegex(ValueError, "delegate_list"):
            expand_inputs(self.repo, ["many"])
        (self.repo / "many/p0.txt").unlink()
        self.assertEqual(len(expand_inputs(self.repo, ["many"])), READ_FILES)
        with patch.object(discovery, "MAX_ENTRIES", 2):
            clipped = list_files(self.repo, "many")
            self.assertTrue(clipped["truncated"])
            self.assertIn("Narrow", clipped["warning"])
            with self.assertRaisesRegex(ValueError, "Too many"):
                expand_inputs(self.repo, ["many"])

    def test_argument_validation_and_no_implicit_repository_submission(self):
        self.put("empty/.env")
        for path in (".", "empty", "missing/", "./", "empty//", 3):
            with self.subTest(path=path), self.assertRaises(ValueError):
                expand_inputs(self.repo, [path])
        for args in ({"offset": True}, {"offset": -1}, {"limit": 501}, {"recursive": 1}, {"path": None}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                list_files(self.repo, **args)
        for query in ("", None, "a\nb", "a\0", "あ" * 171):
            with self.subTest(query=query), self.assertRaises(ValueError):
                search_files(self.repo, query)
        with self.assertRaises(ValueError):
            search_files(self.repo, "a", limit=201)


class CapturedDirectories(Configured):
    def test_retry_keeps_the_directory_selection_until_an_explicit_refresh(self):
        folder = self.workspace / "docs"
        folder.mkdir()
        (folder / "a.tex").write_text("first")
        (folder / ".env").touch()
        requested = ["README.md", "docs/"]
        with patch.object(Reviewer, "turn", side_effect=TimeoutError("interrupted")):
            key = self.submit("frozen", paths=requested)["task_id"]
            self.assertEqual(self.wait(key)["status"], "failed")
        (folder / "b.tex").write_text("second")
        (folder / ".env").unlink()
        self.control(key, "retry")
        result = self.wait(key)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["paths"], ["README.md", "docs/a.tex"])
        self.assertEqual(result["skipped"], {"excluded": 1})
        (folder / "a.tex").write_text("revised")
        self.assertEqual(self.control(key, "confirm")["status"], "stale")
        self.s.call("task_control", {"task_id": key, "operation": "replan", "paths": requested,
                                     "message": "Refresh the selection"})
        result = self.wait(key)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["paths"], ["README.md", "docs/a.tex", "docs/b.tex"])
        self.assertNotIn("skipped", result)

    def test_all_provider_adapters_receive_only_the_expanded_inputs_and_release_them(self):
        folder = self.workspace / "docs"
        folder.mkdir()
        expected = {"README.md"}
        for index in range(READ_FILES - 1):
            name = f"docs/{index}.tex"
            expected.add(name)
            (self.workspace / name).write_text("hello\n" * 2000)
        (self.workspace / ".gitignore").write_text("*.aux\n")
        for name in (".env", ".mcp.json", "session_log.md", "omit.aux"):
            (folder / name).write_text("excluded")
        observed = {}
        turn = Reviewer.turn

        def inspect(peer, directory, *args, **kwargs):
            source = directory / "source"
            actual = {p.relative_to(source).as_posix() for p in source.rglob("*") if p.is_file()}
            manifest = json.loads((directory / "manifest.json").read_text())
            observed[peer.provider] = (directory, actual, set(manifest["hashes"]))
            return turn(peer, directory, *args, **kwargs)

        with patch.object(Reviewer, "turn", inspect):
            for provider, model in MODELS.items():
                with self.subTest(provider=provider):
                    self.policy["profiles"]["primary"] = {"agent": provider, "model": model}
                    self.update()
                    requested = ["README.md", "docs/", "docs/0.tex"]
                    key = self.submit("directory-" + provider, paths=requested)["task_id"]
                    result = self.wait(key)
                    self.assertEqual(result["status"], "verified", result.get("error"))
                    self.assertEqual(result["requested_paths"], requested)
                    self.assertEqual(result["skipped"], {"excluded": 2, "sensitive_name": 1, "ignored": 1})
                    self.assertEqual(set(result["paths"]), expected)
                    directory, actual, manifest = observed[provider]
                    self.assertEqual(actual, expected)
                    self.assertEqual(manifest, expected)
                    self.assertFalse(directory.exists())
                    self.assertEqual(self.control(key, "confirm")["status"], "completed")


if __name__ == "__main__":
    unittest.main()
