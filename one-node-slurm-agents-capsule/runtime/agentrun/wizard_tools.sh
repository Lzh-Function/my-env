# wizard の入口（起動か、それ以外か）と「その他の機能」メニュー（agentrun から source する）。
# 各機能は既存のサブコマンドを別プロセスの agentrun として呼ぶ。失敗や exit があっても wizard は続き、
# Ctrl+C はそのコマンドだけを止めてメニューに戻る。
WIZARD_TOP_LAUNCH='agentrun を起動する（新規・会話の再開）'
WIZARD_TOP_TOOLS='その他の機能（実行中の一覧、ログ、会話履歴、テンプレート、認証、点検など）'
WIZARD_TOP_OVERSEER='監督セッションを起動・再開する（全プロジェクトのセッションを読んで、進捗などの質問に答える）'
WIZARD_TOP_EXTENSIONS='拡張の機能（登録した拡張が足したコマンド）'
WIZARD_TOP_QUICK='作業を始める（quick-start：確保ジョブ・tmux・監督セッション・グループチャットをまとめて用意する）'
WIZARD_DRY_RUN=0 WIZARD_FROM_MENU=0 WIZARD_DONE=0
WIZARD_EXPORT_DIR_FILE="$HOME/.agentrun/wizard-export-dir"

# Return codes inside menus: 0 = done (stay in this menu), 10 = back, 130 = cancel the wizard.
wizard_menu_rc() {
    case "$1" in 0|1|10) return 0 ;; *) return "$1" ;; esac
}

wizard_pause() {
    local answer
    wizard_readline_keys
    read -e -r -p 'Enter でメニューに戻る (:back=戻る, :cancel=キャンセル): ' answer || return 130
    [ "$answer" != :cancel ] && [ "$answer" != $'\e' ] || return 130
    return 0
}

# Run one agentrun command with its output on the terminal, then wait before redrawing the menu.
wizard_exec() {
    local title="$1" rc=0
    shift
    printf '\n\033[1;35m== %s ==\033[0m\n' "$title"
    # A caught trap is reset to the default in the subshell, so Ctrl+C stops only the command.
    trap ':' INT
    ( trap - INT TERM; "$@" ) || rc=$?
    trap wizard_abort INT TERM
    if [ "$rc" -eq 0 ]; then printf '\n\033[1;32m完了しました。\033[0m\n'
    elif [ "$rc" -eq 130 ]; then printf '\n中断しました。\n'
    else printf '\n\033[1;31m終了コード %s で終わりました（上の表示を確認してください）。\033[0m\n' "$rc"; fi
    wizard_pause
}

# Each feature runs as a separate agentrun process: a function called inside the menu's `|| rc=$?`
# would run with errexit ignored, which the subcommands rely on to stop at the first error.
wizard_cli() {
    "$ROOT_DIR/runtime/agentrun/agentrun" "$@"
}

wizard_python() {
    python3 "$ROOT_DIR/runtime/agentrun/$1" "${@:2}"
}

# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

command_wizard() {
    [ -t 0 ] && [ -t 1 ] || { printf 'agentrun wizard requires an interactive terminal\n' >&2; return 1; }
    detect_wizard_ui
    trap wizard_abort INT TERM
    # Launch options on the command line mean "launch"; skip the first menu.
    if [ "$#" -gt 0 ]; then wizard_launch "$@"; return; fi
    local choice rc
    while :; do
        WIZARD_DRY_RUN=0 WIZARD_FROM_MENU=1 WIZARD_DONE=0 rc=0
        local -a top=("$WIZARD_TOP_LAUNCH" "$WIZARD_TOP_TOOLS" "$WIZARD_TOP_OVERSEER")
        # Shown only when a registered extension adds commands (agentrun-extension.json "commands").
        [ -z "$(wizard_python extensions.py commands 2>/dev/null)" ] || top+=("$WIZARD_TOP_EXTENSIONS")
        top+=("$WIZARD_TOP_QUICK")
        choice="$(wizard_select 'agentrun wizard — 何をしますか？' "${top[@]}")" || rc=$?
        case "$rc" in
            0) ;;
            10) trap - INT TERM; printf 'wizard を終了しました\n' >&2; return 0 ;;
            *) wizard_abort ;;
        esac
        rc=0
        case "$choice" in
            "$WIZARD_TOP_LAUNCH") wizard_launch || rc=$? ;;
            "$WIZARD_TOP_OVERSEER") wizard_overseer || rc=$? ;;
            "$WIZARD_TOP_EXTENSIONS") wizard_extension_commands || rc=$? ;;
            "$WIZARD_TOP_QUICK") wizard_quick_start || rc=$? ;;
            *) wizard_tools || rc=$? ;;
        esac
        case "$rc" in
            10) continue ;;
            130) wizard_abort ;;
        esac
        [ "$rc" -eq 0 ] && [ "$WIZARD_DONE" -eq 0 ] && [ "$choice" != "$WIZARD_TOP_LAUNCH" ] && continue
        trap - INT TERM
        return "$rc"
    done
}

# Commands that registered extensions add; each runs as `agentrun NAME` and asks what it needs.
wizard_extension_commands() {
    local -a names=() labels=()
    local name description choice rc index
    while IFS=$'\t' read -r name description; do
        [ -n "$name" ] || continue
        names+=("$name")
        labels+=("agentrun $name — $description")
    done < <(wizard_python extensions.py commands 2>/dev/null)
    if [ "${#names[@]}" -eq 0 ]; then
        wizard_banner 'コマンドを足す拡張は登録されていません。'
        return 0
    fi
    while :; do
        rc=0
        choice="$(wizard_select '拡張の機能 — どれを使いますか？' "${labels[@]}")" || rc=$?
        [ "$rc" -eq 0 ] || { [ "$rc" -eq 10 ] && return 0; return "$rc"; }
        for index in "${!labels[@]}"; do
            [ "${labels[$index]}" = "$choice" ] || continue
            wizard_exec "agentrun ${names[$index]}" wizard_cli "${names[$index]}" || rc=$?
        done
        wizard_menu_rc "$rc" || return $?
    done
}

wizard_tools() {
    local ps='実行中の agentrun を見る（ジョブごと、overlap 関係つき）'
    local hold='確保ジョブ（ノードを確保して、その中でセッションを動かす：作る・状態・1 つ止める・解放）'
    local runs='run を選んで、状態・ログ・成果物・相互監査を見る'
    local history='会話履歴（一覧・検索・Obsidian などへの書き出し）'
    local templates='テンプレートの管理（run から登録・中身の確認・削除）'
    local auth='認証（状態の確認・ログイン・取り込み・リセット・Claude Code の信頼設定）'
    local dry='起動せずに、起動内容だけ確認する（dry-run）'
    local check='環境の点検と設定（doctor・validate・smoke-test など）'
    local extend='スキル・拡張の追加と目標ファイルの作成'
    local tmux='tmux（セッションの窓に入る・tmux の窓で起動するかの設定）'
    local all_sessions='全部止める・全部再開する（動いているセッションを記録して一括で止め、あとで一括で再開する）'
    local delegations='委任した作業を見る（run を選んで、一覧・中身・中止の依頼）'
    local choice rc
    while :; do
        rc=0
        choice="$(wizard_select 'その他の機能 — どれを使いますか？' "$ps" "$runs" "$history" "$templates" "$auth" "$dry" "$check" "$extend" "$hold" "$tmux" "$all_sessions" "$delegations")" || rc=$?
        [ "$rc" -eq 0 ] || { [ "$rc" -eq 10 ] && return 0; return "$rc"; }
        case "$choice" in
            "$ps") wizard_exec '実行中の agentrun' wizard_python active.py || rc=$? ;;
            "$hold") wizard_hold || rc=$? ;;
            "$tmux") wizard_tmux || rc=$?; [ "$WIZARD_DONE" -eq 0 ] || return "$rc" ;;
            "$all_sessions") wizard_all_sessions || rc=$?; [ "$WIZARD_DONE" -eq 0 ] || return "$rc" ;;
            "$runs") wizard_runs || rc=$? ;;
            "$delegations") wizard_delegations || rc=$? ;;
            "$history") wizard_history || rc=$? ;;
            "$templates") wizard_template_manage || rc=$?; WIZARD_TEMPLATE_CACHE='' ;;
            "$auth") wizard_auth || rc=$? ;;
            "$dry")
                WIZARD_DRY_RUN=1
                wizard_launch || rc=$?
                WIZARD_DRY_RUN=0
                [ "$WIZARD_DONE" -eq 0 ] || return "$rc" ;;
            "$check") wizard_checks || rc=$? ;;
            "$extend") wizard_extend || rc=$? ;;
        esac
        wizard_menu_rc "$rc" || return $?
    done
}

# ---------------------------------------------------------------------------
# tmux: interactive sessions start in windows of the tmux session `agentrun`
# ---------------------------------------------------------------------------

wizard_tmux() {
    local attach='tmux のセッション agentrun に入る（窓の一覧から選ぶには Ctrl-b w）'
    local status='今の設定と、agentrun の tmux の窓を見る'
    local on='対話セッションを tmux の窓で起動する（既定）'
    local off='対話セッションを、起動した端末でそのまま動かす（v1.0.1 までの動き）'
    local choice rc
    while :; do
        rc=0
        choice="$(wizard_select 'tmux — どうしますか？' "$attach" "$status" "$on" "$off")" || rc=$?
        [ "$rc" -eq 0 ] || { [ "$rc" -eq 10 ] && return 0; return "$rc"; }
        case "$choice" in
            "$attach")
                # Entering tmux ends the wizard: the terminal becomes the tmux client.
                trap - INT TERM
                WIZARD_DONE=1
                wizard_cli attach || rc=$?
                return "$rc" ;;
            "$status") wizard_exec 'tmux の設定と窓' wizard_cli tmux status || rc=$? ;;
            "$on") wizard_exec 'tmux の窓で起動する' wizard_cli tmux on || rc=$? ;;
            "$off") wizard_exec '起動した端末でそのまま動かす' wizard_cli tmux off || rc=$? ;;
        esac
        wizard_menu_rc "$rc" || return $?
    done
}

# ---------------------------------------------------------------------------
# Stop every session at once with a record, and resume them all at once later
# ---------------------------------------------------------------------------

wizard_all_sessions() {
    local stop='動いているセッションと確保ジョブを全部止めて記録する（agentrun stop-all）'
    local again='止めたセッションを全部再開する（記録がなければ途中で切れたものを探す。agentrun resume-all）'
    local choice rc
    while :; do
        rc=0
        choice="$(wizard_select '全部止める・全部再開する — どうしますか？' "$stop" "$again")" || rc=$?
        [ "$rc" -eq 0 ] || { [ "$rc" -eq 10 ] && return 0; return "$rc"; }
        case "$choice" in
            # The command shows what it will stop and asks on this terminal.
            "$stop") wizard_exec 'セッションを全部止める' wizard_cli stop-all || rc=$? ;;
            "$again")
                local -a WIZARD_SWITCHES=()
                wizard_resume_all_switches || rc=$?
                [ "$rc" -ne 0 ] || wizard_exec '止めたセッションを全部再開する' \
                    wizard_cli resume-all --no-attach "${WIZARD_SWITCHES[@]+"${WIZARD_SWITCHES[@]}"}" || rc=$?
                if [ "$rc" -eq 0 ] && command -v tmux >/dev/null 2>&1 && tmux has-session -t '=agentrun' 2>/dev/null; then
                    if wizard_confirm 'tmux のセッション agentrun に入りますか？（再開したセッションの窓があります）' 1; then
                        # Entering tmux ends the wizard: the terminal becomes the tmux client.
                        trap - INT TERM
                        WIZARD_DONE=1
                        wizard_cli attach || rc=$?
                        return "$rc"
                    else rc=$?; [ "$rc" -eq 1 ] && rc=0; fi
                fi ;;
        esac
        wizard_menu_rc "$rc" || return $?
    done
}

# Before resume-all: show the plan, then ask about --role and --agent RUN=AGENT.
# Group chat members are not offered. Overseers may switch agents but keep their role.
wizard_resume_all_switches() {
    WIZARD_SWITCHES=()
    local run agent role label rc=0 choice index eligible=0
    local -a runs=() agents=() labels=()
    while IFS=$'\t' read -r run agent role label; do
        [ -n "$run" ] || continue
        case "$role" in worker|orchestrator) eligible=1 ;; esac
        runs+=("$run") agents+=("$agent") labels+=("$label")
    done < <(wizard_python all_sessions.py switchable --with-role 2>/dev/null)
    # Nothing to switch: resume-all shows its plan and asks by itself.
    [ "${#runs[@]}" -gt 0 ] || return 0
    printf '\n\033[1;35m== 再開するもの ==\033[0m\n'
    wizard_cli resume-all --dry-run || true
    # whiptail and dialog draw their boxes over the terminal: the plan is read before the question covers it.
    case "$WIZARD_UI" in
        whiptail|dialog)
            local answer
            wizard_readline_keys
            printf '上の一覧を確かめてから進んでください。\n'
            read -e -r -p 'Enter で進む (:back=戻る, :cancel=キャンセル): ' answer || return 130
            wizard_navigation "$answer" || return $? ;;
    esac
    if [ "$eligible" -eq 1 ]; then
        choice="$(wizard_select '通常の対話セッションをどのモードで再開しますか？' \
            '各セッションの前回の設定を引き継ぐ' \
            'Orchestrator（他の CLI に作業内容やファイルを送り、各社の利用枠を消費します）' \
            'worker（自動委任なし）')" || return $?
        case "$choice" in
            Orchestrator*) WIZARD_SWITCHES+=(--role orchestrator) ;;
            worker*) WIZARD_SWITCHES+=(--role worker) ;;
        esac
    fi
    wizard_confirm 'エージェントを切り替えて始め直すセッションはありますか？（切り替えた場合は新しい会話を始めます。グループチャットのメンバーは選べません）' 0 || {
        rc=$?; [ "$rc" -eq 1 ] && return 0; return "$rc"; }
    local finished='選び終わった（再開に進む）'
    local -A picked=()
    while :; do
        local -a options=()
        for index in "${!runs[@]}"; do
            options+=("$((index + 1)). ${labels[index]}${picked[$index]:+ → ${picked[$index]}}")
        done
        options+=("$finished")
        choice="$(wizard_select '切り替えるセッションを選んでください（選び直すと変えられます）' "${options[@]}")" || return $?
        [ "$choice" != "$finished" ] || break
        index=$((${choice%%.*} - 1))
        local -a choices=()
        for agent in "${SUPPORTED_AGENTS[@]}"; do [ "$agent" = "${agents[index]}" ] || choices+=("$agent"); done
        choices+=("切り替えない（${agents[index]} のまま再開する）")
        rc=0
        agent="$(wizard_select "${labels[index]} — どのエージェントで始めますか？" "${choices[@]}")" || rc=$?
        case "$rc" in 0) ;; 10) continue ;; *) return "$rc" ;; esac
        if is_supported_agent "$agent"; then picked[$index]="$agent"; else unset "picked[$index]"; fi
    done
    for index in "${!picked[@]}"; do WIZARD_SWITCHES+=(--agent "${runs[index]}=${picked[$index]}"); done
}

# ---------------------------------------------------------------------------
# Hold job: an idle job that keeps the node; sessions run inside it as steps
# ---------------------------------------------------------------------------

wizard_hold() {
    local status='確保ジョブの状態と、載っているセッションを見る'
    local start='確保ジョブを作る（パーティションのノード全体を確保）'
    local cancel='確保ジョブの中のセッションを 1 つ止める（ほかはそのまま）'
    local stop='確保ジョブを解放する（載っているセッションも終わります）'
    local again='終わった確保ジョブの対話セッションを、新しい確保ジョブでまとめて再開する（tmux）'
    local choice rc
    while :; do
        rc=0
        choice="$(wizard_select '確保ジョブ — どうしますか？（確保ジョブがある間、assist・resume・--submit はその中で起動します）' \
            "$status" "$start" "$cancel" "$stop" "$again")" || rc=$?
        [ "$rc" -eq 0 ] || { [ "$rc" -eq 10 ] && return 0; return "$rc"; }
        case "$choice" in
            "$status") wizard_exec '確保ジョブの状態' wizard_cli hold status || rc=$? ;;
            "$start")
                local WIZARD_NEW_HOLD_PARTITION="${AGENTRUN_SLURM_PARTITION:-}" WIZARD_NEW_HOLD_TIME='' WIZARD_NEW_HOLD_INFO=''
                local -a hold_args=()
                wizard_new_hold || rc=$?
                if [ "$rc" -eq 0 ]; then
                    hold_args=(--partition "$WIZARD_NEW_HOLD_PARTITION")
                    [ -z "$WIZARD_NEW_HOLD_TIME" ] || hold_args+=(--time "$WIZARD_NEW_HOLD_TIME")
                    if wizard_confirm "${WIZARD_NEW_HOLD_INFO}"$'\n'"確保する時間: ${WIZARD_NEW_HOLD_TIME:-パーティションの上限}"$'\n'"この確保ジョブを作りますか？" 1; then
                        wizard_exec '確保ジョブを作る' wizard_cli hold start "${hold_args[@]}" || rc=$?
                    else rc=$?; [ "$rc" -eq 1 ] && rc=0; fi
                elif [ "$rc" -eq 11 ]; then rc=0; fi ;;
            "$cancel")
                local WIZARD_RUN=''
                wizard_pick_run || rc=$?
                [ "$rc" -ne 0 ] || [ -z "$WIZARD_RUN" ] || {
                    if wizard_confirm "$(basename "$WIZARD_RUN") を止めますか？" 0; then
                        wizard_exec 'セッションを止める' wizard_cli hold cancel "$WIZARD_RUN" || rc=$?
                    else rc=$?; [ "$rc" -eq 1 ] && rc=0; fi
                } ;;
            "$stop") wizard_exec '確保ジョブを解放する' wizard_cli hold stop || rc=$? ;;
            "$again") wizard_exec '終わった確保ジョブのセッションを再開する' wizard_cli hold resume || rc=$? ;;
        esac
        wizard_menu_rc "$rc" || return $?
    done
}

# ---------------------------------------------------------------------------
# Runs: pick one, then act on it
# ---------------------------------------------------------------------------

wizard_pick_run() {
    # Sets WIZARD_RUN to the chosen run directory.
    local -a paths=() labels=()
    local path text choice index
    while IFS=$'\t' read -r path text; do
        [ -n "$path" ] || continue
        paths+=("$path") labels+=("$text")
    done < <(wizard_python run_menu.py runs "$PWD" 2>/dev/null)
    if [ "${#paths[@]}" -eq 0 ]; then
        wizard_banner "run が見つかりません（$PWD/.agent-runs と、起動中の run の登録簿を探しました）。run を起動したディレクトリで wizard を開いてください。" || return $?
        return 10
    fi
    choice="$(wizard_select 'どの run を見ますか？（新しい順。別ディレクトリの run は括弧内にプロジェクト名）' "${labels[@]}")" || return $?
    for index in "${!labels[@]}"; do
        [ "${labels[index]}" != "$choice" ] || { WIZARD_RUN="${paths[index]}"; return 0; }
    done
    return 10
}

wizard_runs() {
    local rc=0 WIZARD_RUN=''
    while :; do
        rc=0
        wizard_pick_run || rc=$?
        [ "$rc" -eq 0 ] || { [ "$rc" -eq 10 ] && return 0; return "$rc"; }
        wizard_run_actions "$WIZARD_RUN" || rc=$?
        wizard_menu_rc "$rc" || return $?
    done
}

wizard_run_actions() {
    local run="$1" choice rc summary
    local logs='ログを見る' status='status.json を見る' verify='成果物を点検する（verify-run）'
    local reviews='相互監査の一覧と対話を見る' follow='相互監査を追いかけて表示する（Ctrl+C で戻る）'
    local export='会話履歴を今すぐ保存し直す（保存に失敗したときや、最新の内容で上書きしたいとき）'
    local watch='バッチジョブの終了を待って会話履歴を回収する（回収がまだ終わっていないバッチ run）'
    local template='この run の設定をテンプレートとして保存する'
    local resume='この run の会話を再開する（設定を確認してから新しいジョブで対話再開）'
    local message='実行中のこのセッションに伝言を送る（エージェントにはユーザーの依頼として届く）'
    while :; do
        rc=0
        # One call: a line of flags (resumable, has reviews, batch, messageable), then the summary ("-" if unreadable).
        local menu flags
        menu="$(wizard_python run_menu.py menu "$run" 2>/dev/null)" || menu=""
        flags="${menu%%$'\n'*}" summary="${menu#*$'\n'}"
        [[ "$flags" =~ ^[01]{4}$ ]] && [ "$menu" != "$flags" ] && [ "$summary" != - ] || summary="$run"
        [[ "$flags" =~ ^[01]{4}$ ]] || flags=0000
        local -a options=()
        [ "${flags:0:1}" = 0 ] || options+=("$resume")
        options+=("$logs" "$status" "$verify")
        [ "${flags:1:1}" = 0 ] || options+=("$reviews" "$follow")
        options+=("$export")
        [ "${flags:2:1}" = 0 ] || options+=("$watch")
        options+=("$template")
        [ "${flags:3:1}" = 0 ] || options+=("$message")
        choice="$(wizard_select "${summary}"$'\n\n'"この run で何をしますか？" "${options[@]}")" || rc=$?
        [ "$rc" -eq 0 ] || { [ "$rc" -eq 10 ] && return 0; return "$rc"; }
        case "$choice" in
            "$logs") wizard_run_logs "$run" || rc=$? ;;
            "$status")
                if [ -s "$run/live/status.json" ]; then wizard_exec 'status.json' python3 -m json.tool "$run/live/status.json" || rc=$?
                else wizard_banner 'status.json はまだ空です（実行中か、準備だけの run です）。' || rc=$?; fi ;;
            "$verify") wizard_exec '成果物の点検' wizard_cli verify-run "$run" || rc=$? ;;
            "$reviews") wizard_exec '相互監査' wizard_cli reviews "$run" || rc=$? ;;
            "$follow") wizard_exec '相互監査（追いかけ表示）' wizard_cli reviews "$run" --follow || rc=$? ;;
            "$export") wizard_exec '会話履歴の保存' wizard_cli history "$run" || rc=$? ;;
            "$watch") wizard_exec '会話履歴の回収（ジョブの終了まで待ちます。Ctrl+C で戻る）' wizard_cli history --watch "$run" || rc=$? ;;
            "$template") wizard_run_template "$run" || rc=$? ;;
            "$resume") _AGENTRUN_ASK_NAME=1 wizard_exec '会話の再開' wizard_cli resume "$run" || rc=$? ;;
            "$message") wizard_run_message "$run" || rc=$? ;;
        esac
        wizard_menu_rc "$rc" || return $?
    done
}

# ---------------------------------------------------------------------------
# Delegated work (agent-delegate): pick a run, then one of its delegations
# ---------------------------------------------------------------------------

wizard_delegations() {
    local rc=0 WIZARD_RUN=''
    while :; do
        rc=0
        wizard_pick_run || rc=$?
        [ "$rc" -eq 0 ] || { [ "$rc" -eq 10 ] && return 0; return "$rc"; }
        wizard_run_delegations "$WIZARD_RUN" || rc=$?
        wizard_menu_rc "$rc" || return $?
    done
}

wizard_run_delegations() {
    local run="$1" ident flag label choice action rc index out err errfile
    local show='中身を見る（状態・変更したファイル・result.md）'
    local cancel='中止を依頼する（動いているセッションの委任サービスが数秒のうちに止めます）'
    while :; do
        rc=0
        # One line per delegation: ID, 1 when a cancel can be requested, label (delegations_view.py choices).
        # Its stderr names what it could not read: shown, never taken for "no delegations".
        errfile="$(mktemp)"
        out="$(wizard_python delegations_view.py choices "$run" 2>"$errfile")" || rc=$?
        err="$(cat "$errfile")"
        rm -f "$errfile"
        if [ "$rc" -ne 0 ]; then
            wizard_banner "委任した作業の記録を読めません: $err" || return $?
            return 0
        fi
        [ -z "$err" ] || wizard_banner "$err" || return $?
        local -a ids=() flags=() labels=()
        while IFS=$'\t' read -r ident flag label; do
            [ -n "$ident" ] || continue
            ids+=("$ident") flags+=("$flag") labels+=("$label")
        done <<< "$out"
        if [ "${#ids[@]}" -eq 0 ]; then
            wizard_banner "$(basename "$run") には委任した作業の記録がありません（再開をまたいで保存した、同じ会話のほかの run の分も含めて）。" || return $?
            return 0
        fi
        choice="$(wizard_select "$(basename "$run") の委任した作業 — どれを見ますか？（この run の分を古い順に、そのあとに同じ会話のほかの run の分。ほかの run のものは括弧内に run）" "${labels[@]}")" || rc=$?
        [ "$rc" -eq 0 ] || { [ "$rc" -eq 10 ] && return 0; return "$rc"; }
        for index in "${!labels[@]}"; do
            [ "${labels[index]}" = "$choice" ] && break
        done
        ident="${ids[index]}"
        action="$show"
        if [ "${flags[index]}" = 1 ]; then
            action="$(wizard_select "$choice"$'\n\n'"この委任をどうしますか？" "$show" "$cancel")" || rc=$?
            [ "$rc" -ne 10 ] || continue
            [ "$rc" -eq 0 ] || return "$rc"
        fi
        case "$action" in
            "$show") wizard_exec "委任した作業 $ident" wizard_cli delegations show "$run" "$ident" || rc=$? ;;
            "$cancel")
                if wizard_confirm "$ident の中止を依頼しますか？（委任先がそれまでに変えたファイルはパッチに残ります）" 0; then
                    wizard_exec '委任した作業の中止の依頼' wizard_cli delegations cancel "$run" "$ident" || rc=$?
                else rc=$?; [ "$rc" -eq 1 ] && rc=0; fi ;;
        esac
        wizard_menu_rc "$rc" || return $?
    done
}

wizard_run_message() {
    local run="$1" text rc=0
    text="$(wizard_input '伝言の本文（作業中なら次の区切りで、入力待ちなら入力が 1 分ないときに届きます）' '')" || rc=$?
    [ "$rc" -eq 0 ] || { [ "$rc" -eq 10 ] && return 0; return "$rc"; }
    [ -n "${text//[[:space:]]/}" ] || { wizard_banner '本文が空なので送りませんでした。' || return $?; return 0; }
    wizard_exec '伝言を送る' wizard_cli send "$run" --text "$text"
}

wizard_run_logs() {
    local run="$1" name size choice rc=0 how
    local -a files=() labels=()
    while IFS=$'\t' read -r name size; do
        [ -n "$name" ] || continue
        files+=("$name") labels+=("$name（$size）")
    done < <(wizard_python run_menu.py logs "$run" 2>/dev/null)
    if [ "${#files[@]}" -eq 0 ]; then
        wizard_banner 'まだ中身のあるログはありません。' || return $?
        return 0
    fi
    while :; do
        rc=0
        choice="$(wizard_select 'どのログを見ますか？' "${labels[@]}")" || rc=$?
        [ "$rc" -eq 0 ] || { [ "$rc" -eq 10 ] && return 0; return "$rc"; }
        name="${choice%%（*}"
        how="$(wizard_select "$name をどう表示しますか？" '末尾 200 行を表示する' '追いかけて表示する（新しい行を待つ。Ctrl+C で戻る）')" || rc=$?
        [ "$rc" -ne 10 ] || continue
        [ "$rc" -eq 0 ] || return "$rc"
        case "$how" in
            末尾*) wizard_exec "$name（末尾 200 行）" tail -n 200 "$run/live/$name" || rc=$? ;;
            *) wizard_exec "$name（追いかけ表示）" tail -n 50 -f "$run/live/$name" || rc=$? ;;
        esac
        wizard_menu_rc "$rc" || return $?
    done
}

wizard_run_template() {
    local run="$1" rc=0 out
    wizard_template_name '' || rc=$?
    [ "$rc" -eq 0 ] || return "$rc"
    out="$(template_tool from-run "$WIZARD_NAME" --run "$PWD/.agent-runs" "${WIZARD_FORCE[@]+"${WIZARD_FORCE[@]}"}" -- "$run" 2>&1)" || true
    WIZARD_TEMPLATE_CACHE=''
    wizard_banner "$out"
}

# ---------------------------------------------------------------------------
# Conversation history
# ---------------------------------------------------------------------------

# The folder to export the conversations to, with ~ expanded (the last one used is the default).
# Returns wizard_path_input's status (10: back, 130: cancel).
wizard_export_dir() {
    local directory
    directory="$(cat "$WIZARD_EXPORT_DIR_FILE" 2>/dev/null || true)"
    directory="$(wizard_path_input '書き出し先のフォルダ（Obsidian の保管庫の中のフォルダなど）' "${directory:-$HOME/agent-history}")" || return $?
    wizard_expand_tilde "$directory"
}

# Remembers DIR as the next export's default folder.
wizard_remember_export_dir() {
    mkdir -p "$(dirname "$WIZARD_EXPORT_DIR_FILE")" && printf '%s\n' "$1" > "$WIZARD_EXPORT_DIR_FILE"
}

wizard_history_schedule() {
    local state choice rc=0 directory at
    local add='登録する（登録済みなら置き換える）' off='解除する'
    state="$(wizard_python history_schedule.py show 2>&1)" || state="（状態を読めません）"
    choice="$(wizard_select "${state}"$'\n\n'"毎日決まった時刻に、実行中のセッションも含めて全部の会話を書き出します。" "$add" "$off")" || rc=$?
    [ "$rc" -eq 0 ] || { [ "$rc" -eq 10 ] && return 0; return "$rc"; }
    if [ "$choice" = "$off" ]; then
        wizard_exec '自動書き出しの解除' wizard_python history_schedule.py remove
        return
    fi
    directory="$(wizard_export_dir)" || return $?
    [ -n "$directory" ] || { wizard_banner 'フォルダを入力してください。'; return; }
    at="$(wizard_input '毎日の実行時刻（東京時間、時:分）' '04:00')" || return $?
    wizard_remember_export_dir "$directory"
    wizard_exec '自動書き出しの登録' wizard_python history_schedule.py install "$directory" --at "${at:-04:00}"
}

wizard_history() {
    local list='一覧を見る（新しい順）' search='キーワードで検索する' export='Markdown として書き出す（Obsidian など向け）'
    local rename='会話の名前を変える' schedule='毎日の自動書き出しを設定する（cron）'
    local host='書き出すノートに入れるマシンの名前（host）'
    local report='Orchestrator の委任・監査の報告を読む'
    local choice rc filter words directory
    while :; do
        rc=0
        choice="$(wizard_select '会話履歴 — 保存した全プロジェクトの会話が対象です' "$list" "$search" "$rename" "$export" "$schedule" "$host" "$report")" || rc=$?
        [ "$rc" -eq 0 ] || { [ "$rc" -eq 10 ] && return 0; return "$rc"; }
        case "$choice" in
            "$list")
                filter="$(wizard_input '作業リポジトリのパスの一部で絞り込む（空ならすべて）' '')" || rc=$?
                [ "$rc" -ne 10 ] || continue
                [ "$rc" -eq 0 ] || return "$rc"
                wizard_exec '会話履歴の一覧' wizard_python history_index.py list --limit 30 ${filter:+--repo "$filter"} || rc=$? ;;
            "$search")
                words="$(wizard_input '検索する語（空白で区切ると、すべてを含む会話）' '')" || rc=$?
                [ "$rc" -ne 10 ] || continue
                [ "$rc" -eq 0 ] || return "$rc"
                local -a terms=()
                read -r -a terms <<< "$words"
                if [ "${#terms[@]}" -eq 0 ]; then wizard_banner '検索する語を入力してください。' || rc=$?
                else wizard_exec "会話履歴の検索: $words" wizard_python history_index.py search "${terms[@]}" --limit 30 || rc=$?; fi ;;
            "$rename") wizard_history_rename || rc=$? ;;
            "$schedule") wizard_history_schedule || rc=$? ;;
            "$host") wizard_history_host || rc=$? ;;
            "$report") wizard_history_report || rc=$? ;;
            "$export")
                directory="$(wizard_export_dir)" || rc=$?
                [ "$rc" -ne 10 ] || continue
                [ "$rc" -eq 0 ] || return "$rc"
                [ -n "$directory" ] || { wizard_banner 'フォルダを入力してください。' || return $?; continue; }
                if wizard_confirm "$directory に、1 会話 1 ファイルで書き出します。2 回目以降は変わった会話だけ書き直し、このコマンドが書いていないファイルには触れません。書き出しますか？" 1; then
                    wizard_remember_export_dir "$directory"
                    local live=()
                    if wizard_confirm '実行中のセッションも、今の時点の内容で保存してから書き出しますか？（終了時の保存で、あとから全文に置き換わります）' 1; then live=(--live)
                    else rc=$?; [ "$rc" -ne 10 ] || continue; [ "$rc" -eq 1 ] || return "$rc"; rc=0; fi
                    wizard_exec '会話履歴の書き出し' wizard_python history_index.py export-md "$directory" "${live[@]+"${live[@]}"}" || rc=$?
                else rc=$?; fi ;;
        esac
        wizard_menu_rc "$rc" || return $?
    done
}

wizard_history_report() {
    local archive task attempt label choice index rc=0
    local -a archives=() tasks=() attempts=() labels=()
    while IFS=$'\t' read -r archive task attempt label; do
        [ -n "$label" ] || continue
        archives+=("$archive") tasks+=("$task") attempts+=("$attempt")
        labels+=("$(( ${#labels[@]} + 1 )). $label")
    done < <(wizard_python history_index.py report-choices --limit 40)
    if [ "${#labels[@]}" -eq 0 ]; then
        wizard_banner '保存された委任・監査の報告はまだありません。'
        return $?
    fi
    choice="$(wizard_select '報告を選んでください（最近の会話から最大 40 件）' "${labels[@]}")" || rc=$?
    [ "$rc" -eq 0 ] || return "$rc"
    for index in "${!labels[@]}"; do
        if [ "${labels[$index]}" = "$choice" ]; then
            wizard_exec '委任・監査の報告（記録されたデータ）' wizard_python history_index.py report \
                "${archives[$index]}" "${tasks[$index]}" "${attempts[$index]}" --pager
            return $?
        fi
    done
}

wizard_history_host() {
    local current name rc=0
    current="$(wizard_python history_index.py host get 2>/dev/null || true)"
    name="$(wizard_input 'このマシンの名前（ノートの host と host/名前 のタグ。例: david02。空にすると書きません）' "$current")" || rc=$?
    [ "$rc" -ne 10 ] || return 0
    [ "$rc" -eq 0 ] || return "$rc"
    if [ -n "${name//[[:space:]]/}" ]; then
        wizard_exec 'マシンの名前の登録' wizard_python history_index.py host set "$name"
    elif [ -n "$current" ]; then
        wizard_exec 'マシンの名前の解除' wizard_python history_index.py host unset
    else
        wizard_banner '名前は登録されていません。ノートに host は書きません。'
    fi
}

wizard_history_rename() {
    local id label current choice name rc=0 index
    local -a ids=() labels=() names=()
    while IFS=$'\t' read -r id label current; do
        [ -n "$id" ] || continue
        ids+=("$id") labels+=("$label") names+=("$current")
    done < <(wizard_python history_index.py choices --limit 40 2>/dev/null)
    if [ "${#ids[@]}" -eq 0 ]; then
        wizard_banner '保存された会話はまだありません。'
        return $?
    fi
    choice="$(wizard_select '名前を変える会話を選んでください（新しい順に 40 件）' "${labels[@]}")" || rc=$?
    [ "$rc" -eq 0 ] || { [ "$rc" -eq 10 ] && return 0; return "$rc"; }
    for index in "${!labels[@]}"; do
        [ "${labels[$index]}" != "$choice" ] || { id="${ids[$index]}"; current="${names[$index]}"; }
    done
    name="$(wizard_input '新しい名前（空にすると、エージェントが付けた名前に戻します）' "$current")" || rc=$?
    [ "$rc" -ne 10 ] || return 0
    [ "$rc" -eq 0 ] || return "$rc"
    if [ -n "$name" ]; then
        wizard_exec '会話の名前の変更' wizard_python history_index.py rename "$id" "$name"
    elif wizard_confirm '名前が空です。自分で付けた名前を消して、エージェントが付けた名前に戻しますか？' 0; then
        wizard_exec '会話の名前を元に戻す' wizard_python history_index.py rename "$id" --clear
    else
        rc=$?
        [ "$rc" -eq 1 ] || return "$rc"
    fi
}

# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

wizard_auth_agent() {
    # Sets WIZARD_AUTH_ARGS for the chosen agent.
    local prompt="$1" all_label="$2" choice
    local claude='claude（Claude Code）' codex='codex（Codex）' agy='antigravity（Antigravity CLI）'
    choice="$(wizard_select "$prompt" "$claude" "$codex" "$agy" ${all_label:+"$all_label"})" || return $?
    case "$choice" in
        "$claude") WIZARD_AUTH_ARGS=(--agent claude) ;;
        "$codex") WIZARD_AUTH_ARGS=(--agent codex) ;;
        "$agy") WIZARD_AUTH_ARGS=(--agent antigravity) ;;
        *) WIZARD_AUTH_ARGS=(--all) ;;
    esac
}

wizard_auth() {
    local status='状態を確認する' login='ログインする（各 CLI のログインを起動します）'
    local import='ホストでログイン済みの認証を取り込む' reset='保存した認証を削除する（リセット）'
    local trust='Claude Code の作業フォルダの信頼を確認・解除する' repo trust_status
    local choice rc
    local -a WIZARD_AUTH_ARGS=()
    while :; do
        rc=0
        choice="$(wizard_select '認証 — 取り込んだ認証は、実行中の run にも反映されます' "$status" "$login" "$import" "$reset" "$trust")" || rc=$?
        [ "$rc" -eq 0 ] || { [ "$rc" -eq 10 ] && return 0; return "$rc"; }
        case "$choice" in
            "$status") wizard_exec '認証の状態' wizard_cli auth status || rc=$? ;;
            "$trust")
                wizard_ask repo 'Claude Code の作業フォルダ' "$PWD" wizard_valid_repo || rc=$?
                if [ "$rc" -eq 0 ]; then
                    trust_status="$(wizard_cli claude-trust status --repo "$repo")" || rc=$?
                    if [ "$rc" -ne 0 ]; then wizard_pause || rc=$?
                    elif wizard_confirm "$trust_status"$'\nこのフォルダの信頼を解除し、次回の起動時に確認し直しますか？' 0; then
                        wizard_exec 'Claude Code の信頼を解除' wizard_cli claude-trust reset --repo "$repo" || rc=$?
                    else rc=$?; fi
                fi ;;
            "$login")
                wizard_auth_agent 'どのエージェントにログインしますか？' 'すべて（claude・codex・antigravity）' || rc=$?
                [ "$rc" -ne 0 ] || wizard_exec 'ログイン' wizard_cli auth login "${WIZARD_AUTH_ARGS[@]}" || rc=$? ;;
            "$import")
                wizard_auth_agent 'どのエージェントの認証を取り込みますか？' 'すべて（claude・codex・antigravity）' || rc=$?
                [ "$rc" -ne 0 ] || wizard_exec '認証の取り込み' wizard_cli auth import "${WIZARD_AUTH_ARGS[@]}" || rc=$? ;;
            "$reset")
                wizard_auth_agent 'どのエージェントの保存済み認証を削除しますか？' '' || rc=$?
                if [ "$rc" -eq 0 ]; then
                    if wizard_confirm "${WIZARD_AUTH_ARGS[1]} の保存済み認証を削除します。次に使う前にログインか取り込みが必要になります。削除しますか？" 0; then
                        wizard_exec '認証の削除' wizard_cli auth reset "${WIZARD_AUTH_ARGS[@]}" || rc=$?
                    else rc=$?; fi
                fi ;;
        esac
        wizard_menu_rc "$rc" || return $?
    done
}

# ---------------------------------------------------------------------------
# Environment checks and maintenance
# ---------------------------------------------------------------------------

wizard_checks() {
    local doctor='起動に必要なものを点検する（doctor）' agents='エージェント CLI があるか確認する（agents）'
    local validate='このリポジトリの設定ファイルを検証する（validate）'
    local smoke='Slurm で最小のテストジョブを動かす（smoke-test）'
    local sync='フックとスキルの設定を同期し直す（sync-claude / sync-codex / sync-antigravity）'
    local shared='共有フォルダを設定する（監督セッション用。parent と計算ノードで同じパスに見える場所）'
    local choice rc which
    while :; do
        rc=0
        choice="$(wizard_select '環境の点検と設定' "$doctor" "$agents" "$validate" "$smoke" "$sync" "$shared")" || rc=$?
        [ "$rc" -eq 0 ] || { [ "$rc" -eq 10 ] && return 0; return "$rc"; }
        case "$choice" in
            "$doctor")
                which="$(wizard_select 'どのエージェントについて点検しますか？' claude codex antigravity 'すべて')" || rc=$?
                if [ "$rc" -eq 0 ]; then
                    case "$which" in すべて) wizard_exec 'doctor' wizard_cli doctor --all || rc=$? ;;
                        *) wizard_exec "doctor（$which）" wizard_cli doctor --agent "$which" || rc=$? ;; esac
                fi ;;
            "$agents") wizard_exec 'エージェント CLI' wizard_cli agents || rc=$? ;;
            "$shared") wizard_shared || rc=$? ;;
            "$validate") wizard_exec 'validate' wizard_cli validate || rc=$? ;;
            "$smoke")
                which="$(wizard_select 'どのエージェントで試しますか？' claude codex antigravity)" || rc=$?
                if [ "$rc" -eq 0 ]; then
                    if wizard_confirm 'sbatch で投入しますか？（No なら投入用ファイルを作るだけ）' 1; then
                        wizard_exec "smoke-test（$which）" wizard_cli smoke-test --agent "$which" --submit || rc=$?
                    else
                        rc=$?
                        [ "$rc" -ne 1 ] || { rc=0; wizard_exec "smoke-test（$which、準備のみ）" wizard_cli smoke-test --agent "$which" || rc=$?; }
                    fi
                fi ;;
            "$sync")
                which="$(wizard_select 'どれを同期しますか？（agentrun リポジトリ内の設定ファイルを書き換えます）' \
                    'Claude Code（agents/claude/settings.json のフック、CLAUDE.md、skills）' \
                    'Codex（agents/codex/requirements.toml のフック、AGENTS.md、skills）' \
                    'Antigravity（agents/antigravity/hooks.json のフック、GEMINI.md、skills）')" || rc=$?
                if [ "$rc" -eq 0 ]; then
                    case "$which" in Claude*) wizard_exec 'sync-claude' wizard_cli sync-claude || rc=$? ;;
                        Codex*) wizard_exec 'sync-codex' wizard_cli sync-codex || rc=$? ;;
                        *) wizard_exec 'sync-antigravity' wizard_cli sync-antigravity || rc=$? ;; esac
                fi ;;
        esac
        wizard_menu_rc "$rc" || return $?
    done
}

# ---------------------------------------------------------------------------
# Skills and goal files
# ---------------------------------------------------------------------------

wizard_extension() {
    local list='一覧を見る' add='登録する（agentrun-extension.json のあるフォルダ）' remove='外す'
    local choice rc=0 folder name
    local -a names=()
    choice="$(wizard_select '拡張 — 登録した拡張は、次に起動するセッションから使われます' "$list" "$add" "$remove")" || rc=$?
    [ "$rc" -eq 0 ] || { [ "$rc" -eq 10 ] && return 0; return "$rc"; }
    case "$choice" in
        "$list") wizard_exec '拡張の一覧' wizard_python extensions.py list ;;
        "$add")
            folder="$(wizard_path_input '拡張のフォルダ（例: ~/workspace/my-env/agent-procwatch）' '')" || rc=$?
            [ "$rc" -ne 10 ] || return 0
            [ "$rc" -eq 0 ] || return "$rc"
            folder="$(wizard_expand_tilde "$folder")"
            [ -n "$folder" ] || { wizard_banner 'フォルダを入力してください。'; return; }
            wizard_exec '拡張の登録' wizard_python extensions.py add "$folder" ;;
        "$remove")
            while IFS= read -r name; do
                [ -z "$name" ] || names+=("$name")
            done < <(wizard_python extensions.py names 2>/dev/null)
            if [ "${#names[@]}" -eq 0 ]; then
                wizard_banner '使える拡張は登録されていません（使えなくなった拡張は agentrun extension remove で外せます）。'
                return
            fi
            name="$(wizard_select '外す拡張を選んでください' "${names[@]}")" || rc=$?
            [ "$rc" -eq 0 ] || { [ "$rc" -eq 10 ] && return 0; return "$rc"; }
            wizard_exec '拡張を外す' wizard_python extensions.py remove "$name" ;;
    esac
}

wizard_extend() {
    local skill='スキルを追加する（フォルダか Git の URL から）' goal='目標ファイル goal.yaml の雛形を作る'
    local extension='拡張（agentrun の外のツール）を登録する・外す・一覧を見る'
    local choice rc source names
    while :; do
        rc=0
        choice="$(wizard_select 'スキル・拡張の追加と目標ファイル' "$skill" "$goal" "$extension")" || rc=$?
        [ "$rc" -eq 0 ] || { [ "$rc" -eq 10 ] && return 0; return "$rc"; }
        case "$choice" in
            "$skill")
                source="$(wizard_input 'スキルのあるフォルダのパス、または Git の URL' '')" || rc=$?
                [ "$rc" -ne 10 ] || continue
                [ "$rc" -eq 0 ] || return "$rc"
                source="$(wizard_expand_tilde "$source")"
                [ -n "$source" ] || { wizard_banner 'パスか URL を入力してください。' || return $?; continue; }
                names="$(wizard_input '入れるスキルの名前（空白区切り。空ならすべて）' '')" || rc=$?
                [ "$rc" -ne 10 ] || continue
                [ "$rc" -eq 0 ] || return "$rc"
                local -a wanted=() force=()
                read -r -a wanted <<< "$names"
                if wizard_confirm '同じ名前のスキルが既にあれば上書きしますか？' 0; then force=(--force)
                else rc=$?; [ "$rc" -eq 1 ] || return "$rc"; rc=0; fi
                wizard_exec 'スキルの追加' wizard_cli skill-install "$source" "${wanted[@]+"${wanted[@]}"}" "${force[@]+"${force[@]}"}" || rc=$? ;;
            "$extension") wizard_extension || rc=$? ;;
            "$goal")
                if [ -e "$PWD/goal.yaml" ]; then
                    wizard_banner "$PWD/goal.yaml は既にあります。そのまま編集して、起動時の目標ファイルに指定してください。" || rc=$?
                elif wizard_confirm "$PWD/goal.yaml を雛形から作ります。作りますか？" 1; then
                    wizard_exec 'goal.yaml の作成' wizard_cli init-goal || rc=$?
                else rc=$?; fi ;;
        esac
        wizard_menu_rc "$rc" || return $?
    done
}

# ---------------------------------------------------------------------------
# The shared folder and the overseer session
# ---------------------------------------------------------------------------

wizard_shared() {
    local current folder rc=0
    current="$(wizard_python overseer.py shared get 2>/dev/null || true)"
    folder="$(wizard_path_input '共有フォルダ（parent と計算ノードの両方から同じパスで見えるフォルダ。プロジェクトの一覧と監督セッションの作業場所を置きます。空にすると設定を外します）' "$current")" || rc=$?
    [ "$rc" -ne 10 ] || return 0
    [ "$rc" -eq 0 ] || return "$rc"
    folder="$(wizard_expand_tilde "$folder")"
    if [ -n "${folder//[[:space:]]/}" ]; then
        wizard_exec '共有フォルダの設定' wizard_cli shared set "$folder"
    elif [ -n "$current" ]; then
        if wizard_confirm '共有フォルダの設定を外しますか？（フォルダの中身はそのままです。監督セッションは使えなくなります）' 0; then
            wizard_exec '共有フォルダの設定を外す' wizard_cli shared unset
        else rc=$?; [ "$rc" -eq 1 ] || return "$rc"; fi
    else
        wizard_banner '共有フォルダは設定されていません。'
    fi
}

wizard_overseer() {
    local shared choice agent rc=0
    local new='新しく起動する' resume='前の会話を再開する（監督セッションの作業フォルダの run から選ぶ）'
    shared="$(wizard_python overseer.py shared get 2>/dev/null || true)"
    if [ -z "$shared" ]; then
        wizard_banner '監督セッションには共有フォルダが必要です。先に設定します。' || return $?
        wizard_shared || return $?
        shared="$(wizard_python overseer.py shared get 2>/dev/null || true)"
        [ -n "$shared" ] || return 10
    fi
    choice="$(wizard_select "監督セッション — 全プロジェクトのセッションの記録を読んで答えます（共有フォルダ: $shared）" "$new" "$resume")" || rc=$?
    [ "$rc" -eq 0 ] || return "$rc"
    if [ "$choice" = "$new" ]; then
        agent="$(wizard_select 'エージェントを選んでください' claude codex antigravity)" || return $?
        local name='' line item
        wizard_ask name "$WIZARD_NAME_PROMPT" '' wizard_valid_name || return $?
        local -a args=(--agent "$agent")
        [ -z "$name" ] || args+=(--name "$name")
        wizard_confirm "$agent で監督セッションを起動しますか？（対話セッションです。作業フォルダ: $shared/overseer${name:+。名前: $name}）" 1 || {
            rc=$?; [ "$rc" -eq 1 ] && return 10; return "$rc"; }
        trap - INT TERM
        WIZARD_DONE=1
        line="agentrun overseer"
        for item in "${args[@]}"; do line+=" $(wizard_shell_quote "$item")"; done
        printf '\nwizard を使わずに同じ起動をするコマンド:\n  %s\n\n' "$line"
        command_overseer "${args[@]}"
    else
        trap - INT TERM
        WIZARD_DONE=1
        printf '\nwizard を使わずに同じ再開をするコマンド:\n  agentrun overseer resume\n\n'
        _AGENTRUN_ASK_NAME=1 command_overseer resume
    fi
}

# ---------------------------------------------------------------------------
# quick-start: the hold job, agentrun's tmux session, the overseer and the group chat at once
# ---------------------------------------------------------------------------

# Put the default (the saved choice) first, so Enter takes it.
wizard_default_first() {
    local default="$1" item
    shift
    WIZARD_ORDERED=("$default")
    for item in "$@"; do [ "$item" = "$default" ] || WIZARD_ORDERED+=("$item"); done
}

wizard_quick_start() {
    local shared fields choice line item rc=0
    local -a info=() args=() WIZARD_ORDERED=()
    local PARTITION="${PARTITION:-}"  # wizard_new_hold's fallback default (set when launching)
    shared="$(wizard_python overseer.py shared get 2>/dev/null || true)"
    if [ -z "$shared" ]; then
        if wizard_confirm '監督セッションとグループチャットには共有フォルダが必要です。今設定しますか？（いいえなら、確保ジョブと tmux だけを用意します）' 1; then
            wizard_shared || return $?
            shared="$(wizard_python overseer.py shared get 2>/dev/null || true)"
        else rc=$?; [ "$rc" -eq 1 ] || return "$rc"; rc=0; fi
    fi
    # The saved defaults: partition, time, overseer agent or none, group on/off, continue/new,
    # whether the group chat extension is registered.
    fields="$(wizard_python quick_start.py --show-defaults 2>&1)" || { wizard_banner "quick-start の既定を読めません: $fields"; return 0; }
    mapfile -t info <<< "$fields"
    if [ -z "$(hold_tool list 2>/dev/null)" ]; then
        wizard_banner '確保ジョブがないので、新しく作ります。' || return $?
        WIZARD_NEW_HOLD_PARTITION="${info[0]}" WIZARD_NEW_HOLD_TIME="${info[1]}"
        wizard_new_hold || rc=$?
        case "$rc" in 0) ;; 11) return 0 ;; *) return "$rc" ;; esac
        args+=(--partition "$WIZARD_NEW_HOLD_PARTITION")
        [ -z "$WIZARD_NEW_HOLD_TIME" ] || args+=(--time "$WIZARD_NEW_HOLD_TIME")
    fi
    local overseer=none group=off
    if [ -n "$shared" ]; then
        local none='なし（監督セッションを起動しない）'
        local default="${info[2]}"
        [ "$default" != none ] || default="$none"
        wizard_default_first "$default" claude codex antigravity "$none"
        choice="$(wizard_select '監督セッションのエージェント（先頭が前回保存した設定）' "${WIZARD_ORDERED[@]}")" || return $?
        if [ "$choice" = "$none" ]; then args+=(--no-overseer); else overseer="$choice"; args+=(--overseer "$choice"); fi
        if [ "${info[5]}" = 1 ]; then
            local yes='グループチャットも起動する' no='グループチャットは起動しない'
            if [ "${info[3]}" = on ]; then wizard_default_first "$yes" "$no"; else wizard_default_first "$no" "$yes"; fi
            choice="$(wizard_select 'グループチャット（チャットの窓を tmux のセッション agentrun につなぎます）' "${WIZARD_ORDERED[@]}")" || return $?
            if [ "$choice" = "$yes" ]; then group=on; args+=(--group); else args+=(--no-group); fi
        fi
        if [ "$overseer" != none ] || [ "$group" = on ]; then
            local again='前回の続きにする' fresh='新しく始める'
            if [ "${info[4]}" = new ]; then wizard_default_first "$fresh" "$again"; else wizard_default_first "$again" "$fresh"; fi
            choice="$(wizard_select '監督セッションとグループチャットを、前回の続きにしますか？（なければ新しく始めます）' "${WIZARD_ORDERED[@]}")" || return $?
            if [ "$choice" = "$fresh" ]; then args+=(--new); else args+=(--continue); fi
        fi
    fi
    line="agentrun quick-start"
    for item in "${args[@]}"; do line+=" $(wizard_shell_quote "$item")"; done
    printf '\nwizard を使わずに同じ準備をするコマンド:\n  %s\n' "$line"
    # Asked above already (the hold job's partition and time): no question in the command itself.
    wizard_exec '作業を始める（quick-start）' wizard_cli quick-start "${args[@]}" --yes --no-attach || rc=$?
    [ "$rc" -eq 0 ] || return "$rc"
    if wizard_confirm 'この選び方を、次回の quick-start の既定として保存しますか？' 0; then
        wizard_cli quick-start "${args[@]}" --save-only || true
    else rc=$?; [ "$rc" -eq 1 ] || return "$rc"; rc=0; fi
    if command -v tmux >/dev/null 2>&1 && tmux has-session -t '=agentrun' 2>/dev/null; then
        if wizard_confirm 'tmux のセッション agentrun に入りますか？（窓 0 の shell で agentrun assist などを始められます）' 1; then
            # Entering tmux ends the wizard: the terminal becomes the tmux client.
            trap - INT TERM
            WIZARD_DONE=1
            wizard_cli attach || rc=$?
            return "$rc"
        else rc=$?; [ "$rc" -eq 1 ] || return "$rc"; rc=0; fi
    fi
    return 0
}
