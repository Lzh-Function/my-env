#!/usr/bin/env python3
"""起動設定のテンプレート（名前付き）を保存・読み出し・削除する。シェルコードとして評価しない。

テンプレートは agentrun の起動オプション列そのもの（--repo, --bind, --mem ...）と
mode・agent・起動方法・レビュー用の環境変数を持つ。Slurm の job ID と prompt は
起動ごとに変わるので持たない。
"""

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import common_util
import run_settings
import sessions

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
MODES = ("assist", "experiment", "campaign")
# テンプレートに入れてよい起動オプション。値を取るものと取らないもの。
VALUE_OPTIONS = {"--repo", "--goal", "--gpus", "--mem", "--cpus", "--time", "--partition", "--bind",
                 "--secrets-file"}
# Options of the removed review modes; templates saved before keep them but they are dropped on load.
REMOVED_OPTIONS = {"--reviewers", "--target-diff", "--target-report", "--agents"}
FLAG_OPTIONS = {"--allow-fuse", "--no-allow-fuse", "--no-secrets", "--gh-broker", "--no-gh-broker"}


def store():
    return Path(os.environ.get("AGENTRUN_TEMPLATE_DIR") or Path.home() / ".agentrun/templates")


def path_of(name):
    if not NAME.fullmatch(name):
        raise ValueError("テンプレート名には英数字と . _ - だけを使えます（先頭は英数字、64文字まで）: " + name)
    return store() / (name + ".json")


def check_args(args):
    index = 0
    while index < len(args):
        option = args[index]
        if option in VALUE_OPTIONS and index + 1 < len(args):
            index += 2
        elif option in FLAG_OPTIONS:
            index += 1
        else:
            raise ValueError("テンプレートに入れられないオプションです: " + option)
    if any("\0" in value for value in args):
        raise ValueError("設定に NUL 文字は使えません")


def without_removed(args):
    kept, index = [], 0
    while index < len(args):
        if args[index] in REMOVED_OPTIONS and index + 1 < len(args):
            index += 2
            continue
        kept.append(args[index])
        index += 1
    return kept


def load(name):
    path = path_of(name)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError("テンプレートがありません: " + name) from None
    if (not isinstance(data, dict) or data.get("version") != 1 or data.get("mode") not in MODES
            or data.get("agent") not in sessions.MOUNTS or data.get("submit") not in (0, 1)
            or not isinstance(data.get("args"), list) or not all(isinstance(v, str) for v in data["args"])
            or not isinstance(data.get("env"), dict)
            or any(k not in run_settings.REVIEW_ENV or not isinstance(v, str) for k, v in data["env"].items())):
        raise ValueError("テンプレートの形式が不正です: " + str(path))
    data["args"] = without_removed(data["args"])
    check_args(data["args"])
    return data


def goal_path(name):
    """A goal copied from a run (from_run) is kept next to its template."""
    return path_of(name).with_name(name + ".goal.yaml")


def save(name, data, force):
    path = path_of(name)
    data = dict(data)
    goal = data.pop("goal_text", None)
    check_args(data["args"])
    if path.exists() and not force:
        raise FileExistsError("同じ名前のテンプレートがあります: " + name)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if goal is not None:
        copy = goal_path(name)
        common_util.replace_text(copy, goal, copy.with_name(copy.name + ".tmp"), 0o600)
        data["args"] = [str(copy) if i and data["args"][i - 1] == "--goal" else value
                        for i, value in enumerate(data["args"])]
    data = {"version": 1, "name": name, "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"), **data}
    common_util.replace_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                             path.with_name(path.name + ".tmp"), 0o600)


def inside(path, folder):
    try:
        Path(os.path.realpath(path)).relative_to(os.path.realpath(folder))
        return True
    except ValueError:
        return False


def from_run(run):
    """実行中・終了済みの run が保存した起動設定をテンプレートにする。

    目標ファイルは run の中の goal.yaml ではなく、起動時に指定された元のファイルを指す（バッチの
    run は終了時に改名され、run の中を指すテンプレートは切れる）。元のファイルがもうなければ、
    run の goal.yaml をテンプレートの隣に写して、それを指す。"""
    manifest = sessions.manifest(run)
    if manifest["mode"] not in MODES:
        raise ValueError("この run の mode はテンプレートにできません: " + manifest["mode"])
    saved = run_settings.load(run)
    args, goal_text = run_settings.args(run), None
    for index in range(len(args) - 1):
        if args[index] != "--goal" or not args[index + 1]:
            continue
        original = saved["options"].get("goal", "")
        if original and not inside(original, run) and Path(original).is_file():
            args[index + 1] = original
        else:
            try:
                goal_text = run_settings.read(run / "goal.yaml", run).decode("utf-8")
            except (OSError, ValueError, UnicodeError) as error:
                raise ValueError(f"この run の目標ファイルが見つかりません（{original or 'goal.yaml'}）: {error}") from None
            print("元の目標ファイルがないので、run に残っていた goal.yaml をテンプレートに写します"
                  "（エージェントが書き換えられる場所にあったので、中身を確かめてください）", file=sys.stderr)
    return {"mode": manifest["mode"], "agent": manifest["agent"], "submit": 0,
            "args": args, "env": saved["review_env"], "source": "run " + manifest["run_id"],
            **({"goal_text": goal_text} if goal_text is not None else {})}


def names(mode=None):
    result = []
    for path in sorted(store().glob("*.json")) if store().is_dir() else []:
        try:
            data = load(path.stem)
        except (ValueError, OSError, UnicodeError):
            continue
        if mode is None or data["mode"] == mode:
            result.append((path.stem, data))
    return result


def option(args, key):
    values = [args[i + 1] for i in range(len(args) - 1) if args[i] == key]
    return values[-1] if values else ""


def summary(name, data):
    args = data["args"]
    binds = [args[i + 1] for i in range(len(args) - 1) if args[i] == "--bind"]
    parts = [name, data["mode"], data["agent"], "repo=" + (option(args, "--repo") or "-")]
    parts.append(f"bind={len(binds)}件")
    return "  ".join(sessions.safe_text(part) for part in parts)


def describe(name, data):
    args = data["args"]
    lines = [f"テンプレート: {name}（保存 {data.get('saved_at', '?')}、元: {data.get('source', '?')}）",
             f"  mode / agent / 起動: {data['mode']} / {data['agent']} / {'バッチ（--submit）' if data['submit'] else '対話または準備のみ'}"]
    i = 0
    while i < len(args):
        if args[i] in VALUE_OPTIONS:
            lines.append(f"  {args[i]} {args[i + 1]}")
            i += 2
        else:
            lines.append(f"  {args[i]}")
            i += 1
    lines.extend(f"  {key}={value}" for key, value in data["env"].items())
    return "\n".join(sessions.safe_text(line) for line in lines)


def running_jobs():
    if common_util.backend() == "local":
        return set()
    try:
        output = common_util.squeue_running("%A")
    except RuntimeError:
        return set()
    return {line.strip() for line in output.splitlines() if line.strip()}


def registered_runs():
    """起動時に登録簿（~/.agentrun/active-runs）へ記録された run。起動したディレクトリを問わない。"""
    return [run for run in common_util.registered_runs() if run.is_dir()]


def all_runs(parent):
    """今いるディレクトリの run と登録簿の run（重複は除く）。"""
    return common_util.unique_runs([*sessions.runs(parent), *registered_runs()])


def resolve_run(parent, target):
    """run ID か run ディレクトリ。今いるディレクトリになければ登録簿から探す。"""
    try:
        return sessions.resolve(parent, target)
    except ValueError:
        pass
    matches = []
    for run in registered_runs():
        data = sessions.read_json(run / "session.json")
        if run.name == target or (isinstance(data, dict) and data.get("run_id") == target):
            matches.append(run)
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ValueError("同じ run ID が複数あります。run ディレクトリで指定してください: "
                         + ", ".join(str(run) for run in matches))
    raise ValueError("run ID が見つかりません（このディレクトリの .agent-runs と起動中 run の登録簿を探しました）: " + target)


def candidate_runs(parent):
    """テンプレートにできる run。実行中のものを先に並べる。"""
    running = running_jobs()
    rows = []
    for run in all_runs(parent):
        try:
            manifest = sessions.manifest(run)
            if manifest["mode"] not in MODES:
                continue
            run_settings.load(run)
        except (ValueError, OSError, UnicodeError):
            continue
        job = sessions.job_of(run)
        here = common_util.local_state(run) == "running"
        active = here or job in running
        state = "[実行中（このマシン）]" if here else f"[実行中 job {job}]" if active else "[終了]"
        label = "  ".join(sessions.safe_text(part) for part in (run.name, manifest["agent"], "repo=" + manifest["repo"], state))
        rows.append((not active, label))
    return [label for _, label in sorted(rows, key=lambda row: row[0])]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("list", "show", "load", "save", "from-run", "delete", "runs", "exists"))
    parser.add_argument("target", nargs="?")
    parser.add_argument("--mode", choices=MODES)
    parser.add_argument("--agent", choices=tuple(sessions.MOUNTS))
    parser.add_argument("--submit", type=int, choices=(0, 1), default=0)
    parser.add_argument("--source", default="")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--run", type=Path)
    # 起動オプションは "--" の後ろに置き、ここでは解釈しない。
    argv = sys.argv[1:]
    rest = argv[argv.index("--") + 1:] if "--" in argv else []
    options = parser.parse_args(argv[:argv.index("--")] if "--" in argv else argv)
    try:
        if options.action == "list":
            for name, data in names(options.mode):
                print(summary(name, data))
        elif options.action == "show":
            print(describe(options.target, load(options.target)))
        elif options.action == "exists":
            return 0 if path_of(options.target).is_file() else 1
        elif options.action == "load":
            data = load(options.target)
            run_settings.nul([data["mode"], data["agent"], str(data["submit"]), str(len(data["args"])), *data["args"],
                              *[part for pair in data["env"].items() for part in pair]])
        elif options.action == "save":
            env = {key: os.environ[key] for key in run_settings.REVIEW_ENV if os.environ.get(key)}
            save(options.target, {"mode": options.mode, "agent": options.agent, "submit": options.submit,
                                  "args": rest, "env": env, "source": options.source or "agentrun"}, options.force)
            print("テンプレートを保存しました: " + options.target)
        elif options.action == "from-run":
            if len(rest) != 1:
                raise ValueError("run ID か run ディレクトリを1つ指定してください")
            run = resolve_run(Path(options.run or "."), rest[0])
            save(options.target, from_run(run), options.force)
            print(f"テンプレートを保存しました: {options.target}（{run.name} から）")
        elif options.action == "delete":
            path = path_of(options.target)
            if not path.is_file():
                raise ValueError("テンプレートがありません: " + options.target)
            path.unlink()
            goal_path(options.target).unlink(missing_ok=True)
            print("テンプレートを削除しました: " + options.target)
        elif options.action == "runs":
            for label in candidate_runs(Path(options.target)):
                print(label)
    except FileExistsError as error:
        print("agentrun template: " + str(error), file=sys.stderr)
        return 3
    except (ValueError, OSError, UnicodeError) as error:
        print("agentrun template: " + str(error), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
