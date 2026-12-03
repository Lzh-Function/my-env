"""/propose and /pick: every model answers without seeing the others, the answers are shown as A, B,
C... with their authors hidden, and the user's pick reveals them (kept in votes.jsonl). A mixin of
Moderator: it keeps no state of its own."""

from __future__ import annotations

import json

from .texts import LETTERS, PROPOSE


class Proposals:
    def propose(self) -> None:
        """Every model answers without seeing the others; the answers are shown as A, B, C... with
        their authors hidden until the user picks one (/pick)."""
        if (self.state.get("proposal") or {}).get("open"):
            self.note("前の案はまだ選ばれていなかったので、選ばずに閉じます")
            self.pick("none")
        state = self.state
        agents = [a for a in self.group.members if a not in state["absent"] and a not in state["resting"]]
        self.shuffle(agents)
        labels = {agent: LETTERS[index] for index, agent in enumerate(agents)}
        entries = self.group.entries()
        since = entries[-1]["n"] if entries else 0
        # Hidden as they come in; "collecting" until the round is over, even when it is cut short.
        self.update(proposal={"labels": {}, "entries": [], "open": True, "since": since, "collecting": True})
        try:
            self.together(agents, PROPOSE, "proposal", labels)
        finally:
            got = self.close_round(since)
        if len(got) >= 2:
            self.note(f"案が {len(got)} つそろいました。/pick {'|'.join(sorted(got))} で選んでください（選ぶと名前を"
                      "明かします。どれも選ばないなら /pick none）")
        elif got:
            self.note("案が 1 つしか集まらなかったので、名前を伏せずに出します: "
                      + "、".join(f"{label} は {agent}" for label, agent in sorted(got.items())))
        else:
            self.note("案が集まりませんでした")

    def close_round(self, since: int) -> dict:
        """The proposals recorded since `since`, from the record itself: {letter: model}. Saved as the
        open proposal (open while there are two or more to choose from)."""
        found = [e for e in self.group.entries() if e["n"] > since and e["kind"] == "proposal"
                 and isinstance(e.get("label"), str) and e["who"] in self.group.members]
        got = {e["label"]: e["who"] for e in found}
        self.update(proposal={"labels": got, "entries": [e["n"] for e in found], "open": len(got) >= 2,
                              "since": since, "collecting": False})
        return got

    def pick(self, choice: str) -> None:
        proposal = self.state.get("proposal") or {}
        labels = proposal.get("labels") or {}
        if not proposal.get("open"):
            self.note("選べる案はありません（/propose 質問 で案を集めます）")
            return
        choice = choice.upper()
        if choice != "NONE" and choice not in labels:
            self.note(f"/pick {'|'.join(sorted(labels))}|none のどれかを入力してください")
            return
        self.update(proposal={**proposal, "open": False})
        reveal = "、".join(f"{label} は {agent}" for label, agent in sorted(labels.items()))
        picked = labels.get(choice)
        self.note((f"{choice}（{picked}）を選びました。" if picked else "どの案も選びませんでした。") + reveal)
        since = proposal.get("since", 10 ** 9)  # the round's own question: the last one asked before it began
        question = next((e["text"] for e in reversed(self.group.entries())
                         if e["who"] == "user" and e.get("propose") and e["n"] <= since), "")
        vote = {"at": self.now(), "question": str(question)[:200], "labels": labels, "picked": picked}
        try:
            with (self.group.folder / "votes.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(vote, ensure_ascii=False) + "\n")
        except OSError:
            pass
