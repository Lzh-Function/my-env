"""Mounted datasets in shell-free turns. No model, shared fixture or host data is needed."""

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime/agentrun"))
import research_data as data


class Scratch:
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.mount = self.base / "data"
        self.project = self.mount / "test-project"
        self.project.mkdir(parents=True)
        self.file = self.project / "smiles.tsv"
        self.file.write_text("id\tSMILES\n試料\tCO\n2\tC=O\n")
        self.other = self.mount / "test-project-private"
        self.other.write_text("out of scope")
        self.roots = (str(self.mount),)
        self.receipt = self.base / "observations.jsonl"

    def make(self, *paths):
        return data.prepare(self.roots, [str(p) for p in paths])


class Dataset(Scratch, unittest.TestCase):
    def test_eligibility_is_guest_only_and_rejects_capsule_internals(self):
        for name in ("/data", "/data/", "/datasets/team A/計測", "/scratch/experiments", "/mnt/data.csv"):
            self.assertTrue(data.eligible_root(name), name)
        for name in (None, {}, "/", "/.", "/data/../outside", "//data", "/data//x", "/data/*", "tmp",
                     "/home", "/home/sandbox/logins", "/dev/sda", "/etc", "/run", "/workspace/repo",
                     "/runs/live", "/cache/app", "/proc/self/fd", "/sys/fs/cgroup", "/opt/agentrun",
                     "/reviewer-sessions/orchestration", "/scratch/claude", "/node-scratch",
                     "/data/path\n", "/data/secret-file", "/data/.aws/", "/data/token", "/data/kubeconfig",
                     "/data/secretS", "/data/ACCESS.KEY", "/data/.app", "/data/" + "a" * 1024):
            self.assertFalse(data.eligible_root(name), name)

    def test_prepare_only_checks_selected_paths_without_reading_or_listing(self):
        self.assertEqual(self.make(), {})
        self.assertTrue(data.matches([], {}))
        with patch.object(os, "scandir", side_effect=AssertionError), patch.object(os, "pread", side_effect=AssertionError):
            plan = self.make(self.project, self.file)
            self.assertEqual(set(plan["grants"]), {str(self.project), str(self.file)})
            self.assertEqual(plan, json.loads(json.dumps(plan)))
        with self.assertRaisesRegex(ValueError, "--bind"):
            data.prepare([], [str(self.project)])
        for path in (self.base, self.base / "data.txt", self.mount / "empty", self.project / "../test-project",
                     self.project / "*.tsv", self.project / ".hidden", self.project / "auth.json"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.make(path)
        with self.assertRaises(ValueError):
            self.make(*([self.file] * (data.MAX_GRANTS + 1)))

    def test_no_symlink_hardlink_named_pipe_or_nested_mount(self):
        link, hard, pipe = (self.project / s for s in ("link", "hard", "pipe"))
        link.symlink_to(self.file)
        os.link(self.other, hard)
        os.mkfifo(pipe)
        alias = self.base / "alias"
        alias.symlink_to(self.mount)
        for path in (link, hard, pipe):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.make(path)
        with self.assertRaises(ValueError):
            data.prepare([str(alias)], [str(alias / self.project.name)])
        with patch.object(data, "_mount", side_effect=[1, 2]), self.assertRaisesRegex(ValueError, "nested"):
            self.make(self.project)
        with patch.object(data, "_mount", return_value=2):
            self.assertTrue(data.prepare([str(self.project)], [str(self.project)]))

    def test_bad_receipts_never_authorize_non_granted_paths(self):
        plan = self.make(self.file)
        self.assertEqual(data.read_receipt(plan, self.receipt), {})
        for raw in ("{", "null", "{}", '{"a":1,"a":2}', " " * (data.MAX_RECEIPT + 1),
                    json.dumps({str(self.other): data._stamp(self.other.stat())}),
                    json.dumps({str(self.file): ["file", 1, 2, 3, 4, True]})):
            self.receipt.write_text(raw)
            with self.assertRaises(ValueError):
                data.read_receipt(plan, self.receipt)
        self.receipt.unlink()
        self.receipt.symlink_to(self.file)
        with self.assertRaises(ValueError):
            data.read_receipt(plan, self.receipt)
        for invalid in (None, [], False, {"grants": {}}, {"accessed": []}, dict(plan, accessed={}),
                        dict(plan, accessed={str(self.other): data._stamp(self.other.stat())})):
            self.assertFalse(data.matches(self.roots, invalid))


@unittest.skipUnless(importlib.util.find_spec("mcp"), "Requires mcp==1.26.0")
class MountedTools(Scratch, unittest.TestCase):
    def tools(self, *paths):
        self.plan = self.make(*paths)
        self.functions = {}

        def tool(*, annotations):
            self.assertTrue(annotations.readOnlyHint)
            self.assertFalse(annotations.destructiveHint)
            self.assertFalse(annotations.openWorldHint)

            def register(function):
                self.functions[function.__name__] = function
                return function

            return register

        self.tool = tool
        data.register(self, self.plan, receipt=self.receipt)
        if not paths:
            self.assertFalse(self.functions)
            return
        self.assertEqual(set(self.functions), set(data.TOOLS))
        self.read = self.functions["read_data"]
        self.list_data = self.functions["list_data"]

    def records(self):
        return data.read_receipt(self.plan, self.receipt)

    def test_real_mcp_stays_within_selected_subtree_and_writes_only_receipt(self):
        from mcp.server.fastmcp import FastMCP
        from mcp.server.fastmcp.exceptions import ToolError

        async def check():
            mcp = FastMCP("capsule-input")
            data.register(mcp, self.make(self.project), receipt=self.receipt)
            tools = await mcp.list_tools()
            self.assertEqual({tool.name for tool in tools}, set(data.TOOLS))
            self.assertTrue(all(tool.annotations.readOnlyHint for tool in tools))
            result = await mcp.call_tool("read_data", {"path": str(self.file)})
            self.assertEqual(json.loads(result[0].text)["content"], self.file.read_text())
            for path in (self.other, self.base, self.receipt, self.project / ".." / self.other.name, "/etc/passwd"):
                with self.assertRaises(ToolError):
                    await mcp.call_tool("read_data", {"path": str(path)})

        before = self.file.stat()
        asyncio.run(check())
        self.assertEqual(self.file.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(self.receipt.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("SMILES", self.receipt.read_text())

    def test_list_pagination_and_private_entries(self):
        for name in (".env", "Credentials.json", "run-secrets.log", "key.pem", "ID_RSA"):
            (self.project / name).write_text("withheld")
        (self.project / "link").symlink_to(self.file)
        os.link(self.other, self.project / "hard")
        os.mkfifo(self.project / "pipe")
        (self.project / "folder").mkdir()
        self.tools()
        self.tools(self.project)
        self.assertEqual(self.list_data()["paths"], [str(self.project)])
        self.assertFalse(self.records())
        paths = []
        cursor = 0
        with patch.object(data, "MAX_VISIT", 2):
            while cursor is not None:
                page = self.list_data(str(self.project), offset=cursor, limit=1)
                paths.extend(entry["path"] for entry in page["entries"])
                if page["next_offset"] is not None:
                    self.assertIn(page["next_offset"] - cursor, (1, 2))
                cursor = page["next_offset"]
        self.assertEqual(sorted(paths), [str(self.project / "folder"), str(self.file)])
        self.assertEqual(list(self.records()["accessed"]), [str(self.project)])
        (self.project / "new-data").touch()
        self.assertFalse(data.matches(self.roots, self.records()))
        with self.assertRaises(ValueError):
            self.list_data(str(self.project))

    def test_single_file_bind_unicode_pages_and_limits(self):
        self.roots = [str(self.file)]
        self.tools(self.file)
        result, cursor = "", 0
        while cursor is not None:
            page = self.read(str(self.file), offset=cursor, limit=1)
            self.assertEqual(page["offset"], cursor)
            result += page["content"]
            cursor = page["next_offset"]
        self.assertEqual(result, self.file.read_text())
        self.assertEqual(self.read(str(self.file), tail=True, limit=4)["content"], "C=O\n")
        for params in (dict(offset=1, tail=True), dict(offset=1000), dict(limit=0), dict(tail=1),
                       dict(offset=-1), dict(limit=data.MAX_PAGE + 1)):
            with self.assertRaises(ValueError):
                self.read(str(self.file), **params)
        for path in (self.project, self.other, self.file.parent / f"{self.file.name}.bak", "smiles.tsv"):
            with self.assertRaises(ValueError):
                self.read(str(path))

    def test_receipt_rechecks_only_material_actually_consulted_after_restart(self):
        self.tools(self.file, self.other)
        self.read(str(self.file))
        record = json.loads(json.dumps(self.records()))
        self.assertNotIn(str(self.other), json.dumps(record))
        self.assertTrue(data.matches(self.roots, record))
        self.assertFalse(data.matches([], record))
        self.other.write_text("unrelated")
        self.assertTrue(data.matches(self.roots, record))
        before = self.file.stat()
        self.file.write_text("x" * before.st_size)
        os.utime(self.file, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertFalse(data.matches(self.roots, record))
        with self.assertRaises(ValueError):
            self.read(str(self.file))

    def test_root_replacement_symlink_or_file_change_during_sample_is_rejected(self):
        self.tools(self.project)
        self.read(str(self.file))
        record = self.records()
        old = self.mount.rename(self.base / "old")
        self.mount.mkdir()
        (old / self.project.name).rename(self.project)
        self.assertFalse(data.matches(self.roots, record))
        with self.assertRaises(ValueError):
            self.read(str(self.file))
        self.receipt.unlink()
        self.tools(self.project)
        self.file.unlink()
        self.file.symlink_to(self.base / "old" / self.other.name)
        with self.assertRaises(ValueError):
            self.read(str(self.file))
        self.file.unlink()
        self.file.write_text("good")
        original = os.pread

        def change(fd, count, offset):
            raw = original(fd, count, offset)
            self.file.write_text("modified")
            return raw

        with patch.object(os, "pread", change), self.assertRaises(ValueError):
            self.read(str(self.file))
        self.assertFalse(self.records())

    def test_sensitive_markers_in_header_or_next_to_slice_never_escape(self):
        self.tools(self.project)
        for prefix in (b"", b"data\n" * 50000):
            content = prefix + b"\x00Authorization: Bearer not-public\n" + b"X" * 100000
            self.file.write_bytes(content)
            with self.assertRaisesRegex(ValueError, "credential"):
                self.read(str(self.file), offset=len(prefix) + 22)
            if not prefix:
                with self.assertRaisesRegex(ValueError, "credential"):
                    self.read(str(self.file), tail=True)
        for header in (b'account,"password",name\n', b"sample\tAPI_KEY\r\n", b"\xef\xbb\xbfaccess_token,id\n",
                       b"id,refresh_token,value\n", b"name\tBearer-Token\n", b'"client_secret";field\n'):
            self.file.write_bytes(header + b"X" * (data.GUARD * 2))
            with self.assertRaisesRegex(ValueError, "credential"):
                self.read(str(self.file), tail=True)
        self.assertFalse(self.records())

    def test_large_binary_sample_has_bounded_io_and_never_loads_an_archive(self):
        with self.file.open("wb") as stream:
            stream.write(b"PAR1")
            stream.seek(8 * 1024**3)
            stream.write(b"PAR1")
        self.tools(self.project)
        with patch.object(os, "pread", wraps=os.pread) as read:
            page = self.read(str(self.file), tail=True, limit=4)
        self.assertEqual(page["format"], "Parquet")
        self.assertEqual(page["hex"], b"PAR1".hex())
        self.assertEqual(page["offset"], 8 * 1024**3)
        self.assertLessEqual(sum(call.args[1] for call in read.call_args_list), 3 * data.GUARD + 4)
        sample = self.project / "features.npy"
        sample.write_bytes(b"\x93NUMPY\x01\x00\x00\x10{'descr': '<f4', 'shape': (2, 3)}\n\x00\x01")
        self.assertIn("shape", self.read(str(sample))["header"])
        zipped = self.project / "weights.npz"
        zipped.write_bytes(b"PK\x03\x04\x00\xff")
        self.assertEqual(self.read(str(zipped))["format"], "ZIP")

    def test_parallel_samples_are_all_recorded_and_a_stuck_writer_times_out(self):
        self.tools(self.project)
        files = [self.project / f"shard-{i}.tsv" for i in range(20)]
        for f in files:
            f.write_text("header\n")
        with ThreadPoolExecutor(10) as pool:
            results = list(pool.map(self.read, map(str, files)))
        self.assertTrue(all(item["content"] == "header\n" for item in results))
        self.assertEqual(set(self.records()["accessed"]), set(map(str, files)))
        with patch.object(data.fcntl, "flock", side_effect=BlockingIOError), \
                patch.object(data.time, "monotonic", side_effect=[1, 4]), \
                self.assertRaisesRegex(ValueError, "Busy"):
            self.read(str(self.file))

    def test_receipt_budget_refuses_new_outputs_and_bad_lock(self):
        self.tools(self.project, self.other)
        with patch.object(data, "MAX_ACCESSED", 1):
            self.read(str(self.file))
            with self.assertRaisesRegex(ValueError, "limit"):
                self.read(str(self.other))
        self.assertEqual(list(self.records()["accessed"]), [str(self.file)])
        lock = self.base / (self.receipt.name + ".lock")
        lock.unlink()
        lock.symlink_to(self.file)
        with self.assertRaisesRegex(ValueError, "receipt"):
            self.read(str(self.file))
