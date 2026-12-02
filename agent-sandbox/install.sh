#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APPLY=0

if [ "${1:-}" = "--apply" ]; then
    APPLY=1
fi

FAILED=0

# A file of the person's own at the name (a copy, a wrapper) is never replaced; a link is.
link_file() {
    local source="$1"
    local target="$2"
    if [ -e "$target" ] && [ ! -L "$target" ]; then
        printf 'skip %s: リンクではないファイルがあるので置き換えません（移すか消してから、もう一度実行してください）\n' "$target" >&2
        FAILED=1
        return 0
    fi
    if [ -L "$target" ] && [ "$(readlink -f "$target")" != "$(readlink -f "$source")" ]; then
        printf 'note: %s は今 %s を指しています。このリポジトリに張り替えます\n' "$target" "$(readlink "$target")"
    fi
    printf 'ln -sfn %s %s\n' "$source" "$target"
    if [ "$APPLY" -eq 1 ]; then
        mkdir -p "$(dirname "$target")"
        ln -sfn "$source" "$target"
    fi
}

link_file "$ROOT_DIR/runtime/agentrun/agentrun" "$HOME/.local/bin/agentrun"
link_file "$ROOT_DIR/runtime/agentrun/agentrun.bash" "${XDG_DATA_HOME:-$HOME/.local/share}/bash-completion/completions/agentrun"

# secrets/.env and secrets/gh.env are gitignored; seed them from their templates
# so the entries are ready to fill in.
for secrets_file in .env gh.env; do
    if [ ! -e "$ROOT_DIR/secrets/$secrets_file" ]; then
        printf 'cp %s %s (chmod 600)\n' "$ROOT_DIR/secrets/$secrets_file.example" "$ROOT_DIR/secrets/$secrets_file"
        if [ "$APPLY" -eq 1 ]; then
            (umask 077 && cp "$ROOT_DIR/secrets/$secrets_file.example" "$ROOT_DIR/secrets/$secrets_file")
        fi
    fi
done

if [ "$FAILED" -ne 0 ]; then
    printf 'install stopped: 置き換えなかったファイルがあります（上の skip を見てください）\n' >&2
    exit 1
fi
if [ "$APPLY" -eq 1 ]; then
    printf 'install complete\n'
    printf 'enable Bash completion in the current shell: source %q\n' "$ROOT_DIR/runtime/agentrun/agentrun.bash"
else
    printf 'dry-run complete; rerun with --apply to create symlinks\n'
fi
