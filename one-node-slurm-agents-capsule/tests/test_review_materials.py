"""Supplemental evidence uses real files and Git rules, independent of provider clients."""
import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime/agentrun"))

import review_materials as materials

PNG = b"\x89PNG\r\n\x1a\n"
CSV = b'"task","token","keys","seed","score"\n"a",1234,456,1,0.988\n'


class ReviewMaterials(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name) / "workspace"
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)

    def put(self, name, data=PNG):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_45_images_and_references_are_read_one_group_at_a_time(self):
        common = ["conditions.json", "records_long.csv"]
        self.put(common[0], b'{"font":"Sans"}')
        self.put(common[1], CSV)
        images = [f"plots/fig_{i:02}.png" for i in range(45)]
        for i, name in enumerate(reversed(images)):
            path = self.put(name, PNG + bytes([i]))
            # About 31 MiB in total, without retaining or writing 31 MiB of sample data.
            with path.open("ab") as stream:
                stream.truncate(720 * 1024)
        self.put("plots/other.png")
        self.put("plots/not-selected/fig_nested.png")
        requests = ["plots/fig_*.png", "plots/fig_0?.png", images[0], *reversed(common), common[1]]
        with patch.object(os, "scandir", wraps=os.scandir) as scan:
            plan = materials.prepare(self.repo, requests)
        self.assertEqual(scan.call_count, 1)
        self.assertGreater(plan["bytes"], 31 * 1024 * 1024)
        self.assertLess(len(json.dumps(plan)), 20000)
        self.assertEqual(plan["common"], common)
        self.assertEqual(list(map(len, plan["groups"])), [8, 8, 8, 8, 8, 5])
        self.assertEqual([path for group in plan["groups"] for path in group], images)
        self.assertEqual(plan["hashes"]["records_long.csv"], hashlib.sha256(CSV).hexdigest())
        self.assertEqual(plan, materials.prepare(self.repo, list(reversed(requests))))
        restored = json.loads(json.dumps(plan, sort_keys=True))
        with patch.object(materials, "read_file", wraps=materials.read_file) as read:
            for index, group in enumerate(plan["groups"]):
                expected = common + group
                read.reset_mock()
                self.assertEqual(materials.batch_paths(restored, index), expected)
                captured = materials.capture(self.repo, restored, index)
                self.assertEqual(list(captured), expected)
                self.assertEqual([call.args[0] for call in read.call_args_list], [self.repo / n for n in expected])
                self.assertEqual(captured["records_long.csv"], CSV)
                self.assertTrue(all(hashlib.sha256(blob).hexdigest() == plan["hashes"][name]
                                    for name, blob in captured.items()))
        self.assertTrue(materials.matches(self.repo, restored))

    def test_patterns_are_frozen_and_primary_scope_is_separate(self):
        self.put("fig1.png")
        self.put("fig2.png")
        self.put("other.pdf", b"%PDF-1.7\n")
        requests = ["fig*.png", "fig2.png", "other.pdf"]
        plan = materials.prepare(self.repo, requests, primary=["fig2.png"])
        self.assertEqual(materials.batch_paths(plan, 0), ["other.pdf", "fig1.png"])
        self.put("fig3.png")
        self.assertTrue(materials.matches(self.repo, plan))
        self.assertNotIn("fig3.png", materials.capture(self.repo, plan, 0))
        new = materials.prepare(self.repo, requests, primary=["fig2.png"])
        self.assertEqual(new["groups"], [["fig1.png", "fig3.png"]])
        with self.assertRaises(ValueError):
            materials.prepare(self.repo, ["fig2.png"], primary=["fig2.png"])
        with self.assertRaisesRegex(ValueError, "No review material"):
            materials.prepare(self.repo, ["fig1.png", "missing*.png"])
        with self.assertRaises(ValueError):
            materials.prepare(self.repo, ["missing.png"])

    def test_repeated_glob_at_file_limit_counts_each_frozen_name_once(self):
        for i in range(256):
            self.put(f"plots/fig_{i:03}.png")
        pattern = ["plots/fig_*.png"]
        original = materials.prepare(self.repo, pattern)
        frozen = original["hashes"].keys()
        with patch.object(materials, "read_file", wraps=materials.read_file) as read:
            self.assertEqual(materials.prepare(self.repo, pattern, frozen=frozen), original)
            self.assertEqual(read.call_count, 256)
        self.put("plots/fig_256.png")
        self.assertEqual(materials.prepare(self.repo, [], frozen=frozen), original)
        for extra in [pattern, ["plots/fig_256.png"]]:
            with self.subTest(extra=extra), patch.object(materials, "read_file") as read:
                with self.assertRaisesRegex(ValueError, "256 files"):
                    materials.prepare(self.repo, extra, frozen=frozen)
                read.assert_not_called()

    def test_recheck_retains_and_revalidates_every_frozen_file(self):
        image = self.put("fig1.png")
        original = materials.prepare(self.repo, ["fig*.png"])
        frozen = original["hashes"]
        self.put("fig2.png")
        self.put("data.csv", CSV)
        image.write_bytes(PNG + b"updated")
        new = materials.prepare(self.repo, ["data.csv"], frozen=frozen)
        self.assertEqual(new["groups"], [["fig1.png"]])
        self.assertNotEqual(new["hashes"]["fig1.png"], frozen["fig1.png"])
        with self.assertRaises(ValueError):
            materials.prepare(self.repo, ["fig*.png"], primary=["fig1.png"], frozen=frozen)
        for invalid in [None, "fig1.png", ["fig*.png"], ["../outside"], ["fig1.png"] * 257]:
            with self.subTest(invalid=str(invalid)[:24]), self.assertRaises(ValueError):
                materials.prepare(self.repo, ["data.csv"], frozen=invalid)
        self.put(".gitignore", b"fig1.png\n")
        with self.assertRaisesRegex(ValueError, "Ignored files"):
            materials.prepare(self.repo, ["fig2.png"], frozen=frozen)
        (self.repo / ".gitignore").unlink()
        image.unlink()
        with self.assertRaisesRegex(ValueError, "fig1.png"):
            materials.prepare(self.repo, ["fig*.png"], frozen=frozen)

    def test_common_and_image_budgets_are_independent(self):
        self.assertEqual(materials.limits()["images_per_batch"], 8)
        self.assertEqual(materials.limits()["files"], 256)
        self.put("a.png")
        self.put("b.png")
        self.put("c.png", PNG + b"1")
        self.put("data.csv", CSV)
        size = 3 * len(PNG) + 1 + len(CSV)
        with patch.multiple(materials, MAX_IMAGE=9, MAX_COMMON=len(CSV), BATCH_BYTES=16, MAX_BYTES=size):
            plan = materials.prepare(self.repo, ["*.png", "data.csv"])
            self.assertEqual(plan["groups"], [["a.png", "b.png"], ["c.png"]])
            self.assertEqual(plan["bytes"], size)
            self.assertTrue(materials.matches(self.repo, plan))
            with patch.object(materials, "MAX_BYTES", size - 1), self.assertRaises(ValueError):
                materials.prepare(self.repo, ["*.png", "data.csv"])
            with patch.object(materials, "MAX_IMAGE", 8), self.assertRaises(ValueError):
                materials.prepare(self.repo, ["c.png"])
            self.put("other.txt", b"x")
            with self.assertRaises(ValueError):
                materials.prepare(self.repo, ["data.csv", "other.txt"])
        with patch.object(materials, "MAX_FILES", 2), self.assertRaises(ValueError):
            materials.prepare(self.repo, ["*.png"])
        with patch.object(materials.parent_discovery, "MAX_ENTRIES", 1), self.assertRaises(ValueError):
            materials.prepare(self.repo, ["*.png"])

    def test_supported_formats_and_empty_image_set(self):
        refs = {"集計/実験 1.csv": CSV, "notes.md": "数値 111".encode(), "doc.pdf": b"%PDF-1.7\n\xff",
                "src/plotstyle.py": b"colors = ['white']"}
        for name, content in refs.items():
            self.put(name, content)
        plan = materials.prepare(self.repo, list(refs))
        self.assertEqual(plan["groups"], [[]])
        self.assertEqual(materials.capture(self.repo, plan, 0), refs)
        images = {"1.PNG": PNG, "2.jpg": b"\xff\xd8\xff", "3.jpeg": b"\xff\xd8\xff",
                  "4.webp": b"RIFF1234WEBP", "5.gif": b"GIF87a", "6.GIF": b"GIF89a"}
        for name, content in images.items():
            self.put(name, content)
        plan = materials.prepare(self.repo, list(images))
        self.assertEqual(plan["common"], [])
        self.assertEqual(materials.capture(self.repo, plan, 0), images)

    def test_invalid_or_credential_bearing_inputs_are_rejected(self):
        invalid = {"a.webp": b"RIFF1234WAVE", "b.gif": PNG, "c.pdf": b"x", "d.png": b"bad",
                   "bad.csv": b"\xff", "e.bin": b"zero\x00", "f.txt": b"token = 'private'",
                   "ignored.log": b"123\napi-key: hidden"}
        for name, data in invalid.items():
            self.put(name, data)
            with self.subTest(name=name), self.assertRaises(ValueError):
                materials.prepare(self.repo, [name])
        self.put("ok.png")
        with self.assertRaises(ValueError):
            materials.prepare(self.repo, ["*.png"])

    def test_invalid_requests_are_rejected_before_discovery(self):
        inputs = ["fig_*.png", "plots/fig?.png", "fig_*.png"]
        self.assertEqual(materials.validate_requests(inputs), inputs[:2])
        for value in [[], "foo", None, [1], [True], [[]], [{}], ["fig.png"] * 257]:
            with self.subTest(value=repr(value)[:24]), self.assertRaises(ValueError):
                materials.validate_requests(value)
        for name in ["", ".", "..", "d/../x", "/tmp/x", "C:\\path", "d//e", "prefix/", "line\nbreak",
                     "*", "??", "a/**/b.png", "a?/b.png", "a**.png", "a[0].png", "a{1,2}.png",
                     "a/.env", ".agent-runs/work", "archive/k.PEM", ".ssh/file", "creDENTIAls.json",
                     "token.txt", "private_key.txt", "plots/sessION_Log.csv", "secrets/fig_*.png"]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                materials.validate_requests([name])

    def test_unsafe_match_rejects_the_whole_set(self):
        self.put(".gitignore", b"ignored/*.png\n")
        self.put("ignored/img.png")
        self.put("privacy/img_api_key.png")
        self.put("hidden/.plot.png")
        outside = self.put("../outside/img.png")
        self.put("soft/ok.png")
        (self.repo / "soft/img.png").symlink_to(outside)
        self.put("hard/ok.png")
        os.link(outside, self.repo / "hard/img.png")
        (self.repo / "alias").symlink_to(outside.parent)
        self.put("special/ok.png")
        os.mkfifo(self.repo / "special/img.png")
        self.put("nested/.git", b"gitdir: somewhere")
        self.put("nested/img.png")
        self.put("directory/img.png/ok.png")
        for d in ["ignored", "privacy", "hidden", "soft", "hard", "alias", "special", "nested", "directory"]:
            self.put(f"{d}/valid.png")
            with self.subTest(folder=d), self.assertRaises(ValueError):
                materials.prepare(self.repo, [d + "/*.png"])

    def test_modified_material_or_ignore_rule_invalidates_approval(self):
        self.put("data.csv", CSV)
        self.put("a.png")
        image = self.put("b.png", PNG + b"2")
        with patch.object(materials, "BATCH_IMAGES", 1):
            plan = materials.prepare(self.repo, ["data.csv", "*.png"])
            image.write_bytes(PNG + b"3")
            self.assertIn("a.png", materials.capture(self.repo, plan, 0))
            self.assertFalse(materials.matches(self.repo, plan))
            with self.assertRaises(ValueError):
                materials.capture(self.repo, plan, 1)
            image.write_bytes(PNG + b"2")
            self.assertTrue(materials.matches(self.repo, plan))
            self.put(".gitignore", b"data.csv\n")
            with patch.object(materials, "read_file", side_effect=AssertionError("read an ignored file")):
                self.assertFalse(materials.matches(self.repo, plan))
                for index in (0, 1):
                    with self.assertRaises(ValueError):
                        materials.capture(self.repo, plan, index)

    def test_confirmation_uses_exact_bytes_but_does_not_rescan_large_text_for_credentials(self):
        csv = self.put("records.csv", CSV)
        with patch.object(materials.parent_artifact, "page", wraps=materials.parent_artifact.page) as scan:
            plan = materials.prepare(self.repo, ["records.csv"])
            self.assertEqual(scan.call_count, 1)
            self.assertEqual(materials.capture(self.repo, plan, 0)["records.csv"], CSV)
            self.assertEqual(scan.call_count, 2)
            self.assertTrue(materials.matches(self.repo, plan))
            csv.write_bytes(b"a" * len(CSV))
            self.assertFalse(materials.matches(self.repo, plan))
            csv.write_bytes(CSV + b"x")
            self.assertFalse(materials.matches(self.repo, plan))
            self.assertEqual(scan.call_count, 2)

    def test_replaced_path_components_are_checked_on_every_read(self):
        ref = self.put("figures/detail.png")
        plan = materials.prepare(self.repo, ["figures/*.png"])
        self.put("figures/.git/index", b"x")
        with self.assertRaises(ValueError):
            materials.capture(self.repo, plan, 0)
        self.assertFalse(materials.matches(self.repo, plan))
        (self.repo / "figures").rename(self.repo / "renamed")
        (self.repo / "figures").symlink_to(self.repo / "renamed")
        self.assertTrue(ref.exists())
        with self.assertRaises(ValueError):
            materials.capture(self.repo, plan, 0)
        self.assertFalse(materials.matches(self.repo, plan))

    def test_tampered_plans_never_override_partition_or_path_restrictions(self):
        self.put("a.png")
        self.put("b.png")
        self.put("records.csv", CSV)
        plan = materials.prepare(self.repo, ["*.png", "records.csv"])
        for index in (-1, True, 1, 0.0, "0", None):
            with self.subTest(index=index), self.assertRaises(ValueError):
                materials.capture(self.repo, plan, index)
        for change in [{"hashes": {}}, {"hashes": []}, {"sizes": None}, {"bytes": True},
                       {"common": []}, {"groups": [["a.png"], ["b.png"]]}, {"groups": [["a.png"]]},
                       {"groups": [["a.png", "../b.png"]]}, {"groups": [["b.png", "a.png"]]}]:
            bad = plan | change
            self.assertFalse(materials.matches(self.repo, bad))
            with self.assertRaises(ValueError):
                materials.capture(self.repo, bad, 0)
        for field, value in [("sizes", 0), ("sizes", -1), ("sizes", 8.0), ("hashes", "0" * 64), ("hashes", [])]:
            bad = copy.deepcopy(plan)
            bad[field]["a.png"] = value
            self.assertFalse(materials.matches(self.repo, bad))
            with self.assertRaises(ValueError):
                materials.capture(self.repo, bad, 0)
        self.put("API_KEY.png")
        bad = copy.deepcopy(plan)
        for field in ("sizes", "hashes"):
            bad[field]["API_KEY.png"] = bad[field].pop("a.png")
        bad["groups"] = [["API_KEY.png", "b.png"]]
        self.assertFalse(materials.matches(self.repo, bad))
        with self.assertRaises(ValueError):
            materials.capture(self.repo, bad, 0)
