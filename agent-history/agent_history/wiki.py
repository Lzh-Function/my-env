"""LLM-Wiki の原本ディレクトリを指定された場合の受け渡し。"""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import re
import subprocess

RAW = ("35_Agent_Sessions", "10_Session_History")


def destination(directory: Path) -> Path | None:
    """既知の Wiki のときだけそのスクリプトを実行する。未マウントでも直書きしない。"""
    suffix = tuple(p.casefold() for p in RAW)
    def managed(path):
        parts = tuple(p.casefold() for p in path.parts)
        return any(parts[i:i + 2] == suffix for i in range(len(parts) - 1))

    resolved = directory.resolve()
    if not (managed(directory) or managed(resolved)):
        return None
    if tuple(p.casefold() for p in resolved.parts[-2:]) != suffix:
        raise ValueError("Wiki 原本のサブディレクトリには書き出せません")
    root = resolved.parents[1]
    configured = os.environ.get("LLM_WIKI_ROOT")
    trusted = {Path(configured).expanduser().resolve()} if configured else {
        (Path.home() / "workspace/LLM-Wiki").resolve(),
        (Path(__file__).resolve().parents[3] / "LLM-Wiki").resolve(),
    }
    if root not in trusted:
        raise ValueError("保存先の Wiki を確認し、信頼するルートを LLM_WIKI_ROOT で指定してください")
    script = root / "scripts/session_history.py"
    if not (resolved.is_dir() and (root / ".llm-wiki-root").is_file()
            and script.is_file() and script.resolve() == script and (root / "uv.lock").is_file()):
        raise ValueError("Wiki のマウント・同期状態と scripts/session_history.py を確認してください")
    return root


def deliver(root, host, found, hidden, write):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", host):
        raise ValueError("agent-history host set で Wiki に登録済みのマシン名を指定してください")
    variable = re.sub("[^A-Z0-9]", "_", host.upper()) + "_HISTORY_STAGE"
    default = Path.home() / f"{host}-history-staging"
    stage = Path(os.environ.get(variable) or default).expanduser().resolve()
    if stage.is_relative_to(root) or root.is_relative_to(stage) or destination(stage):
        raise ValueError("Wiki の外にホスト専用の作業ディレクトリが必要です")
    stage.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (stage / ".wiki-export.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = write(found, stage, hidden, host)
        # 絞り込み時は今回の対象だけを渡す。前回の残骸は取り込まない。
        selected = {c.key: state[c.key]["file"] for c in found}
        if not selected:
            return
        env = dict(os.environ, LLM_WIKI_ROOT=str(root))
        env.setdefault("UV_PROJECT_ENVIRONMENT", str(Path.home() / ".venvs/llm-wiki"))
        print(f"Wiki に取り込みます（{host}、{len(selected)} 件）", flush=True)
        try:
            subprocess.run(
                ["uv", "run", "--locked", "python", "-B", "scripts/session_history.py",
                 "pull", "--staging", str(stage), "--host", host, "--from-export"],
                cwd=root, env=env, input=json.dumps(selected), text=True, check=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise ValueError(f"取り込み未完了。出力は {stage} に保持しました。原因を解消して再実行してください") from exc
