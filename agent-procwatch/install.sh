#!/usr/bin/env bash
# Install the procwatch command for this user (uv tool, editable: edits here take effect).
#   ./install.sh            install or update
#   ./install.sh --remove   uninstall the command
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
command -v uv >/dev/null 2>&1 || { printf 'uv が見つかりません: https://docs.astral.sh/uv/ を参照して導入してください\n' >&2; exit 1; }
if [ "${1:-}" = --remove ]; then
    uv tool uninstall agent-procwatch
    exit 0
fi
uv tool install --force --editable "$here"
printf '\nインストールしました。次は:\n  procwatch prompt        # エージェント向けの使い方（AGENTS.md などに貼る）\n  procwatch hooks show    # 人が見ていない実行で使う Stop フックの設定\n'
