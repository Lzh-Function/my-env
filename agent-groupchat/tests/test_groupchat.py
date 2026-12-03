import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AGENTRUN = ROOT.parent / "one-node-slurm-agents-capsule"
sys.path.insert(0, str(ROOT))
os.environ.setdefault("AGENTRUN_ROOT", str(AGENTRUN))

from agent_groupchat import launch  # noqa: E402
from agent_groupchat.chat import Group  # noqa: E402
from agent_groupchat.moderator import CONCLUSION, FIRST, LEAD, MEMBER, SUM_UP, Moderator, Unavailable, is_pass  # noqa: E402


class FakeModels:
    """Answers each model's turn from a script; records what each was sent."""

    def __init__(self, group, script):
        self.group = group
        self.script = {agent: list(replies) for agent, replies in script.items()}
        self.sent = []

    def __call__(self, agent, text, on_wait):
        self.sent.append((agent, text))
        on_wait()
        reply = self.script[agent].pop(0)
        if callable(reply):
            reply = reply()
        if isinstance(reply, BaseException) or (isinstance(reply, type) and issubclass(reply, BaseException)):
            raise reply
        return reply

    def turns(self):
        return [agent for agent, _ in self.sent]


class ModeratorTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.group = Group.create(Path(self.temp.name), ["claude", "codex", "antigravity"], "claude", 5)
        self.lines = []

    def tearDown(self):
        self.temp.cleanup()

    def moderate(self, script, *said):
        models = FakeModels(self.group, script)
        moderator = Moderator(self.group, models, out=self.lines.append, sleep=lambda _: None, color=False)
        for text in said:
            self.group.say(text)
        moderator.run(once=True)
        return models

    def record(self):
        return [(e["who"], e["kind"], e["text"]) for e in self.group.entries()]

    def test_the_lead_can_answer_at_once(self):
        models = self.moderate({"claude": [f"{CONCLUSION} 進んでいます"]}, "進み具合は？")
        self.assertEqual(models.turns(), ["claude"])
        self.assertEqual(self.record(), [("user", "say", "進み具合は？"), ("claude", "conclusion", "進んでいます")])
        self.assertIn(FIRST, models.sent[0][1])
        self.assertIn("[", models.sent[0][1])
        self.assertIn("ユーザー]\n│ 進み具合は？", models.sent[0][1])
        self.assertFalse(self.group.state()["active"])

    def test_a_round_goes_to_every_model_then_back_to_the_lead(self):
        models = self.moderate({
            "claude": ["A の遅れが気になります", f"{CONCLUSION} A が遅れています"],
            "codex": ["A のバッチは昨夜失敗しています"],
            "antigravity": ["PASS"],
        }, "遅れているのは？")
        self.assertEqual(models.turns(), ["claude", "codex", "antigravity", "claude"])
        self.assertEqual([k for _, k, _ in self.record()], ["say", "say", "say", "pass", "conclusion"])
        codex_message = models.sent[1][1]
        self.assertIn(MEMBER, codex_message)
        self.assertIn("codex（あなた）", codex_message)
        self.assertIn("claude（代表）", codex_message)
        self.assertIn("A の遅れが気になります", codex_message)
        # Each model gets only what it has not seen, and never its own words.
        antigravity_message = models.sent[2][1]
        self.assertIn("A のバッチは昨夜失敗しています", antigravity_message)
        lead_message = models.sent[3][1]
        self.assertIn(LEAD, lead_message)
        self.assertNotIn("A の遅れが気になります", lead_message)
        self.assertIn("（パス）", lead_message)

    def test_when_everyone_passes_the_lead_sums_up(self):
        models = self.moderate({
            "claude": ["まず私の考え", "PASS", "まとめの答え"],
            "codex": ["pass"],
            "antigravity": ["PASS。"],
        }, "質問")
        self.assertEqual(models.turns(), ["claude", "codex", "antigravity", "claude", "claude"])
        self.assertIn(SUM_UP, models.sent[-1][1])
        self.assertEqual(self.record()[-1], ("claude", "conclusion", "まとめの答え"))
        self.assertTrue(any("全員がパスしました" in text for who, kind, text in self.record() if kind == "note"))

    def test_the_round_limit_ends_the_talk(self):
        state = self.group.state()
        state["rounds"] = 2
        self.group.save_state(state)
        models = self.moderate({
            "claude": ["1", "2", "3", f"{CONCLUSION} おわり"],
            "codex": ["a", "b"],
            "antigravity": ["x", "y"],
        }, "議論して")
        self.assertEqual(models.turns().count("codex"), 2)
        self.assertEqual(models.turns().count("claude"), 4)
        self.assertIn(SUM_UP, models.sent[-1][1])
        self.assertTrue(any("周回の上限（2）" in text for _, _, text in self.record()))

    def test_the_user_can_speak_during_the_talk(self):
        models = self.moderate({
            "claude": ["考え", f"{CONCLUSION} 了解"],
            "codex": [lambda: (self.group.say("B も見て"), "意見")[1]],
            "antigravity": ["PASS"],
        }, "質問")
        self.assertIn("ユーザー]\n│ B も見て", models.sent[2][1])
        self.assertIn("ユーザー]\n│ B も見て", models.sent[3][1])
        self.assertEqual(models.turns(), ["claude", "codex", "antigravity", "claude"])

    def test_stop_ends_the_talk_after_the_current_reply(self):
        models = self.moderate({
            "claude": ["考え"],
            "codex": [lambda: (self.group.say("/stop"), "意見")[1]],
            "antigravity": ["never asked"],
        }, "質問")
        self.assertEqual(models.turns(), ["claude", "codex"])
        self.assertIn(("codex", "say", "意見"), self.record())
        self.assertTrue(any(text == "話し合いを止めました" for _, _, text in self.record()))
        self.assertFalse(self.group.state()["active"])

    def test_a_missing_session_leaves_the_group_and_a_slow_one_gives_no_reply(self):
        models = self.moderate({
            "claude": ["考え", f"{CONCLUSION} 結論"],
            "codex": [Unavailable("ended")],
            "antigravity": [TimeoutError()],
        }, "質問")
        self.assertEqual(self.group.state()["absent"], ["codex"])
        notes = [text for _, kind, text in self.record() if kind == "note"]
        self.assertTrue(any("codex のセッションがありません" in n for n in notes))
        # A timeout is a turn without a reply (v1.0.3), not a pass.
        self.assertIn(("antigravity", "missing", "時間内に答えませんでした"), self.record())
        self.assertEqual(models.turns(), ["claude", "codex", "antigravity", "claude"])
        # Not asked again until the group is resumed.
        models = self.moderate({"claude": [f"{CONCLUSION} 2"], "antigravity": ["PASS"]}, "次")
        self.assertEqual(models.turns(), ["claude"])

    def test_the_lead_and_the_round_limit_can_be_changed(self):
        models = self.moderate({"codex": [f"{CONCLUSION} codex が答える"]}, "/lead codex", "/rounds 3", "質問")
        self.assertEqual(models.turns(), ["codex"])
        state = self.group.state()
        self.assertEqual((state["lead"], state["rounds"]), ("codex", 3))
        self.assertIn("codex（代表）（あなた）", models.sent[0][1])
        self.moderate({}, "/lead nobody")
        self.assertIn("使えない入力です", self.record()[-1][2])

    def test_a_talk_cut_off_is_summed_up_when_the_moderator_comes_back(self):
        self.group.say("質問")
        state = self.group.state()
        state["active"] = True
        self.group.save_state(state)
        self.group.append("user", "say", "質問")
        self.group.take_said()
        models = self.moderate({"claude": ["続きのまとめ"]})
        self.assertEqual(models.turns(), ["claude"])
        self.assertIn(SUM_UP, models.sent[0][1])
        self.assertEqual(self.record()[-1], ("claude", "conclusion", "続きのまとめ"))

    def test_a_long_chat_drops_the_oldest_lines(self):
        for index in range(30):
            self.group.append("codex", "say", f"{index:02d}" + "あ" * 900)
        models = self.moderate({"claude": [f"{CONCLUSION} ok"]}, "最後の質問")
        message = models.sent[0][1]
        self.assertLess(len(message), 16000)
        self.assertIn("前の発言", message)
        self.assertIn("最後の質問", message)
        self.assertNotIn("00あ", message)

    def test_a_lead_without_a_session_is_reported_once(self):
        models = self.moderate({"claude": [Unavailable("ended")]}, "質問")
        self.assertEqual(models.turns(), ["claude"])
        notes = [text for _, kind, text in self.record() if kind == "note"]
        self.assertEqual(len(notes), 2)  # left the group; the lead could not answer
        self.moderate({}, "もう一度")
        notes = [text for _, kind, text in self.record() if kind == "note"]
        self.assertEqual(len(notes), 3)
        self.assertIn("/lead で代表を替えてください", notes[-1])
        models = self.moderate({"codex": [f"{CONCLUSION} codex が答える"]}, "/lead codex", "三度目")
        self.assertEqual(models.turns(), ["codex"])

    def test_pass_is_recognised_only_alone(self):
        self.assertTrue(is_pass(" PASS "))
        self.assertTrue(is_pass("pass。"))
        self.assertFalse(is_pass("PASS ですが一点だけ"))


class LaunchScriptTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.group = Group.create(Path(self.temp.name), ["claude", "codex"], "claude", 5)
        os.environ["AGENTRUN_LAUNCHER"] = "/opt/agentrun/agentrun"

    def tearDown(self):
        self.temp.cleanup()

    def test_a_member_window_starts_an_overseer_with_the_group_settings(self):
        text = launch.member_script(self.group, "codex", "123", 3, None).read_text()
        self.assertIn("AGENTRUN_TMUX=off /opt/agentrun/agentrun overseer --agent codex --overlap 123 --no-gh-broker", text)
        self.assertIn(f"export AGENTRUN_GROUP={self.group.folder}", text)
        self.assertIn(f"export AGENTRUN_RUN_DIR_FILE={self.group.run_file('codex')}", text)
        self.assertIn("export AGENTRUN_INBOX_QUIET=2", text)
        self.assertIn("unset", text)  # Slurm variables of an old allocation are dropped
        self.assertIn("sleep 3", text)
        subprocess.run(["bash", "-n", str(self.group.windows / "codex.sh")], check=True)

    def test_a_resumed_member_continues_its_conversation(self):
        run = Path(self.temp.name) / "runs/assist_resume_1"
        text = launch.member_script(self.group, "claude", "9", 0, run).read_text()
        self.assertIn("_AGENTRUN_RESUME_CONFIRMED=1 AGENTRUN_TMUX=off /opt/agentrun/agentrun overseer resume assist_resume_1 --overlap 9", text)

    def test_the_moderator_runs_as_a_step_of_the_job(self):
        text = launch.moderator_script(self.group, "55").read_text()
        self.assertIn("srun --jobid=55 --overlap", text)
        self.assertIn(f"moderate {self.group.folder}", text)

    def test_the_manifest_is_a_valid_agentrun_extension(self):
        sys.path.insert(0, str(AGENTRUN / "runtime/agentrun"))
        import extensions

        manifest = extensions.load_manifest(ROOT)
        self.assertEqual(manifest["commands"], [{"name": "group", "run": "bin/agentgroup",
                                                 "description": manifest["commands"][0]["description"]}])

    def test_the_input_pane_writes_the_users_lines(self):
        result = subprocess.run([str(ROOT / "bin/agentgroup"), "say", str(self.group.folder)],
                                input="こんにちは\n続きが\\\nある\n/help\n\n", capture_output=True, text=True,
                                env={**os.environ, "AGENTRUN_ROOT": str(AGENTRUN)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("/lead MODEL", result.stdout)
        self.assertEqual(self.group.take_said(), ["こんにちは", "続きが\nある"])

    def test_a_step_that_ended_is_seen_even_without_cleanup(self):
        bin_dir = Path(self.temp.name) / "bin"
        bin_dir.mkdir()
        (bin_dir / "squeue").write_text('#!/bin/sh\n[ "$5" = 9 ] && { echo "slurm_load_jobs error: Invalid job id specified" >&2; exit 1; }\necho 7.0\necho 7.3\n')
        (bin_dir / "squeue").chmod(0o755)
        run = Path(self.temp.name) / "run"
        (run / "live").mkdir(parents=True)
        old_path = os.environ["PATH"]
        os.environ["PATH"] = f"{bin_dir}:{old_path}"
        try:
            for job, step, gone in (("7", "3", False), ("7", "4", True), ("9", "0", True)):
                (run / "live/slurm_job_id.txt").write_text(job)
                (run / "live/slurm_step_id.txt").write_text(step)
                self.assertEqual(launch.step_gone(run), gone, (job, step))
            (run / "live/slurm_step_id.txt").unlink()
            self.assertFalse(launch.step_gone(run))  # not known yet: assume it runs
        finally:
            os.environ["PATH"] = old_path

    def test_show_prints_the_record(self):
        self.group.append("user", "say", "質問")
        self.group.append("codex", "pass", "PASS")
        self.group.append("claude", "conclusion", "答え")
        result = subprocess.run([str(ROOT / "bin/agentgroup"), "show", str(self.group.folder)],
                                capture_output=True, text=True, env={**os.environ, "AGENTRUN_ROOT": str(AGENTRUN)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("あなた\n  質問", result.stdout)
        self.assertIn("codex （パス）", result.stdout)
        self.assertIn("claude（代表） 【結論】\n  答え", result.stdout)
        self.assertNotIn("\033[", result.stdout)


if __name__ == "__main__":
    unittest.main()
