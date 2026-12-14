"""実ホームと Wiki を使わず、出力の振り分けと再試行を確認する。"""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agent_history.index import Conversation, export_markdown


def chat(sid="abc", text="修正して"):
    markdown = (
        "# Conversation archive\n\n```json\n{}\n```\n\n"
        f"## Session: {sid} (worker, codex)\n\n```json\n{{}}\n```\n\n"
        f"### User · 2026-12-03T08:01:23Z\n\n{text}\n"
    )
    return Conversation(dict(archive_id="codex-" + sid, provider="codex", session_id=sid, metadata_json="{}",
                             markdown=markdown, title="自動名", cwd="/test", updated_at="2026-12-03T08:03:45Z"))


class WikiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.root = self.home / "workspace/LLM-Wiki"
        self.raw = self.root / "35_Agent_Sessions/10_Session_History"
        self.raw.mkdir(parents=True)
        (self.root / "scripts").mkdir()
        for name in (".llm-wiki-root", "uv.lock", "scripts/session_history.py"):
            (self.root / name).touch()
        self.env = patch.dict(os.environ, HOME=str(self.home), LLM_WIKI_ROOT="",
                              AGENT_HISTORY_DIR=str(self.home / "archive"), MIZUNO_LAB_WSL_HISTORY_STAGE="")
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_boundary_alone_is_noise(self):
        self.assertTrue(chat(text="Side conversation boundary.").noise)
        self.assertFalse(chat(text="Side conversation boundary.\n実際の依頼").noise)
        self.assertFalse(chat(text="Side conversation boundary.\n\n### Assistant · 2026-12-03T08:02:23Z\n\n回答").noise)

    @patch("agent_history.wiki.subprocess.run")
    def test_hosts_stay_separate_and_only_selected_ids_are_sent(self, run):
        for host in ["home-wsl", "mizuno-lab-wsl"]:
            export_markdown([chat(), chat("other")], self.raw, host=host)
            export_markdown([chat()], self.raw, host=host)
            args, kw = run.call_args
            self.assertEqual(kw["cwd"], self.root)
            self.assertEqual(kw["env"]["LLM_WIKI_ROOT"], str(self.root))
            self.assertIn("--from-export", args[0])
            selected = json.loads(kw["input"])
            self.assertEqual(list(selected), ["codex-abc"])
            self.assertTrue((self.home / f"{host}-history-staging" / selected["codex-abc"]).exists())
        self.assertFalse(list(self.raw.iterdir()))

    @patch("agent_history.wiki.subprocess.run")
    def test_unmounted_untrusted_or_failed_never_writes_originals(self, run):
        run.side_effect = subprocess.CalledProcessError(1, "uv")
        with self.assertRaisesRegex(ValueError, "未完了"):
            export_markdown([chat()], self.raw, host="home-wsl")
        self.assertTrue(list((self.home / "home-wsl-history-staging").glob("*.md")))
        (self.root / ".llm-wiki-root").unlink()
        for path in (self.raw, self.raw / "nested", self.home / "other/35_Agent_Sessions/10_Session_History"):
            with self.assertRaises(ValueError):
                export_markdown([chat()], path, host="home-wsl")
        self.assertEqual(run.call_count, 1)
        self.assertFalse(list(self.raw.iterdir()))
