#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APPLY=0
if [ "${1:-}" = "--apply" ]; then
    APPLY=1
fi

# Only the links install.sh made (to this repository's files) are removed: a file of the person's
# own at the same name, or a link to another copy, stays.
remove_link() {
    local target="$1" source="$2"
    if [ ! -L "$target" ] && [ ! -e "$target" ]; then
        [ "$APPLY" -eq 0 ] || printf 'not found: %s\n' "$target"
        return 0
    fi
    if [ ! -L "$target" ] || [ "$(readlink -f "$target")" != "$(readlink -f "$source")" ]; then
        printf 'skip %s: このリポジトリへのリンクではないので残します（%s）\n' "$target" \
            "$([ -L "$target" ] && printf 'リンク先: %s' "$(readlink "$target")" || printf 'リンクではないファイル')" >&2
        return 0
    fi
    if [ "$APPLY" -eq 1 ]; then
        rm -f "$target"
        printf 'removed %s\n' "$target"
    else
        printf 'rm -f %s\n' "$target"
    fi
}

remove_link "$HOME/.local/bin/agentrun" "$ROOT_DIR/runtime/agentrun/agentrun"
remove_link "${XDG_DATA_HOME:-$HOME/.local/share}/bash-completion/completions/agentrun" "$ROOT_DIR/runtime/agentrun/agentrun.bash"

# What uninstall leaves: say so, with how to remove it.
if crontab -l 2>/dev/null | grep -qF '# agentrun-history-export'; then
    printf '\n残っているもの: 会話履歴の毎日の自動書き出し（crontab）。止めるには、uninstall の前に次を実行してください:\n  agentrun history schedule --off\n  （または python3 %s remove）\n' \
        "$ROOT_DIR/runtime/agentrun/history_schedule.py"
fi
if [ -d "$HOME/.agentrun" ]; then
    printf '\n残っているもの: %s（取り込んだ認証の写し auth/、会話の保存、設定など）。要らなければ自分で消してください:\n  rm -rf %q\n' \
        "$HOME/.agentrun" "$HOME/.agentrun"
fi
printf 'リポジトリ内の設定、秘密情報ファイル（secrets/）、.agent-runs/ は削除しません。\n'

if [ "$APPLY" -eq 1 ]; then
    printf 'uninstall complete\n'
else
    printf 'dry-run complete; rerun with --apply to remove\n'
fi
