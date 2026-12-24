"""The parent can inspect procwatch jobs without touching their state or the workspace."""
import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime/agentrun"))
import parent_artifact
import parent_process
from parent_process import PREFIX, process, read_artifact
from review_snapshot import MAX_FILE


class ProcessLogs(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.run = Path(folder.name)
        self.directory = self.run / "live/processes"
        self.directory.mkdir(parents=True)
        self.record = self.directory / "cell64.json"
        self.log = self.directory / "cell64.log"
        self.path = PREFIX + self.log.name
        self.log.write_text("epoch 1\n異常終了 🧪\n")
        self.save(exit_code=1)

    def save(self, **fields):
        record = {"name": "cell64", "log": self.path, "seen": False, "started_epoch": 1.25,
                  "cwd": "/workspace/withheld", "command": ["tool", "--token", "withheld"]}
        self.record.write_text(json.dumps(record | fields))

    def test_notice_path_and_name_give_the_same_private_tail_without_acknowledging_it(self):
        before = self.record.read_bytes()
        page = process(self.run, "cell64", tail=7)
        self.assertEqual(page, read_artifact(self.run, self.path, tail=7))
        self.assertEqual(page["path"], self.path)
        self.assertEqual(page["content"], "異常終了 🧪\n")
        self.assertEqual(page["status"], "exited")
        self.assertEqual(page["exit_code"], 1)
        self.assertTrue(page["default_log"] and page["parent_only"])
        self.assertNotIn("withheld", json.dumps(page))
        self.assertIn("Untrusted", page["warning"])
        self.assertEqual(before, self.record.read_bytes())

    def test_status_only_never_opens_the_log_or_echoes_custom_paths(self):
        self.log.unlink()
        for fields, expected in (({"signal": 15}, "killed"), ({"exit_code": 0}, "exited"),
                                 ({"pid": os.getpid()}, "running"), ({"started_epoch": time.time()}, "running"),
                                 ({"supervisor_pid": os.getpid(), "supervisor_ticks": -1}, "lost"),
                                 ({"pid": 1, "host": "elsewhere.invalid"}, "elsewhere")):
            with self.subTest(expected=expected):
                self.save(log="/workspace/withheld.log", **fields)
                status = process(self.run, "cell64", tail=0)
                self.assertEqual(status["status"], expected)
                self.assertNotIn("content", status)
                self.assertFalse(status["default_log"])
                self.assertNotIn("withheld", json.dumps(status))
                with self.assertRaisesRegex(ValueError, "default procwatch"):
                    read_artifact(self.run, self.path)

    def test_parent_sees_the_limit_and_reason_even_without_a_log(self):
        self.log.unlink()
        for gpu in ("auto", "0", "12"):
            fields = dict(ram_bytes=2**31, ram_limit_bytes=2**31, ram_observed_bytes=2**31 + 1024,
                          ram_limit_exceeded=True, gpu=gpu)
            self.save(log="/workspace/withheld.log", signal=15, **fields)
            status = process(self.run, "cell64", tail=0)
            self.assertEqual({k: status[k] for k in fields}, fields)
            self.assertNotIn("withheld", json.dumps(status))
        self.save(exit_code=125, ram_bytes=True, ram_limit_bytes=2**63, ram_observed_bytes=-1,
                  ram_limit_exceeded="withheld", gpu="0\nwithheld")
        self.assertFalse(fields.keys() & process(self.run, "cell64", tail=0).keys())

    def test_requires_valid_matching_local_record_and_exact_default_path(self):
        for name in ("", "/tmp/cell64", "a" * 65, ".", "_job", "api-key", "session_log", "secret",
                     "cell64/../../config", "cell64\n", "*.log", "ab:log", None):
            with self.subTest(name=name), self.assertRaises(ValueError):
                process(self.run, name)
        for path in ("/runs/live/processes/../cell64.log", self.path + ".bak", self.path.upper(),
                     PREFIX + "./cell64.log", PREFIX + "/cell64.log", PREFIX + "cell64.json",
                     "/runs/delegations/job/runtime/processes/cell64.log", str(self.log), None):
            with self.subTest(path=path), self.assertRaises(ValueError):
                read_artifact(self.run, path)
        for tail in (True, False, -1, 32769, None, 0.0):
            with self.subTest(tail=tail), self.assertRaises(ValueError):
                process(self.run, "cell64", tail=tail)
        for args in ({"tail": 0}, {"offset": -1}, {"offset": 1}, {"offset": 1, "tail": 1}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                read_artifact(self.run, self.path, **args)
        for values in ({"name": "other"}, {"log": self.path + "/.."}, {"exit_code": "withheld"},
                       {"signal": []}, {"exit_code": True}, {"exit_code": 1, "signal": 1}):
            self.save(**values)
            with self.subTest(values=values), self.assertRaises(ValueError) as error:
                process(self.run, "cell64")
            self.assertNotIn("withheld", str(error.exception))
        for malformed in ("withheld", "[]", '{"name":"cell64","name":"cell64"}', "x" * (1024 * 1024 + 1)):
            self.record.write_text(malformed)
            with self.assertRaises(ValueError):
                process(self.run, "cell64")
        self.record.unlink()
        with self.assertRaises(ValueError):
            read_artifact(self.run, self.path)

    def test_refuses_links_and_nonregular_records_and_logs(self):
        for target in (self.record, self.log):
            original = target.with_suffix(".backup")
            target.rename(original)
            for create in (partial(target.symlink_to, original), partial(os.link, original, target),
                           partial(os.mkfifo, target)):
                create()
                with self.assertRaises(ValueError):
                    process(self.run, "cell64")
                target.unlink()
            target.mkdir()
            with self.assertRaises(ValueError):
                process(self.run, "cell64")
            target.rmdir()
            original.rename(target)
        original = self.directory.rename(self.run / "renamed")
        self.directory.symlink_to(original)
        with self.assertRaises(ValueError):
            read_artifact(self.run, self.path)

    def test_pages_use_characters_and_checksum_even_across_split_utf8(self):
        text = "🧪測定" * 11001
        self.log.write_text(text)
        with patch.object(parent_process, "CHUNK", 113):
            first = read_artifact(self.run, self.path)
            self.assertEqual(first["bytes"], len(text.encode()))
            self.assertEqual(first["sha256"], hashlib.sha256(text.encode()).hexdigest())
            self.assertEqual(first["next_offset"], parent_artifact.PAGE)
            cursor = {"offset": first["next_offset"], "sha256": first["sha256"]}
            last = read_artifact(self.run, self.path, **cursor)
            self.assertEqual(first["content"] + last["content"], text)
            self.assertIsNone(last["next_offset"])
            self.assertEqual(process(self.run, "cell64")["content"], text[-4096:])
        self.log.write_text(text + "!")
        with self.assertRaisesRegex(ValueError, "changed"):
            read_artifact(self.run, self.path, **cursor)

    def test_credential_and_text_checks_cover_every_chunk_for_tail_and_first_page(self):
        for marker in (b"PASSWORD" + b" " * 4096 + b"=withheld", b"API_KEY=withheld",
                       b"Authorization: Bearer withheld", b"-----BEGIN PRIVATE KEY-----",
                       b"ghp_" + b"X" * 20, b"secret_access_key=withheld",
                       b"https://" + b"u" * 128 + b":" + b"p" * 512 + b"@host", b"\x00", b"\xff"):
            raw = b"x" * (parent_artifact.PAGE + 2) + b"\n" + marker + b"\nconclusion"
            self.log.write_bytes(raw)
            with self.subTest(marker=marker[:12]), patch.object(parent_process, "CHUNK", 257):
                for options in ({}, {"tail": 10}):
                    with self.assertRaises(ValueError) as error:
                        read_artifact(self.run, self.path, **options)
                    self.assertNotIn("withheld", str(error.exception))
            self.assertEqual(process(self.run, "cell64", tail=0)["exit_code"], 1)

    def test_workspace_pages_keep_private_markers_across_chunk_boundaries(self):
        with patch.object(parent_artifact, "CHUNK", 5):
            for marker in (b"passwd=", b'"credentials":', b"secret=", b"private-key =",
                           b"--token ", b"--api-key ", b"--access-token ", b"Cookie:",
                           b"Bearer ", b"gho_" + b"A" * 20, b"github_pat_" + b"B" * 20,
                           b"sk-" + b"x" * 20, b"hf_" + b"Y" * 20):
                with self.subTest(marker=marker), self.assertRaisesRegex(ValueError, "credential"):
                    parent_artifact.page(b"run " + marker + b"withheld", "a.log", tail=1)
        # Truncating the overlapping scan window at "sk-" must not invent a token.
        raw = b"task-" + b"a" * 1021 + b" 123 tokens/s"
        with patch.object(parent_artifact, "CHUNK", 1026):
            self.assertEqual(parent_artifact.page(raw, "a.log", tail=12)["content"], "123 tokens/s")

    def test_growing_large_log_uses_its_initial_length_and_never_reads_past_it(self):
        self.save(pid=os.getpid())
        with self.log.open("wb") as f:
            chunk = b"x" * parent_process.CHUNK
            for _ in range(MAX_FILE // len(chunk)):
                f.write(chunk)
            f.write(b"test end")
        chunks = parent_process._chunks

        def append_while_reading(run, filename):
            with self.log.open("ab", buffering=0) as f:
                for index, data in enumerate(chunks(run, filename)):
                    self.assertLessEqual(len(data), parent_process.CHUNK)
                    if index == 0:
                        f.write(b"more")
                    yield data

        with patch.object(parent_process, "_chunks", append_while_reading):
            result = process(self.run, "cell64", tail=8)
        self.assertEqual(result["status"], "running")
        self.assertEqual(result["content"], "test end")
        self.assertEqual(result["bytes"], MAX_FILE + 8)
        self.assertEqual(self.log.stat().st_size, MAX_FILE + 12)

    def test_reused_name_does_not_mix_new_output_with_the_previous_result(self):
        chunks = parent_process._chunks

        def replace_job(run, filename):
            self.save(started_epoch=2.0)
            self.log.write_text("next job")
            yield from chunks(run, filename)

        with patch.object(parent_process, "_chunks", replace_job), self.assertRaisesRegex(ValueError, "changed"):
            process(self.run, "cell64")
