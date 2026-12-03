"""v1.0.4: a blind first round, proposals picked with the authors hidden (/propose, /pick), ways to
sum up (/fuse), memos for the user only, whispers to one model, the devil's advocate and roles."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AGENTRUN = ROOT.parent / "one-node-slurm-agents-capsule"
sys.path.insert(0, str(ROOT))
os.environ.setdefault("AGENTRUN_ROOT", str(AGENTRUN))

from agent_groupchat.chat import Group  # noqa: E402
from agent_groupchat.moderator import (BLIND, CONCLUSION, DEVIL, FIRST, FUSES, LEAD, MEMBER, PROPOSE, SUM_UP,  # noqa: E402
                                       Moderator, show, split_memo)


class Models:
    def __init__(self, group, script):
        self.group = group
        self.script = {agent: list(replies) for agent, replies in script.items()}
        self.sent = []

    def __call__(self, agent, text, on_wait):
        self.sent.append((agent, text))
        on_wait()
        reply = self.script[agent].pop(0)
        return reply() if callable(reply) else reply

    def turns(self):
        return [agent for agent, _ in self.sent]

    def to(self, agent):
        return [text for name, text in self.sent if name == agent]


class Parallel(Models):
    """Sessions that take a message and are waited on later (all asked at once)."""

    def __init__(self, group, script):
        super().__init__(group, script)
        self.events = []

    def send(self, agent, text, on_wait):
        self.sent.append((agent, text))
        self.events.append(("send", agent))
        return {"agent": agent}

    def receive(self, handle, on_wait):
        self.events.append(("receive", handle["agent"]))
        on_wait()
        return self.script[handle["agent"]].pop(0)


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.group = Group.create(Path(self.temp.name), ["claude", "codex", "antigravity"], "claude", 5)
        self.lines = []

    def tearDown(self):
        self.temp.cleanup()

    def moderate(self, script, *said, models=None):
        models = models or Models(self.group, script)
        moderator = Moderator(self.group, models, out=self.lines.append, sleep=lambda _: None, color=False)
        moderator.shuffle = lambda agents: agents.reverse()  # a known order for the letters
        for text in said:
            self.group.say(text)
        moderator.run(once=True)
        return models

    def record(self):
        return [(e["who"], e["kind"], e["text"]) for e in self.group.entries()]

    def notes(self):
        return [text for _, kind, text in self.record() if kind == "note"]


class BlindTests(Base):
    def test_everyone_answers_without_seeing_the_others_then_the_lead_weighs_them(self):
        models = self.moderate({
            "claude": ["claude の独立した考え", f"{CONCLUSION} 3 つを踏まえた答え"],
            "codex": ["codex の独立した考え"],
            "antigravity": ["PASS"],
        }, "/blind on", "どう思う？")
        self.assertEqual(models.turns(), ["claude", "codex", "antigravity", "claude"])
        for agent in ("claude", "codex", "antigravity"):
            first = models.to(agent)[0]
            self.assertIn(BLIND, first)
            self.assertNotIn("独立した考え", first)  # nobody saw another's answer
        weigh = models.to("claude")[1]
        self.assertIn(LEAD, weigh)
        self.assertIn("codex の独立した考え", weigh)
        self.assertEqual([k for _, k, _ in self.record() if k != "note"],
                         ["say", "say", "say", "pass", "conclusion"])

    def test_a_blind_answer_is_never_a_conclusion(self):
        self.moderate({"claude": [f"{CONCLUSION} 先に決めます", f"{CONCLUSION} 答え"], "codex": ["a"], "antigravity": ["b"]},
                      "/blind on", "質問")
        self.assertIn(("claude", "say", f"{CONCLUSION} 先に決めます"), self.record())

    def test_sessions_that_allow_it_are_all_asked_before_any_is_awaited(self):
        class Lead(Parallel):
            def __call__(self, agent, text, on_wait):  # the lead's turn after the blind round
                self.sent.append((agent, text))
                return f"{CONCLUSION} まとめ"

        models = Lead(self.group, {"claude": ["c"], "codex": ["x"], "antigravity": ["y"]})
        self.moderate({}, "/blind on", "質問", models=models)
        self.assertEqual(models.events[:3], [("send", "claude"), ("send", "codex"), ("send", "antigravity")])
        self.assertEqual([e for e in models.events[3:]], [("receive", "claude"), ("receive", "codex"),
                                                         ("receive", "antigravity")])
        self.assertEqual(self.record()[-1], ("claude", "conclusion", "まとめ"))

    def test_muted_models_sit_out_the_blind_round(self):
        models = self.moderate({"claude": ["c", f"{CONCLUSION} 答え"], "codex": ["x"]},
                               "/blind on", "/mute antigravity", "質問")
        self.assertNotIn("antigravity", models.turns())


class ProposalTests(Base):
    def test_proposals_are_shown_without_names_until_one_is_picked(self):
        models = self.moderate({"claude": ["案その1"], "codex": ["案その2"], "antigravity": ["案その3"]},
                               "/propose どの設計がよい？")
        for agent in ("claude", "codex", "antigravity"):
            self.assertIn(PROPOSE, models.to(agent)[0])
            self.assertIn("どの設計がよい？", models.to(agent)[0])
        proposals = [e for e in self.group.entries() if e["kind"] == "proposal"]
        # reversed order: antigravity A, codex B, claude C
        self.assertEqual([(e["who"], e["label"]) for e in proposals], [("antigravity", "A"), ("codex", "B"), ("claude", "C")])
        screen = "\n".join(self.lines)
        self.assertIn("案 A\n  案その3", screen)
        for name in ("claude", "codex", "antigravity"):
            self.assertNotIn(f"案 A（{name}）", screen)
        self.assertIn("/pick A|B|C", self.notes()[-1])
        # `agentrun group show` hides them too until the pick.
        shown = subprocess.run([str(ROOT / "bin/agentgroup"), "show", str(self.group.folder)], capture_output=True,
                               text=True, env={**os.environ, "AGENTRUN_ROOT": str(AGENTRUN)}).stdout
        self.assertIn("案 B\n", shown)
        self.assertNotIn("案 B（codex）", shown)
        self.moderate({}, "/pick b")
        self.assertIn("B（codex）を選びました", self.notes()[-1])
        self.assertIn("A は antigravity、B は codex、C は claude", self.notes()[-1])
        vote = json.loads((self.group.folder / "votes.jsonl").read_text().splitlines()[-1])
        self.assertEqual((vote["picked"], vote["question"]), ("codex", "どの設計がよい？"))
        shown = subprocess.run([str(ROOT / "bin/agentgroup"), "show", str(self.group.folder)], capture_output=True,
                               text=True, env={**os.environ, "AGENTRUN_ROOT": str(AGENTRUN)}).stdout
        self.assertIn("案 B（codex）", shown)
        self.assertFalse(self.group.state()["active"])

    def test_pick_without_proposals_and_pick_none(self):
        self.moderate({}, "/pick A")
        self.assertIn("選べる案はありません", self.notes()[-1])
        self.moderate({"claude": ["1"], "codex": ["2"], "antigravity": ["3"]}, "/propose 質問")
        self.moderate({}, "/pick Z")
        self.assertIn("/pick A|B|C|none", self.notes()[-1])
        self.moderate({}, "/pick none")
        self.assertIn("どの案も選びませんでした", self.notes()[-1])
        self.assertIsNone(json.loads((self.group.folder / "votes.jsonl").read_text().splitlines()[-1])["picked"])

    def test_a_single_proposal_is_shown_with_its_name(self):
        self.moderate({"claude": ["案"], "codex": [""], "antigravity": [""]}, "/propose 質問")
        self.assertIn("名前を伏せずに出します", self.notes()[-1])
        self.assertFalse(self.group.state()["proposal"]["open"])

    def test_propose_needs_a_question(self):
        self.moderate({}, "/propose")
        self.assertIn("/propose のあとに質問を", self.notes()[-1])


class ProposalReviewTests(Base):
    """What the v1.0.4 review found: a pass, a stop or a crash in the round, memos and the status
    line naming the authors, a second /propose, /propose during a talk."""

    def test_a_pass_is_no_proposal_and_does_not_stop_the_moderator(self):
        self.moderate({"claude": ["案1"], "codex": ["PASS"], "antigravity": ["案3"]}, "/propose 質問")
        kinds = [(w, k) for w, k, _ in self.record() if k not in ("note",)]
        self.assertNotIn(("codex", "pass"), kinds)
        self.assertEqual(self.group.state()["proposal"]["labels"], {"A": "antigravity", "C": "claude"})
        self.assertIn("/pick A|C", self.notes()[-1])

    def test_a_stop_in_the_round_still_lets_the_user_pick(self):
        self.moderate({"claude": ["案1"], "codex": [lambda: (self.group.say("/stop"), "案2")[1]], "antigravity": ["案3"]},
                      "/propose 質問")
        proposal = self.group.state()["proposal"]
        self.assertEqual(sorted(proposal["labels"]), ["A", "B", "C"])
        self.assertTrue(proposal["open"])
        self.moderate({}, "/pick A")
        self.assertIn("A（antigravity）を選びました", self.notes()[-1])

    def test_a_round_cut_off_by_the_moderator_stopping_is_closed_on_resume(self):
        self.group.append("user", "say", "質問", propose=True)
        since = self.group.entries()[-1]["n"]
        self.group.append("codex", "proposal", "案", label="A")
        self.group.append("claude", "proposal", "案", label="B")
        state = self.group.state()
        state.update(active=True, proposal={"labels": {}, "entries": [], "open": True, "since": since, "collecting": True})
        self.group.save_state(state)
        models = self.moderate({})
        self.assertEqual(models.turns(), [])  # not summed up by the lead
        self.assertIn("/pick A|B", self.notes()[-1])
        self.assertFalse(self.group.state()["proposal"]["collecting"])

    def test_memos_and_the_status_line_do_not_name_the_authors(self):
        self.moderate({"claude": ["案1\n【メモ】自信なし"], "codex": ["案2"], "antigravity": ["案3"]}, "/propose 質問")
        screen = "\n".join(self.lines)
        self.assertIn("案 C のメモ（ほかのモデルには渡していません）\n  自信なし", screen)
        self.assertNotIn("claude（代表） のメモ", screen)
        self.assertIn("3 つの案を、互いの答えを見せずに集めています", screen)
        self.assertNotIn("claude、codex", screen)
        self.assertNotIn("codex、antigravity", screen)
        self.lines.clear()
        self.moderate({}, "/pick C")
        shown = subprocess.run([str(ROOT / "bin/agentgroup"), "show", str(self.group.folder)], capture_output=True,
                               text=True, env={**os.environ, "AGENTRUN_ROOT": str(AGENTRUN)}).stdout
        self.assertIn("claude（代表） のメモ", shown)  # revealed after the pick

    def test_a_second_propose_closes_the_first_without_revealing_it_silently(self):
        self.moderate({"claude": ["1"], "codex": ["2"], "antigravity": ["3"]}, "/propose 一つ目")
        self.moderate({"claude": ["4"], "codex": ["5"], "antigravity": ["6"]}, "/propose 二つ目")
        self.assertTrue(any("前の案はまだ選ばれていなかったので" in n for n in self.notes()))
        votes = [json.loads(line) for line in (self.group.folder / "votes.jsonl").read_text().splitlines()]
        self.assertEqual((votes[0]["question"], votes[0]["picked"]), ("一つ目", None))
        self.assertTrue(self.group.state()["proposal"]["open"])

    def test_propose_during_a_talk_is_refused_not_lost(self):
        models = self.moderate({
            "claude": ["考え", f"{CONCLUSION} 答え"],
            "codex": [lambda: (self.group.say("/propose 別の質問"), "意見")[1]],
            "antigravity": ["PASS"],
        }, "質問")
        self.assertIn("話し合いの最中は /propose を使えません", "\n".join(self.notes()))
        self.assertNotIn("別の質問", "".join(text for _, text in models.sent))

    def test_a_late_reply_keeps_its_memo_for_the_user(self):
        class Late(Models):
            def late(self, pending, until=None):
                return True, "遅れた返事\n【メモ】本当は反対"

        state = self.group.state()
        state["pending"] = {"codex": {"id": "old", "run": "/runs/codex"}}
        self.group.save_state(state)
        models = Late(self.group, {"codex": ["今の返事"], "claude": [f"{CONCLUSION} 答え"]})
        self.moderate({}, "@codex 質問", models=models)
        self.assertIn(("codex", "late", "遅れた返事"), self.record())
        self.assertIn(("codex", "memo", "本当は反対"), self.record())
        models = self.moderate({"claude": [f"{CONCLUSION} 答え"]}, "次")
        self.assertNotIn("本当は反対", models.to("claude")[0])

    def test_a_memo_only_reply_is_a_pass_not_a_failure(self):
        self.moderate({"claude": ["考え", "PASS", "まとめ"], "codex": ["【メモ】言うことはないです"], "antigravity": ["PASS"]},
                      "質問")
        self.assertIn(("codex", "pass", "PASS"), self.record())
        self.assertEqual(self.group.state()["failures"], {})

    def test_an_unmarked_sum_up_with_a_memo_is_still_the_conclusion(self):
        self.moderate({"claude": ["考え", "PASS", "まとめです\n反対意見：なし\n【メモ】迷った"], "codex": ["PASS"],
                       "antigravity": ["PASS"]}, "質問")
        entries = self.group.entries()
        conclusion = [e for e in entries if e["kind"] == "conclusion"]
        self.assertEqual(len(conclusion), 1)
        self.assertEqual(conclusion[0]["fields"], {"反対意見": "なし"})
        self.assertEqual((entries[-1]["kind"], entries[-1]["text"]), ("memo", "迷った"))


class FuseTests(Base):
    def test_the_lead_sums_up_in_the_chosen_way(self):
        models = self.moderate({"claude": ["考え", "PASS", "まとめ"], "codex": ["PASS"], "antigravity": ["PASS"]},
                               "/fuse compare", "質問")
        self.assertIn(FUSES["compare"], models.to("claude")[1])  # LEAD
        self.assertIn(FUSES["compare"], models.to("claude")[2])  # SUM_UP
        self.assertNotIn(FUSES["compare"], models.to("codex")[0])
        self.assertEqual(self.group.state()["fuse"], "compare")

    def test_now_sums_up_the_last_talk_again(self):
        self.moderate({"claude": [f"{CONCLUSION} 最初の答え"]}, "質問")
        models = self.moderate({"claude": [f"{CONCLUSION} 選択肢 1 と 2"]}, "/fuse checklist now")
        self.assertEqual(models.turns(), ["claude"])
        self.assertIn(SUM_UP.replace(FUSES["merge"], "")[:20], models.to("claude")[0])
        self.assertIn(FUSES["checklist"], models.to("claude")[0])
        self.assertEqual(self.record()[-1], ("claude", "conclusion", "選択肢 1 と 2"))
        self.assertFalse(self.group.state()["active"])

    def test_now_does_not_swallow_a_new_line(self):
        self.moderate({"claude": [f"{CONCLUSION} 最初の答え"]}, "質問")
        models = self.moderate({"claude": [f"{CONCLUSION} 新しい質問への答え"]}, "/fuse compare now", "新しい質問")
        self.assertEqual(len(models.turns()), 1)
        self.assertIn("締め直しはやめて", "\n".join(self.notes()))
        self.assertIn(FIRST, models.to("claude")[0])

    def test_now_with_no_talk_says_so(self):
        self.moderate({}, "/fuse compare now")
        self.assertIn("締め直す話し合いがありません", self.notes()[-1])


class MemoWhisperTests(Base):
    def test_a_memo_reaches_the_user_and_not_the_other_models(self):
        models = self.moderate({
            "claude": ["A 案がよいと思います\n【メモ】実は B 案も捨てがたいです", f"{CONCLUSION} A 案"],
            "codex": ["賛成"],
            "antigravity": ["PASS"],
        }, "どちら？")
        self.assertIn(("claude", "say", "A 案がよいと思います"), self.record())
        self.assertIn(("claude", "memo", "実は B 案も捨てがたいです"), self.record())
        for agent in ("codex", "antigravity"):
            self.assertNotIn("捨てがたい", "".join(models.to(agent)))
        self.assertIn("claude（代表） のメモ（ほかのモデルには渡していません）\n  実は B 案も捨てがたいです", "\n".join(self.lines))
        self.assertEqual(split_memo("PASS\n【メモ】 迷いました"), ("PASS", "迷いました"))
        self.assertEqual(split_memo("本文だけ"), ("本文だけ", ""))

    def test_a_pass_with_a_memo_is_a_pass(self):
        self.moderate({"claude": ["考え", "PASS", "まとめ"], "codex": ["PASS\n【メモ】本当は反対"], "antigravity": ["PASS"]},
                      "質問")
        self.assertIn(("codex", "pass", "PASS"), self.record())
        self.assertIn(("codex", "memo", "本当は反対"), self.record())

    def test_a_whisper_goes_to_one_model_only_and_starts_no_talk(self):
        models = self.moderate({}, "/whisper codex 反対の立場で話してください")
        self.assertEqual(models.turns(), [])
        self.assertIn(("user", "whisper", "反対の立場で話してください"), self.record())
        self.assertIn("あなた → codex（耳打ち）", "\n".join(self.lines))
        models = self.moderate({"claude": ["考え", f"{CONCLUSION} 答え"], "codex": ["反対です"], "antigravity": ["PASS"]},
                               "質問")
        self.assertIn("ユーザー → あなただけ]\n│ 反対の立場で話してください", models.to("codex")[0])
        self.assertNotIn("反対の立場", models.to("claude")[0] + models.to("antigravity")[0] + models.to("claude")[1])
        self.moderate({}, "/whisper nobody x")
        self.assertIn("使い方: /whisper", self.notes()[-1])


class RoleTests(Base):
    def test_the_devils_advocate_must_object(self):
        models = self.moderate({"claude": ["考え", f"{CONCLUSION} 答え"], "codex": ["弱点はここです"], "antigravity": ["PASS"]},
                               "/devil codex", "質問")
        self.assertTrue(models.to("codex")[0].rstrip().endswith(DEVIL + MEMBER))
        self.assertNotIn(DEVIL, models.to("antigravity")[0])
        self.assertNotIn(DEVIL, models.to("claude")[0])
        self.moderate({}, "/devil off")
        self.assertIsNone(self.group.state()["devil"])

    def test_roles_are_told_every_turn(self):
        models = self.moderate({"claude": ["考え", f"{CONCLUSION} 答え"], "codex": ["a"], "antigravity": ["b"]},
                               "/role antigravity 実装の手間を見積もる係", "質問")
        self.assertIn("あなたの役割：実装の手間を見積もる係", models.to("antigravity")[0])
        self.assertNotIn("あなたの役割", models.to("codex")[0])
        self.moderate({}, "/role antigravity off")
        self.assertEqual(self.group.state()["roles"], {})

    def test_instructions_mention_the_memo(self):
        for instruction in (FIRST, MEMBER, LEAD, SUM_UP, BLIND, PROPOSE):
            self.assertIn("【メモ】", instruction)


class StateTests(Base):
    def test_odd_or_old_settings_read_as_defaults(self):
        (self.group.folder / "state.json").write_text(json.dumps(
            {"lead": "claude", "blind": "yes", "fuse": "poem", "devil": "nobody", "roles": {"codex": 3, "x": "y"},
             "proposal": {"labels": {"A": "codex", "BB": "claude", "C": "nobody"}, "entries": [3, "4", True], "open": 1}}))
        state = self.group.state()
        self.assertEqual((state["blind"], state["fuse"], state["devil"], state["roles"]), (False, "merge", None, {}))
        self.assertEqual(state["proposal"]["labels"], {"A": "codex"})
        self.assertEqual(state["proposal"]["entries"], [3])
        self.assertFalse(state["proposal"]["open"])

    def test_show_of_a_memo_and_a_hidden_proposal(self):
        memo = {"n": 1, "at": 0, "who": "codex", "kind": "memo", "text": "本音\x1b[2J"}
        self.assertNotIn("\x1b[2J", show(memo, color=False))
        proposal = {"n": 2, "at": 0, "who": "codex", "kind": "proposal", "text": "案", "label": "B"}
        self.assertTrue(show(proposal, color=False, anonymous=True).endswith("案 B\n  案"))
        self.assertIn("案 B（codex）", show(proposal, color=False))


class SessionAskerTests(Base):
    def test_a_message_sent_is_received_with_its_own_deadline(self):
        from agent_groupchat import moderator

        sys.path.insert(0, str(AGENTRUN / "runtime/agentrun"))
        import inbox
        import sessions

        run = Path(self.temp.name) / "repo/.agent-runs/codex_run"
        run.mkdir(parents=True)
        sessions.init(run, "codex", str(run.parent.parent), "assist")
        (run / "live").mkdir(exist_ok=True)
        (run / "home").mkdir(exist_ok=True)
        self.group.run_file("codex").write_text(f"{run}\n")
        asker = moderator.SessionAsker(self.group, turn_timeout=30)
        inbox.mark_stopped(run / "live")
        sent = asker.send("codex", "質問", lambda: None)
        self.assertEqual(sent["agent"], "codex")
        self.assertEqual(asker.sent_by["codex"], sent)
        self.assertEqual(len(inbox.pending(run / "live")), 1)
        sent["deadline"] = time.monotonic() - 1  # time spent waiting for other models counts
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            asker.receive(sent, lambda: None)
        self.assertLess(time.monotonic() - started, 1)


if __name__ == "__main__":
    unittest.main()
