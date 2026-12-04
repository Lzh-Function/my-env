"""agentrun group: a group chat between the user and three models (overseer sessions)."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from .chat import AGENTS, ROUNDS_MAX, Group, groups_in

HELP = """入力欄の使い方
  ふつうの文       発言する（行末に \\ を付けると次の行に続けて書ける）
  @codex など      名指ししたモデルだけが答える（@all は全員。「了解」「ありがとう」だけなら誰も答えない）
  /lead MODEL      代表を替える（{members}）
  /rounds N        モデル同士の周回の上限を変える（1〜20）
  /stop            今の話し合いを、話している最中のモデルの返答のあとで止める
  /skip            答えているモデルを待つのをやめて次に進む（返事があとで届いたら残す）
  /mute MODEL      そのモデルは名指しか代表の指名のときだけ話す（/unmute MODEL で戻す）
  /rejoin MODEL    休ませたモデル（利用枠の上限、ログイン切れ、2 回続けて返事なし）を戻す
  /budget MODEL N  1 回の話し合いでそのモデルが話す回数の上限（off でなくす。代表には効かない）
  /quota [N|off]   codex の利用枠を表示する。N を付けると、N% に達したら codex を休ませる
  /blind on|off    最初の回は、全員が互いの答えを見ずに同時に答える
  /propose 質問    全員が互いを見ずに案を出し、名前を伏せて A・B・C で並べる（/pick A で選ぶと名前を明かす）
  /fuse MODE       代表のまとめ方: merge（統合）・compare（比較表）・checklist（選択肢）。now を付けると今の話を締め直す
  /whisper M 文    そのモデルの次の番にだけ渡す（ほかのモデルには見せない）
  /devil MODEL     そのモデルを反対役にする（off でやめる）
  /role MODEL 役割 そのモデルの役割を決める（off でなくす）
  /help            この説明
窓の切り替えは Ctrl-b n / Ctrl-b w、tmux から抜けるのは Ctrl-b d です。"""


def all_groups() -> list[Group]:
    """The groups in the shared folder's groups/, and those v1.0.0 made in overseer/groups/."""
    from . import launch

    return groups_in(*launch.group_parents())


def find_group(name: str | None) -> Group:
    if name and ("/" in name or Path(name).is_dir()):
        group = Group(Path(name).expanduser().resolve())
        if not group.exists():
            raise ValueError(f"グループのフォルダではありません: {name}")
        return group
    groups = all_groups()
    if not groups:
        raise ValueError("グループチャットはまだありません（agentrun group start で始めます）")
    if not name:
        return groups[-1]
    for group in groups:
        if group.name == name:
            return group
    raise ValueError(f"グループ {name} はありません（agentrun group list で一覧）")


def summary(group: Group) -> str:
    try:
        state, settings = group.state(), group.settings()
    except ValueError as error:
        return f"{group.name}  （読めません: {error}）"
    entries = group.entries()
    said = [e for e in entries if e["kind"] not in ("note", "missing", "memo")]
    first = next((e["text"] for e in entries if e["who"] == "user" and e["kind"] == "say"), "")
    members = "・".join(m + ("（代表）" if m == state.get("lead") else "") for m in settings["members"])
    running = "動いている" if group.moderated() else "止まっている"
    head = first.splitlines()[0][:40] if first else "（発言なし）"
    return f"{group.name}  {running}  {members}  発言 {len(said)} 件  最初の発言: {head}"


def show(group: Group, follow: bool) -> int:
    from .render import new_lines

    color = sys.stdout.isatty()
    printed = 0
    while True:
        for line, number in new_lines(group, printed, color):
            print(line, flush=True)
            printed = number
        if not follow:
            return 0
        time.sleep(1)


def say(group: Group) -> int:
    try:
        import readline  # noqa: F401 - line editing and history for input()
    except ImportError:
        pass
    members = group.members
    print("ここで発言します（/help で使い方、Ctrl-D で入力欄を閉じる）。")
    while True:
        try:
            lines = [input("あなた> ")]
            while lines[-1].endswith("\\"):
                lines[-1] = lines[-1][:-1]
                lines.append(input("    … "))
        except EOFError:
            return 0
        except KeyboardInterrupt:
            print()
            continue
        text = "\n".join(lines).strip()
        if not text:
            continue
        if text == "/help":
            print(HELP.format(members="・".join(members)))
            continue
        group.say(text)


def choose(prompt: str, options: list[str]) -> int:
    for index, option in enumerate(options, 1):
        print(f"  {index}. {option}")
    while True:
        answer = input(f"{prompt} [1-{len(options)}、空で終わる]: ").strip()
        if not answer:
            return -1
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return int(answer) - 1


def menu() -> int:
    from . import launch

    if not sys.stdin.isatty():
        raise ValueError("使い方: agentrun group start|resume|stop|list|show（端末からなら引数なしでメニュー）")
    print("グループチャット（ユーザーと claude・codex・antigravity の監督セッション）")
    launch.warn_legacy_scripts()
    action = choose("何をしますか？", ["新しく始める", "途中で切れたグループを再開する", "記録を見る", "動いているグループを閉じる"])
    if action < 0:
        return 0
    if action == 0:
        index = choose("代表はどのモデルにしますか？", list(AGENTS))
        if index < 0:
            return 0
        answer = input("モデル同士の周回の上限 [5]: ").strip() or "5"
        if not answer.isdigit() or not 1 <= int(answer) <= ROUNDS_MAX:
            raise ValueError("周回の上限は 1〜20 の数で指定してください")
        return launch.start(list(AGENTS), AGENTS[index], int(answer), "", "", False, True)
    groups = all_groups()
    if not groups:
        print("グループチャットはまだありません。")
        return 0
    groups = groups[-15:]
    index = choose("どのグループですか？", [summary(g) for g in groups])
    if index < 0:
        return 0
    group = groups[index]
    if action == 1:
        return launch.resume(group, "", "", False, True)
    if action == 2:
        return show(group, False)
    return launch.stop(group, False)


def parse_members(text: str) -> list[str]:
    members = [m.strip() for m in text.split(",") if m.strip()]
    unknown = [m for m in members if m not in AGENTS]
    if unknown or len(set(members)) != len(members) or len(members) < 2:
        raise ValueError(f"--members は {','.join(AGENTS)} から 2 つ以上を、重ならないように選んでください")
    return members


def run_lifecycle(options) -> int:
    """running / stranded print one JSON object on stdout (what else they say goes to stderr)."""
    import json

    from . import lifecycle

    if options.step in ("running", "stranded"):
        items = lifecycle.list_running() if options.step == "running" else lifecycle.list_stranded()
        print(json.dumps({"items": items}, ensure_ascii=False))
        return 0
    if options.step == "stop":
        return lifecycle.stop(options.ids)
    return lifecycle.resume(options.overlap, options.ids)


def main(argv: list[str]) -> int:
    if not argv:
        return menu()
    parser = argparse.ArgumentParser(prog="agentrun group",
                                     description="ユーザーと 3 つのモデル（監督セッション）のグループチャット")
    sub = parser.add_subparsers(dest="action", required=True)
    p = sub.add_parser("start", help="新しく始める")
    p.add_argument("--lead", default="claude", choices=AGENTS, help="代表（既定 claude）")
    p.add_argument("--members", default=",".join(AGENTS), help="参加するモデル（カンマ区切り）")
    p.add_argument("--rounds", type=int, default=5, help="モデル同士の周回の上限（既定 5）")
    p.add_argument("--overlap", default="", metavar="JOBID", help="このジョブの中で動かす（省略時は確保ジョブ）")
    p.add_argument("--partition", default="", help="確保ジョブを選ぶ・作るパーティション")
    p.add_argument("--yes", action="store_true", help="確保ジョブを作るときの確認を省く")
    p.add_argument("--no-attach", action="store_true", help="tmux に入らずに終わる")
    p.add_argument("--link", action="store_true", help="チャットの窓を agentrun の tmux セッションにもつなぐ")
    p = sub.add_parser("resume", help="途中で切れたグループを続きから")
    p.add_argument("group", nargs="?", help="グループの名前かフォルダ（省略時は最新）")
    p.add_argument("--overlap", default="", metavar="JOBID")
    p.add_argument("--partition", default="")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--no-attach", action="store_true")
    p.add_argument("--link", action="store_true", help="チャットの窓を agentrun の tmux セッションにもつなぐ"
                   "（動いているグループなら、つなぐだけ）")
    p.add_argument("--or-start", action="store_true", help="グループがまだなければ新しく始める（agentrun quick-start）")
    p = sub.add_parser("stop", help="動いているグループの tmux を閉じる")
    p.add_argument("group", nargs="?")
    p.add_argument("--yes", action="store_true")
    sub.add_parser("list", help="グループの一覧")
    p = sub.add_parser("show", help="記録を表示する")
    p.add_argument("group", nargs="?")
    p.add_argument("--follow", "-f", action="store_true", help="新しい発言を待って表示し続ける")
    p = sub.add_parser("say", help=argparse.SUPPRESS)
    p.add_argument("folder", type=Path)
    p = sub.add_parser("moderate", help=argparse.SUPPRESS)
    p.add_argument("folder", type=Path)
    # For agentrun stop-all / resume-all (the manifest's "lifecycle"): see lifecycle.py.
    p = sub.add_parser("lifecycle", help=argparse.SUPPRESS)
    steps = p.add_subparsers(dest="step", required=True)
    steps.add_parser("running")
    steps.add_parser("stranded")
    q = steps.add_parser("stop")
    q.add_argument("ids", nargs="+", metavar="ID")
    q = steps.add_parser("resume")
    q.add_argument("--overlap", required=True, metavar="JOBID")
    q.add_argument("ids", nargs="+", metavar="ID")
    options = parser.parse_args(argv)

    if options.action == "moderate":
        from .moderator import moderate

        return moderate(options.folder)
    if options.action == "say":
        return say(Group(options.folder))
    from . import launch

    launch.warn_legacy_scripts()
    if options.action == "lifecycle":
        return run_lifecycle(options)
    if options.action == "start":
        members = parse_members(options.members)
        if options.lead not in members:
            raise ValueError(f"代表 {options.lead} が --members に入っていません")
        if not 1 <= options.rounds <= ROUNDS_MAX:
            raise ValueError("--rounds は 1〜20 にしてください")
        return launch.start(members, options.lead, options.rounds, options.overlap, options.partition,
                            options.yes, not options.no_attach, link=options.link)
    if options.action == "resume":
        if options.or_start and not options.group and not all_groups():
            print("グループチャットはまだないので、新しく始めます。")
            return launch.start(list(AGENTS), AGENTS[0], 5, options.overlap, options.partition, options.yes,
                                not options.no_attach, link=options.link)
        return launch.resume(find_group(options.group), options.overlap, options.partition, options.yes,
                             not options.no_attach, link=options.link)
    if options.action == "stop":
        return launch.stop(find_group(options.group), options.yes)
    if options.action == "list":
        groups = all_groups()
        for group in groups:
            print(summary(group))
        if not groups:
            print("グループチャットはまだありません（agentrun group start で始めます）。")
        return 0
    return show(find_group(options.group), options.follow)


def entry() -> None:
    try:
        sys.exit(main(sys.argv[1:]))
    except (ValueError, RuntimeError, OSError) as error:
        print(f"agentrun group: {error}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        print()
        sys.exit(130)


__all__ = ["main", "entry"]
