#!/usr/bin/env bash
# Move a v1.0.0 install (my-env/one-node-slurm-agents-capsule) to the renamed folder (my-env/agent-sandbox).
#
# Run it after `git pull` brought agent-sandbox/. Git moved the tracked files; this script moves what
# git does not track and the old folder still holds (secrets/.env, secrets/gh.env, the built image,
# skills added with skill-install, run folders, local overlays), leaves the old name as a link to
# the new folder (so every absolute path written before keeps working: launch.json, hold jobs,
# crontab, the ~/.local/bin/agentrun link), and points the installed command at the new folder.
#
#   tools/migrate-from-v1.sh            show the plan and ask before changing anything
#   tools/migrate-from-v1.sh --yes      do it without asking
#   tools/migrate-from-v1.sh --dry-run  only show the plan
set -euo pipefail

NEW="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd -P)"
PARENT="$(dirname "$NEW")"
OLD_NAME="one-node-slurm-agents-capsule"
OLD="$PARENT/$OLD_NAME"
YES=0 DRY=0
for arg in "$@"; do
    case "$arg" in
        --yes) YES=1 ;;
        --dry-run) DRY=1 ;;
        -h|--help) sed -n '2,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) printf '知らない指定です: %s（--yes・--dry-run）\n' "$arg" >&2; exit 2 ;;
    esac
done

say() { printf '%s\n' "$*"; }
step() { printf '\n== %s ==\n' "$*"; }

confirm() {
    [ "$DRY" -eq 0 ] || return 1
    [ "$YES" -eq 0 ] || return 0
    local answer
    read -r -p "$1 [y/N] " answer || return 1
    case "$answer" in y|Y|yes|YES) return 0 ;; *) return 1 ;; esac
}

relink_old_name() {
    # A relative link, so moving my-env as a whole keeps it right.
    ln -sfn "$(basename "$NEW")" "$OLD"
    say "旧名を新しいフォルダへのリンクにしました: $OLD -> $(basename "$NEW")"
}

step "フォルダ"
say "新しいフォルダ: $NEW"
if [ -L "$OLD" ]; then
    target="$(readlink -f "$OLD")"
    if [ "$target" = "$NEW" ]; then
        say "旧名 $OLD_NAME は、すでに新しいフォルダへのリンクです（乗り換え済み）。"
    else
        say "旧名 $OLD_NAME は別の場所へのリンクです: $target。変更しません。" >&2
        exit 1
    fi
elif [ ! -e "$OLD" ]; then
    say "旧フォルダはありません（新しく clone した場合など）。"
    if confirm "旧名 $OLD_NAME を新しいフォルダへのリンクとして作りますか？（旧パスを使う設定があっても動くように）"; then
        relink_old_name
    fi
else
    # Git must already have moved the tracked files out of the old folder.
    if git -C "$PARENT" rev-parse --is-inside-work-tree >/dev/null 2>&1 \
        && [ -n "$(git -C "$PARENT" ls-files -- "$OLD_NAME" | head -1)" ]; then
        say "旧フォルダにまだ git の管理するファイルがあります。先に git pull（または git checkout）で新しい版にしてください。" >&2
        exit 1
    fi
    # Nothing may run from the old folder while it moves.
    if pgrep -f -- "$OLD/" >/dev/null 2>&1; then
        say "旧フォルダのプログラムが動いています（実行中のセッション、確保ジョブ、会話履歴の回収など）:" >&2
        pgrep -af -- "$OLD/" | sed 's/^/  /' >&2 || true
        say "すべて終わってから、もう一度実行してください。" >&2
        exit 1
    fi
    if command -v squeue >/dev/null 2>&1 && [ -n "$(squeue -h --user "$(id -u)" --name agentrun-hold -o %A 2>/dev/null)" ]; then
        say "確保ジョブ（agentrun hold）が残っています。乗り換えの間に新しいセッションが始まらないよう、解放してから実行してください（agentrun hold stop）。" >&2
        exit 1
    fi

    step "旧フォルダに残っている、自分のファイル"
    # Caches are rebuilt: they are left behind and removed with the old folder.
    mapfile -d '' entries < <(cd "$OLD" && find . -mindepth 1 \( -name __pycache__ -o -name .ruff_cache \) -prune -o \
        \( -type f -o -type l \) -print0 | sort -z)
    moves=() same=() clashes=()
    for entry in "${entries[@]+"${entries[@]}"}"; do
        rel="${entry#./}"
        if [ ! -e "$NEW/$rel" ] && [ ! -L "$NEW/$rel" ]; then
            moves+=("$rel")
        elif [ -f "$OLD/$rel" ] && [ ! -L "$OLD/$rel" ] && cmp -s "$OLD/$rel" "$NEW/$rel"; then
            same+=("$rel")
        else
            clashes+=("$rel")
        fi
    done
    say "移すもの: ${#moves[@]} 件"
    for rel in "${moves[@]+"${moves[@]}"}"; do say "  $rel"; done | head -40
    [ "${#moves[@]}" -le 40 ] || say "  …ほか $(( ${#moves[@]} - 40 )) 件"
    [ "${#same[@]}" -eq 0 ] || say "新しいフォルダに同じ内容があるので移さないもの: ${#same[@]} 件"
    if [ "${#clashes[@]}" -gt 0 ]; then
        say "新しいフォルダに別の内容のファイルがあるもの（移さずに止めます。どちらを残すか決めて、旧フォルダの方を消すか移してから再実行してください）:" >&2
        for rel in "${clashes[@]}"; do say "  $rel" >&2; done
        exit 1
    fi
    if ! confirm "これらを新しいフォルダへ移し、旧フォルダを新しいフォルダへのリンクに置き換えますか？"; then
        say "何も変更していません。"
        [ "$DRY" -eq 1 ] && exit 0 || exit 1
    fi
    for rel in "${moves[@]+"${moves[@]}"}"; do
        mkdir -p "$NEW/$(dirname "$rel")"
        mv -n -- "$OLD/$rel" "$NEW/$rel"
        [ ! -e "$OLD/$rel" ] && [ ! -L "$OLD/$rel" ] || { say "移せませんでした: $rel" >&2; exit 1; }
    done
    for rel in "${same[@]+"${same[@]}"}"; do rm -f -- "$OLD/$rel"; done
    # Only empty folders and caches are left now.
    left="$(cd "$OLD" && find . -mindepth 1 \( -name __pycache__ -o -name .ruff_cache \) -prune -o \( -type f -o -type l \) -print | head -5)"
    if [ -n "$left" ]; then
        say "旧フォルダにまだファイルがあります（移していません）:" >&2
        printf '  %s\n' $left >&2
        exit 1
    fi
    rm -rf -- "$OLD"
    relink_old_name
    for rel in "${moves[@]+"${moves[@]}"}"; do
        case "$rel" in
            .agent-runs/*)
                say "注意: このフォルダの中で起動した run（.agent-runs）を移しました。会話履歴の保存先の名前はフォルダの場所から作るので、"
                say "      これらの run を書き出し直すと、Obsidian などに別のノートとしてもう 1 つできます（今あるノートはそのまま使えます）。"
                break ;;
        esac
    done
fi

step "コマンドの登録（~/.local/bin/agentrun）"
link="$HOME/.local/bin/agentrun"
if [ -L "$link" ] || [ -e "$link" ]; then
    current="$(readlink "$link" || true)"
    say "今のリンク: $link -> $current"
    case "$current" in
        "$NEW"/*) say "新しいフォルダを指しています。" ;;
        *)
            say "旧パスを指しています（旧名のリンクがあるので、このままでも動きます）。"
            if confirm "新しいフォルダを指すように登録し直しますか？（install.sh --apply）"; then
                "$NEW/install.sh" --apply
            fi ;;
    esac
else
    say "agentrun コマンドはまだ登録されていません（登録するには: $NEW/install.sh --apply）。"
fi

step "そのままで動くもの"
say "- 旧パスを書き込んだもの（run の launch.json の秘密情報ファイル、確保ジョブ、拡張の登録、crontab の会話履歴の書き出し）は、旧名のリンクを通して動きます。"
if crontab -l 2>/dev/null | grep -q -- "$OLD_NAME"; then
    say "- crontab の会話履歴の書き出しが旧パスを使っています。新しいパスに書き換えるには: agentrun history schedule <書き出し先> をもう一度実行します。"
fi
say "- 保存先（~/.agentrun、各プロジェクトの .agent-runs、会話履歴、共有フォルダ）は変わりません。"
say ""
say "確かめるには: agentrun backend と agentrun doctor --agent claude"
