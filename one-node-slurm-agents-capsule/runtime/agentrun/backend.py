#!/usr/bin/env python3
"""Which backend starts the containers on this machine: Slurm (srun/sbatch) or local (apptainer here).

Order: the environment variable AGENTRUN_BACKEND (slurm, local or auto); else this machine's
entry in ~/.agentrun/backend.json ({"hosts": {"HOSTNAME": "local"}}, so a home shared by several
machines can hold a choice per machine); else auto. Auto means slurm when sbatch is on PATH and
local otherwise, so a v1.0.0 install on a cluster keeps launching with Slurm without any setting.

  backend.py resolve        print "NAME<TAB>REASON" (for the launcher)
  backend.py show           print the choice and why (agentrun backend)
  backend.py set CHOICE     store slurm, local or auto for this machine (agentrun backend CHOICE)

Standard library only, Python 3.9+.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sys
from pathlib import Path

NAMES = ("slurm", "local")
CHOICES = NAMES + ("auto",)


def folder(name: str) -> Path:
    """runtime/backends/NAME: the backend's own files (backend.sh and its Python modules)."""
    if name not in NAMES:
        raise ValueError(f"知らない起動方法です: {name!r}")
    return Path(__file__).resolve().parents[1] / "backends" / name


def module(name: str, module_name: str):
    """Import MODULE_NAME from runtime/backends/NAME (the core never imports backend code otherwise)."""
    import importlib

    path = str(folder(name))
    if path not in sys.path:
        sys.path.insert(0, path)
    return importlib.import_module(module_name)


def config_path() -> Path:
    return Path.home() / ".agentrun" / "backend.json"


def host() -> str:
    return socket.gethostname()


def stored() -> str | None:
    try:
        data = json.loads(config_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise ValueError(f"{config_path()} を読めません: {error}") from None
    value = (data.get("hosts") or {}).get(host()) if isinstance(data, dict) else None
    if value is not None and value not in CHOICES:
        raise ValueError(f"{config_path()} のこのマシン（{host()}）の値が不正です: {value!r}（slurm・local・auto）")
    return value


def automatic() -> tuple[str, str]:
    if shutil.which("sbatch"):
        return "slurm", "自動（sbatch があるので Slurm）"
    return "local", "自動（sbatch がないのでこのマシンで直接起動）"


def resolve() -> tuple[str, str]:
    """(backend, reason in Japanese)."""
    value = os.environ.get("AGENTRUN_BACKEND", "").strip()
    if value:
        if value not in CHOICES:
            raise ValueError(f"AGENTRUN_BACKEND の値が不正です: {value!r}（slurm・local・auto）")
        if value != "auto":
            return value, "環境変数 AGENTRUN_BACKEND"
        name, why = automatic()
        return name, f"環境変数 AGENTRUN_BACKEND=auto、{why}"
    value = stored()
    if value and value != "auto":
        return value, f"{config_path()} のこのマシン（{host()}）の設定"
    return automatic()


def store(choice: str) -> None:
    if choice not in CHOICES:
        raise ValueError(f"slurm・local・auto のどれかを指定してください: {choice!r}")
    path = config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except FileNotFoundError:
        data = {}
    hosts = data.get("hosts") if isinstance(data.get("hosts"), dict) else {}
    if choice == "auto":
        hosts.pop(host(), None)
    else:
        hosts[host()] = choice
    data["hosts"] = hosts
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def main(argv: list[str]) -> int:
    if argv == ["resolve"]:
        name, why = resolve()
        print(f"{name}\t{why}")
        return 0
    if not argv or argv == ["show"]:
        name, why = resolve()
        label = {"slurm": "Slurm（srun・sbatch で計算ノードに起動）", "local": "ローカル（このマシンで直接起動）"}[name]
        print(f"このマシン（{host()}）の起動方法: {label}")
        print(f"  理由: {why}")
        print("  変えるには: agentrun backend local | slurm | auto（環境変数 AGENTRUN_BACKEND が最優先）")
        return 0
    if len(argv) == 1 or (len(argv) == 2 and argv[0] == "set"):
        choice = argv[-1]
        store(choice)
        if os.environ.get("AGENTRUN_BACKEND"):
            print(f"注意: 環境変数 AGENTRUN_BACKEND={os.environ['AGENTRUN_BACKEND']} が設定されているので、そちらが優先されます。",
                  file=sys.stderr)
        os.environ.pop("AGENTRUN_BACKEND", None)
        name, why = resolve()
        print(f"このマシン（{host()}）の設定を {choice} にしました。今の起動方法: {name}（{why}）")
        return 0
    raise ValueError("使い方: agentrun backend [show | local | slurm | auto]")


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except ValueError as error:
        print(f"backend: {error}", file=sys.stderr)
        sys.exit(2)
