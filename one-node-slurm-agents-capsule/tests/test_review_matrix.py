"""Offline orchestrator audits with generated evidence across the three CLI adapters."""

import importlib.util
import json
import struct
import threading
import unittest
import zlib
from unittest.mock import patch

import test_delegate_service as service
import test_orchestrate as fixtures

# isort: split

import inbox

CSV = "plots/records_long.csv"
PATTERN = "plots/fig_task_*.png"

# Add a request for plots to the fake reviewers. They see only their own input
# directory, just as in test_orchestrate. Validate the bytes inside each process.
CHECK_PLOTS = r"""
    import hashlib
    source = Path("source")
    files = {p.relative_to(source).as_posix(): p for p in source.rglob("*") if p.is_file()}
    assert set(files) == set(manifest["after"]["hashes"]) == set(result["checked_paths"])
    for name, path in files.items():
        assert hashlib.sha256(path.read_bytes()).hexdigest() == manifest["after"]["hashes"][name]
    extra = set(files) - {"README.md"}
    if extra:
        batch = manifest["review_batch"]
        assert set(batch["paths"]) == extra == set(manifest["before"]["uncaptured"])
        assert batch["bytes"] == sum(files[name].stat().st_size for name in extra)
        assert not any(Path("before", name).exists() for name in extra)
        assert files["plots/records_long.csv"].read_text().startswith("model,score\n")
    if not any(name.endswith(".png") for name in extra):
        result.update(status="needs_input", verdict="incomplete", questions=["Supply the CSV and plots."])
    elif batch["index"] == 2 and "check legend" in prompt and "units confirmed" not in prompt:
        result.update(status="needs_input", verdict="incomplete", questions=["Confirm the units in the legend."])
"""


def png(number, padding):
    """A valid, distinct one-pixel PNG with a sized ancillary chunk."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
            + chunk(b"tEXt", b"Caption\0" + b"x" * padding)
            + chunk(b"IDAT", zlib.compress(bytes([0, number]))) + chunk(b"IEND", b""))


class Reviews(fixtures.Configured):
    def setUp(self):
        super().setUp()
        anchor = "    if 'long-review' in prompt:"
        reader = fixtures.READER_SCRIPT.replace(anchor, CHECK_PLOTS + anchor)
        self.binary.write_text(fixtures.SCRIPT.replace(repr(fixtures.READER_SCRIPT), repr(reader)))
        (self.workspace / "plots").mkdir()
        (self.workspace / CSV).write_text("model,score\nexample,1.0\n")

    def plots(self, count, padding=0):
        paths = [f"plots/fig_task_{n:02}.png" for n in range(count)]
        for number, name in enumerate(paths):
            (self.workspace / name).write_bytes(png(number, padding))
        return paths

    def question(self, name):
        key = self.submit(name, capability="implementation", task="mode=write", plan_id=name)["task_id"]
        result = self.wait(key)
        self.assertEqual((result["phase"], result["status"]), ("review", "needs_input"), result.get("error"))
        self.assertEqual(result["attempts"][-1]["report"]["checked_paths"], ["README.md"])
        return key

    def test_reply_with_paths_across_all_parents_and_reviewers(self):
        (self.runs / "prompt.txt").write_text(inbox.INTERACTIVE_PROMPT)
        paths = [CSV, *self.plots(2)]
        for parent in fixtures.MODELS:
            self.s.close()
            (self.runs / "session.json").write_text(json.dumps(dict(agent=parent, run_id="r1")))
            self.s = self.service(worker_agent=parent, orchestrator=True, routing=str(self.path))
            fixtures.Matrix.parent(self, parent)
            for reviewer, model in fixtures.MODELS.items():
                with self.subTest(parent=parent, reviewer=reviewer):
                    self.policy["profiles"]["primary"] = dict(agent=reviewer, model=model)
                    self.update()
                    (self.workspace / "README.md").write_text("hello\n")
                    key = self.question(parent + "-" + reviewer)
                    self.s.call("task_control", dict(task_id=key, operation="reply", message="Check plots", paths=paths))
                    task = self.wait(key)
                    self.assertEqual(task["status"], "verified", task.get("error"))
                    self.assertEqual(task["paths"], ["README.md"])
                    writer, question, answer = task["attempts"]
                    self.assertEqual([writer["phase"], question["phase"], answer["phase"]], ["work", "review", "review"])
                    self.assertEqual(answer["route"]["agent"], reviewer)
                    self.assertNotEqual(question["session_id"], answer["session_id"])
                    self.assertNotEqual(question["target_id"], answer["target_id"])
                    self.assertCountEqual(answer["report"]["checked_paths"], ["README.md", *paths])
                    self.assertEqual(self.control(key, "confirm")["status"], "completed")

    def test_large_image_set_stays_one_review_round_and_holds_dependencies_until_confirmed(self):
        self.policy["execution"]["max_review_rounds"] = 1
        self.update()
        key = self.question("plots")
        images = self.plots(45, padding=710 * 1024)  # 31 MiB. No group or report needs a copy of the full set.
        follow = self.submit("dependent", plan_id="plots", depends_on=[key])["task_id"]
        reached, release = threading.Event(), threading.Event()
        turn = fixtures.Reviewer.turn

        def pause_last(peer, directory, *args, **kwargs):
            batch = json.loads((directory / "manifest.json").read_text())["review_batch"]
            if batch["index"] == batch["total"]:
                reached.set()
                if not release.wait(10):
                    raise TimeoutError("Final reviewer not released")
            return turn(peer, directory, *args, **kwargs)

        with patch.object(fixtures.Reviewer, "turn", pause_last):
            try:
                self.s.call("task_control", dict(task_id=key, operation="reply", message="Review all 45 plots",
                                                 evidence_paths=[CSV, PATTERN]))
                self.assertTrue(reached.wait(30), self.s.call("task_status", {"task_id": key}))
                active = self.s.call("task_result", {"task_id": key})
                self.assertEqual(active["status"], "reviewing")
                self.assertEqual(active["review_progress"]["approved"], 5)
                self.assertEqual(active["attempts"][-2]["outcome"], "batch_approved")
                with self.assertRaises(ValueError):
                    self.control(key, "confirm")
                self.assertFalse(self.wait(follow, "waiting")["attempts"])
                self.assertEqual(self.s.call("read", {"path": "notes.txt"})["content"], "uncommitted\n")
            finally:
                release.set()
        result = self.wait(key)
        self.assertEqual(result["status"], "verified", result.get("error"))
        self.assertEqual(result["review_progress"]["approved"], 6)
        attempts = result["attempts"][2:]
        self.assertEqual([a["operation"] for a in attempts], ["reply"] + ["review_batch"] * 5)
        self.assertEqual([a["outcome"] for a in attempts], ["batch_approved"] * 5 + ["verified"])
        self.assertEqual({a["round"] for a in attempts}, {1})
        self.assertEqual(len({a["session_id"] for a in attempts}), 6)
        self.assertEqual(len({a["review_batch"]["set_id"] for a in attempts}), 1)
        reviewed = []
        for index, attempt in enumerate(attempts, 1):
            batch = attempt["review_batch"]
            self.assertEqual((batch["index"], batch["total"]), (index, 6))
            self.assertCountEqual(attempt["report"]["checked_paths"], ["README.md", *batch["paths"]])
            self.assertIn(CSV, batch["paths"])
            group = [path for path in batch["paths"] if path != CSV]
            self.assertLessEqual(len(group), 8)
            reviewed.extend(group)
        self.assertCountEqual(reviewed, images)
        self.assertFalse(self.wait(follow, "waiting")["attempts"])
        self.assertEqual(self.control(key, "confirm")["status"], "completed")
        self.assertEqual(self.wait(follow)["status"], "verified")
        self.assertFalse(list(self.worker_home.glob(".team-*/input")))

    def test_restart_at_second_batch_preserves_approvals_only_for_same_evidence(self):
        self.plots(9)
        for changed in (False, True):
            with self.subTest(added_evidence=changed):
                (self.workspace / "README.md").write_text("hello\n")
                name = f"restart-{changed}"
                key = self.submit(name, plan_id=name, capability="implementation", task="mode=write check legend",
                                  evidence_paths=[CSV, PATTERN])["task_id"]
                pending = self.wait(key)
                self.assertEqual(pending["status"], "needs_input", pending.get("error"))
                self.assertEqual(pending["review_progress"]["approved"], 1)
                self.s.close()
                self.s = self.service(orchestrator=True, routing=str(self.path))
                restored = self.s.call("task_status", {"task_id": key})
                self.assertEqual(restored["review_progress"], pending["review_progress"])
                reply = dict(task_id=key, operation="reply", message="units confirmed")
                if changed:
                    (self.workspace / "plots/units.csv").write_text("item,unit\nspeed,m/s\n")
                    reply["evidence_paths"] = ["plots/units.csv"]
                self.s.call("task_control", reply)
                result = self.wait(key)
                self.assertEqual(result["status"], "verified", result.get("error"))
                batches = [a["review_batch"] for a in result["attempts"] if a["phase"] == "review"]
                self.assertEqual([b["index"] for b in batches], [1, 2, 1, 2] if changed else [1, 2, 2])
                self.assertEqual(len({b["set_id"] for b in batches}), 2 if changed else 1)
                self.assertEqual(self.control(key, "confirm")["status"], "completed")

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "Requires MCP")
    def test_cli_and_mcp_merge_evidence_without_duplicate_work(self):
        import delegate_mcp

        self.s.close()
        self.short_socket_dir = service.Transport.short_socket_dir.__get__(self)
        service.Transport.serve(self, orchestrator=True, routing=str(self.path))
        cli = service.Transport.cli.__get__(self)
        # One CSV alone exceeds the source audit's 2 MiB at each revision.
        (self.workspace / CSV).write_text("model,score\n" + "example,1.0\n" * 180000)
        request = ("task", "--task", "mode=write", "--capability", "implementation", "--path", "README.md",
                   "--evidence", CSV, "--request-id", "csv")
        key = json.loads(cli(*request).stdout)["task_id"]
        with patch.object(delegate_mcp.client, "RUNTIME", self.socket_dir):
            same = delegate_mcp.delegate_task("mode=write", "implementation", paths=["README.md"],
                                              evidence_paths=[CSV], request_id="csv")
            self.assertTrue(same["repeated"])
            self.assertEqual(same["task_id"], key)
            delegate_mcp.delegate_task_wait([key], timeout=20)
            first = delegate_mcp.delegate_task_result(key)
            self.assertEqual(first["status"], "needs_input", first.get("error"))
            self.assertCountEqual(first["attempts"][-1]["report"]["checked_paths"], ["README.md", CSV])
            paths = self.plots(2)
            delegate_mcp.delegate_task_control(key, "reply", "Add the images", request_id="images",
                                               evidence_paths=[PATTERN])
            repeated = cli("task-control", key, "reply", "--message", "Add the images", "--request-id", "images",
                           "--evidence", PATTERN)
            self.assertTrue(json.loads(repeated.stdout)["repeated"])
            delegate_mcp.delegate_task_wait([key], timeout=20)
            last = delegate_mcp.delegate_task_result(key)
            self.assertEqual(last["status"], "verified", last.get("error"))
            self.assertEqual(len(last["attempts"]), 3)
            self.assertCountEqual(last["attempts"][-1]["report"]["checked_paths"], ["README.md", CSV, *paths])
            self.assertEqual(delegate_mcp.delegate_task_control(key, "confirm", "Checked all plots")["status"],
                             "completed")


if __name__ == "__main__":
    unittest.main()
