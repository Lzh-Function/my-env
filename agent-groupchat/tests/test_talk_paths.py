"""The talk's less travelled paths (a lead that cannot answer or rests, a talk cut short by an error)
and the names the moderator's split into texts / replies / render / asker keeps importable."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AGENTRUN = ROOT.parent / "one-node-slurm-agents-capsule"
sys.path.insert(0, str(ROOT))
os.environ.setdefault("AGENTRUN_ROOT", str(AGENTRUN))

from agent_groupchat.chat import Group  # noqa: E402
from agent_groupchat.moderator import CONCLUSION, Moderator  # noqa: E402

NO_ANSWER = "代表の claude が答えられませんでした。もう一度発言するか、/lead で代表を替えてください"
LEAD_RESTS = "代表の claude は休んでいます。/rejoin claude か /lead で代表を替えてください"
CODEX_RESTS = "codex は休んでいます（/rejoin codex で戻せます）"


class Models:
    """Answers from a script: a callable is called, an exception is raised."""

    def __init__(self, script):
        self.script = {agent: list(replies) for agent, replies in script.items()}
        self.sent = []

    def __call__(self, agent, text, on_wait):
        self.sent.append((agent, text))
        on_wait()
        reply = self.script[agent].pop(0)
        if callable(reply):
            reply = reply()
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def turns(self):
        return [agent for agent, _ in self.sent]


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.group = Group.create(Path(self.temp.name), ["claude", "codex", "antigravity"], "claude", 5)
        self.lines = []

    def tearDown(self):
        self.temp.cleanup()

    def moderate(self, script, *said):
        models = Models(script)
        moderator = Moderator(self.group, models, out=self.lines.append, sleep=lambda _: None, color=False)
        for text in said:
            self.group.say(text)
        moderator.run(once=True)
        return models

    def notes(self):
        return [e["text"] for e in self.group.entries() if e["kind"] == "note"]

    def rest(self, agent):
        state = self.group.state()
        state["resting"][agent] = {"reason": "利用枠の上限に達したようです", "at": 0}
        self.group.save_state(state)


class LeadTests(Base):
    def test_a_lead_with_no_first_answer_ends_the_talk(self):
        models = self.moderate({"claude": [""]}, "質問")
        self.assertEqual(models.turns(), ["claude"])
        self.assertEqual(self.notes()[-1], NO_ANSWER)
        state = self.group.state()
        self.assertFalse(state["active"])
        self.assertEqual(state["answered"], 1)

    def test_a_lead_with_no_answer_after_a_blind_round_ends_the_talk(self):
        models = self.moderate({"claude": ["claude の考え", ""], "codex": ["codex の考え"], "antigravity": ["PASS"]},
                               "/blind on", "質問")
        self.assertEqual(models.turns(), ["claude", "codex", "antigravity", "claude"])
        self.assertEqual(self.notes()[-1], NO_ANSWER)
        self.assertFalse(self.group.state()["active"])

    def test_a_resting_lead_is_told_on_a_new_line(self):
        self.rest("claude")
        models = self.moderate({}, "質問")
        self.assertEqual(models.turns(), [])
        self.assertEqual(self.notes()[-1], LEAD_RESTS)
        self.assertFalse(self.group.state()["active"])

    def test_a_resting_lead_is_told_after_a_named_question_is_not_found(self):
        self.rest("claude")
        models = self.moderate({}, "@nobody 質問")
        self.assertEqual(models.turns(), [])
        self.assertEqual(self.notes()[-1], LEAD_RESTS)

    def test_a_resting_lead_is_told_on_a_talk_cut_off(self):
        self.group.append("user", "say", "質問")
        state = self.group.state()
        state["active"] = True
        self.group.save_state(state)
        self.rest("claude")
        models = self.moderate({})
        self.assertEqual(models.turns(), [])
        self.assertEqual(self.notes()[-2:], ["前回の話し合いが途中で切れていました。代表にまとめを頼みます", LEAD_RESTS])
        state = self.group.state()
        self.assertFalse(state["active"])
        self.assertEqual(state["answered"], 1)


class RestingMemberTests(Base):
    def test_a_resting_member_is_told_once_in_a_talk(self):
        self.rest("codex")
        models = self.moderate({"claude": ["考え", "PASS", f"{CONCLUSION} 答え"], "antigravity": ["意見", "PASS"]},
                               "質問")
        self.assertEqual(models.turns(), ["claude", "antigravity", "claude", "antigravity", "claude"])
        self.assertEqual(self.notes().count(CODEX_RESTS), 1)

    def test_a_resting_model_named_is_told(self):
        self.rest("codex")
        models = self.moderate({}, "@codex 質問")
        self.assertEqual(models.turns(), [])
        self.assertEqual(self.notes()[-1], CODEX_RESTS)


class CutShortTests(Base):
    def test_an_error_in_a_talk_leaves_it_active_for_the_next_moderator(self):
        with self.assertRaises(RuntimeError):
            self.moderate({"claude": [RuntimeError("broken")]}, "質問")
        state = self.group.state()
        self.assertTrue(state["active"])
        self.assertEqual(state.get("answered", 0), 0)

    def test_an_error_while_summing_up_again_leaves_the_talk_active(self):
        self.moderate({"claude": [f"{CONCLUSION} 答え"]}, "質問")
        with self.assertRaises(RuntimeError):
            self.moderate({"claude": [RuntimeError("broken")]}, "/fuse compare now")
        self.assertTrue(self.group.state()["active"])

    def test_stop_while_summing_up_again_ends_the_talk(self):
        self.moderate({"claude": [f"{CONCLUSION} 答え"]}, "質問")
        models = self.moderate({"claude": [lambda: (self.group.say("/stop"), "まとめ直し")[1]]}, "/fuse compare now")
        self.assertEqual(models.turns(), ["claude"])
        self.assertEqual(self.notes()[-1], "話し合いを止めました")
        state = self.group.state()
        self.assertFalse(state["active"])
        self.assertEqual(state["answered"], 1)


class ImportTests(unittest.TestCase):
    def test_the_moved_names_are_one_and_the_same_from_the_moderator(self):
        from agent_groupchat import asker, moderator, render, replies, texts

        for module, names in ((texts, ("ASKED", "BLIND", "CONCLUSION", "DEVIL", "FIRST", "FOOTER", "FUSES",
                                       "FUSE_NAMES", "LEAD", "LETTERS", "MEMBER", "MEMO", "PROPOSE", "SUM_UP",
                                       "REASONS", "FRAME", "HEADINGS")),
                              (replies, ("ERRORS", "is_pass", "is_conclusion", "error_kind", "mentions",
                                         "nomination", "acknowledgement", "split_memo", "fields_of",
                                         "framed_entry")),
                              (render, ("show", "is_hidden", "clock", "quota_text", "used_now", "percent")),
                              (asker, ("Unavailable", "Failed", "SessionAsker", "agentrun_modules",
                                       "STOP_FAILURES", "TURN_TIMEOUT", "READY_TIMEOUT"))):
            for name in names:
                self.assertIs(getattr(moderator, name), getattr(module, name), name)
        for name in moderator.__all__:
            self.assertTrue(hasattr(moderator, name), name)

    def test_launch_does_not_load_the_moderator(self):
        import subprocess

        code = ("import sys; sys.path.insert(0, sys.argv[1]); import agent_groupchat.launch; "
                "print('agent_groupchat.moderator' in sys.modules)")
        result = subprocess.run([sys.executable, "-c", code, str(ROOT)], capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), "False")


if __name__ == "__main__":
    unittest.main()
