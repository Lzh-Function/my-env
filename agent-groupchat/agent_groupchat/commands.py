"""The user's input as the moderator takes it: lines for the talk, and the slash commands (/lead,
/rounds, /stop, /skip, /mute, /rejoin, /budget, /quota, /blind, /propose, /pick, /fuse, /whisper,
/devil, /role). A mixin of Moderator: it keeps no state of its own."""

from __future__ import annotations

from .chat import ROUNDS_MAX, printable
from .render import quota_text
from .replies import number
from .texts import FUSE_NAMES, FUSES


class Commands:
    def poll(self) -> None:
        """Take the user's lines (also called while a model is answering)."""
        self.group.beat()
        for line in self.group.take_said():
            line = printable(line).strip()
            if not line:
                continue
            if not line.startswith("/"):
                self.group.append("user", "say", line)
                continue
            if line.split()[0] == "/propose":
                question = line[len("/propose"):].strip()
                if self.state.get("active"):
                    self.note("話し合いの最中は /propose を使えません。終わってから、もう一度入力してください")
                elif question:
                    self.group.append("user", "say", question, propose=True)
                else:
                    self.note("/propose のあとに質問を書いてください（例: /propose どちらの設計がよい？）")
                continue
            if line.split()[0] == "/whisper":
                words = line.split(None, 2)
                if len(words) == 3 and words[1] in self.group.members:
                    self.group.append("user", "whisper", words[2], to=words[1])
                    self.note(f"{words[1]} の次の番に、ほかのモデルには見せずに渡します")
                else:
                    self.note(f"使い方: /whisper MODEL 文（MODEL は {'|'.join(self.group.members)}）")
                continue
            try:
                self.command(line)
            except Exception as error:  # noqa: BLE001 - a command must not stop the talk or the model's turn
                self.note(f"コマンドを実行できませんでした: {line}（{type(error).__name__}）")
        self.flush()

    def usage(self) -> str:
        members = "|".join(self.group.members)
        return (f"/lead {members}、/rounds 1〜{ROUNDS_MAX}、/stop、/skip、/mute・/unmute・/rejoin MODEL、"
                "/budget MODEL N|off、/quota [N|off]、/blind on|off、/propose 質問、/pick 案|none、"
                "/fuse merge|compare|checklist [now]、/whisper MODEL 文、/devil MODEL|off、/role MODEL 役割|off")

    def command(self, line: str) -> None:
        words = line.split()
        name, args = words[0], words[1:]
        members = self.group.members
        state = self.state
        model = args[0] if len(args) >= 1 and args[0] in members else None
        if name == "/lead" and len(args) == 1 and model:
            self.update(lead=model)
            self.note(f"代表を {model} に替えました")
        elif name == "/rounds" and len(args) == 1 and number(args[0]) and 1 <= int(args[0]) <= ROUNDS_MAX:
            self.update(rounds=int(args[0]))
            self.note(f"周回の上限を {args[0]} にしました")
        elif name == "/stop" and not args:
            if state.get("active"):
                self.stop_requested = True
                self.note("話し合いを止めます（話している最中のモデルの返答のあとで）")
            else:
                self.note("今は話し合いをしていません")
        elif name == "/skip" and not args:
            if self.answering:
                self.skip_requested = True
            else:
                self.note("今は誰も答えていません")
        elif name == "/mute" and len(args) == 1 and model:
            self.update(muted=sorted(set(state["muted"]) | {model}))
            self.note(f"{model} は、名指しか代表の指名のときだけ話します（/unmute {model} で戻します）")
        elif name == "/unmute" and len(args) == 1 and model:
            self.update(muted=[m for m in state["muted"] if m != model])
            self.note(f"{model} にも順番が回ります")
        elif name == "/rejoin" and len(args) == 1 and model:
            resting = dict(state["resting"])
            failures = dict(state["failures"])
            was = resting.pop(model, None)
            failures.pop(model, None)
            # Codex's figures only change when it runs: after /rejoin it gets a turn before the limit
            # set by /quota N is checked again.
            self.update(resting=resting, failures=failures,
                        quota_waived=True if model == "codex" else state.get("quota_waived", False))
            self.note(f"{model} を戻しました" if was else f"{model} は休んでいません")
        elif name == "/budget" and len(args) == 2 and model and (args[1] == "off" or number(args[1])):
            budget = dict(state["budget"])
            if args[1] == "off" or int(args[1]) == 0:
                budget.pop(model, None)
                self.note(f"{model} の発言回数の上限をなくしました")
            else:
                budget[model] = int(args[1])
                self.note(f"{model} は 1 回の話し合いで {args[1]} 回まで話します")
            self.update(budget=budget)
        elif name == "/quota" and len(args) <= 1 and (not args or args[0] == "off"
                                                     or (number(args[0]) and 1 <= int(args[0]) <= 100)):
            if args:
                limit = None if args[0] == "off" else int(args[0])
                self.update(codex_limit=limit)
                self.note("codex の利用枠で休ませるのをやめました" if limit is None else
                          f"codex の利用枠のどれかが {limit}% に達したら、codex を休ませます")
            self.note(quota_text(self.quota("codex")))
        elif name == "/blind" and len(args) <= 1 and (not args or args[0] in ("on", "off")):
            if args:
                self.update(blind=args[0] == "on")
            self.note("最初の回は、全員が互いの答えを見ずに同時に答えます（/blind off で戻す）" if self.state["blind"]
                      else "最初の回は代表が答えます（/blind on で、全員が互いを見ずに答える）")
        elif name == "/pick" and len(args) == 1:
            self.pick(args[0])
        elif name == "/fuse" and len(args) <= 2 and (not args or args[0] in FUSES) \
                and (len(args) < 2 or args[1] == "now"):
            if args:
                self.update(fuse=args[0])
            mode = self.state["fuse"]
            if len(args) == 2:
                if state.get("active"):
                    self.note("話し合いの最中は締め直せません。終わってから /fuse MODE now を使ってください")
                else:
                    self.redo = mode
            self.note(f"まとめ方: {FUSE_NAMES[mode]}（{mode}）" + ("。今の話し合いを、この形で締め直します" if self.redo else ""))
        elif name == "/devil" and len(args) == 1 and (model or args[0] == "off"):
            self.update(devil=model)
            self.note(f"{model} が反対役になります（/devil off でやめる）" if model else "反対役をやめました")
        elif name == "/role" and len(args) >= 2 and model:
            roles = dict(state["roles"])
            role = " ".join(args[1:])[:200]
            if role == "off":
                roles.pop(model, None)
                self.note(f"{model} の役割をなくしました")
            else:
                roles[model] = role
                self.note(f"{model} の役割: {role}")
            self.update(roles=roles)
        else:
            self.note(f"使えない入力です: {line}（{self.usage()}）")
