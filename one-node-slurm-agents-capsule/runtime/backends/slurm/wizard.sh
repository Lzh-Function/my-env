# The wizard's Slurm steps: where to launch (a hold job, a new hold job, a job of its own or another
# running job) and the hold-job menu. Sourced by backend.sh; the core wizard calls these by name.

# Where to run is asked for every launch that starts something; Slurm is queried once.
wizard_overlap_available() {
    local kind lines
    kind="$(wizard_place_kind)" || return 1
    if [ "$WIZARD_OVERLAP_LOADED" -eq 0 ]; then
        WIZARD_OVERLAP_LOADED=1
        lines="$(hold_tool list 2>/dev/null)" || lines=''
        [ -z "$lines" ] || mapfile -t WIZARD_HOLD_LINES <<< "$lines"
        lines="$(overlap_tool jobs "$PWD/.agent-runs")" || lines=''
        [ -z "$lines" ] || mapfile -t WIZARD_OVERLAP_JOBS <<< "$lines"
    fi
    return 0
}

wizard_uses_job_resources() {
    [ -n "$OVERLAP_JOB" ] || [ "$WIZARD_PLACE" = new ]
}

# The hold job to create: its partition and time limit (empty = the partition's limit).
wizard_new_hold() {
    local fields rc=0
    local -a info
    wizard_ask WIZARD_NEW_HOLD_PARTITION '確保するパーティション（空ならクラスタの既定）' "${WIZARD_NEW_HOLD_PARTITION:-$PARTITION}" || return $?
    if fields="$(hold_tool partition --partition "$WIZARD_NEW_HOLD_PARTITION" 2>&1)"; then
        mapfile -t info <<< "$fields"
        WIZARD_NEW_HOLD_PARTITION="${info[0]}"
        WIZARD_NEW_HOLD_INFO="partition ${info[0]} のノード ${info[5]} を確保します: CPU ${info[1]} / メモリ ${info[2]}MB（全部）/ GPU ${info[3]} / 上限時間 ${info[4]:-なし}"
    else
        wizard_banner "パーティションを確認できません: $fields" || return $?
        return 11
    fi
    wizard_ask WIZARD_NEW_HOLD_TIME "${WIZARD_NEW_HOLD_INFO}。確保する時間（HH:MM:SS か D-HH:MM:SS。空ならパーティションの上限）" "$WIZARD_NEW_HOLD_TIME" wizard_valid_hold_time || rc=$?
    return "$rc"
}

wizard_valid_hold_time() {
    [ -n "$1" ] || { printf '\n'; return; }
    wizard_valid_time "$1"
}

wizard_overlap() {
    local kind line choice fields prompt current='' rc
    local -a options=() info
    kind="$(wizard_place_kind)" || return 0
    local hold_prefix='確保ジョブに載せる: ' job_prefix='実行中のジョブに overlap する: '
    for line in "${WIZARD_HOLD_LINES[@]+"${WIZARD_HOLD_LINES[@]}"}"; do
        IFS=$'\t' read -r -a info <<< "$line"
        # An interactive session needs the hold job running; a batch run may wait for it.
        [ "$kind" = batch ] || [ "${info[1]}" = RUNNING ] || continue
        options+=("$hold_prefix${info[2]}")
        [ "$WIZARD_PLACE" != "hold:${info[0]}" ] || current="$hold_prefix${info[2]}"
    done
    local held="${#options[@]}"
    options+=("$WIZARD_PLACE_NEW" "$WIZARD_PLACE_OWN")
    [ "$WIZARD_PLACE" != new ] || current="$WIZARD_PLACE_NEW"
    [ "$WIZARD_PLACE" != own ] || current="$WIZARD_PLACE_OWN"
    if [ "$kind" = interactive ]; then
        for line in "${WIZARD_OVERLAP_JOBS[@]+"${WIZARD_OVERLAP_JOBS[@]}"}"; do
            options+=("$job_prefix$line")
            [ "$WIZARD_PLACE" != "job:${line%% *}" ] || current="$job_prefix$line"
        done
    fi
    # The previous choice first; otherwise a hold job when there is one, else a job of its own.
    if [ -z "$current" ]; then
        if [ "$held" -gt 0 ]; then current="${options[0]}"; else current="$WIZARD_PLACE_OWN"; fi
    fi
    local -a ordered=("$current")
    for line in "${options[@]}"; do [ "$line" = "$current" ] || ordered+=("$line"); done
    if [ "$held" -gt 0 ]; then
        prompt='どこで起動しますか？確保ジョブの中なら、ほかのセッションを閉じても止まりません（CPU・メモリ・GPU・制限時間は共有）'
    else
        prompt='どこで起動しますか？確保ジョブ（ノード全体を確保する何もしないジョブ）の中で動かすと、セッションを閉じてもほかのセッションは止まりません'
    fi
    while :; do
        choice="$(wizard_select "$prompt" "${ordered[@]}")" || return $?
        case "$choice" in
            "$WIZARD_PLACE_OWN") WIZARD_PLACE=own OVERLAP_JOB='' WIZARD_OVERLAP_INFO=''; return 0 ;;
            "$WIZARD_PLACE_NEW")
                rc=0
                wizard_new_hold || rc=$?
                case "$rc" in
                    0) WIZARD_PLACE=new OVERLAP_JOB='' WIZARD_OVERLAP_INFO=''; return 0 ;;
                    10|11) continue ;;
                    *) return "$rc" ;;
                esac ;;
            "$hold_prefix"*)
                for line in "${WIZARD_HOLD_LINES[@]}"; do
                    IFS=$'\t' read -r -a info <<< "$line"
                    [ "$hold_prefix${info[2]}" = "$choice" ] || continue
                    WIZARD_PLACE="hold:${info[0]}" OVERLAP_JOB="${info[0]}" WIZARD_OVERLAP_INFO="確保ジョブ ${info[2]}"
                    return 0
                done ;;
            "$job_prefix"*)
                if fields="$(overlap_tool info "$(printf '%s' "${choice#"$job_prefix"}" | cut -d' ' -f1)" 2>&1)"; then
                    mapfile -t info <<< "$fields"
                    WIZARD_PLACE="job:${info[0]}" OVERLAP_JOB="${info[0]}"
                    WIZARD_OVERLAP_INFO="job ${info[0]}${info[7]:+（${info[7]}）} / ノード: ${info[4]} / パーティション: ${info[3]} / CPU: ${info[1]} / GPU: ${info[2]} / 制限時間: ${info[5]}（経過 ${info[6]}）"
                    return 0
                fi
                wizard_banner "$fields" || return $? ;;
        esac
    done
}

# Create the hold job chosen in the wizard; an interactive launch waits until it runs.
wizard_start_hold() {
    local kind rc=0 fields
    kind="$(wizard_place_kind)"
    if [ "$kind" = batch ]; then hold_tool start "${hold_args[@]}" --no-wait || rc=$?
    else hold_tool start "${hold_args[@]}" || rc=$?; fi
    if [ "$rc" -ne 0 ]; then
        [ "$rc" -eq 1 ] && printf '確保ジョブが動き始めてから、もう一度起動してください（agentrun hold status で確認できます）\n' >&2
        return "$rc"
    fi
    fields="$(hold_tool select --any --partition "$WIZARD_NEW_HOLD_PARTITION")" || return $?
    # Options go before the prompt's "--".
    local -a with=() item
    local placed=0
    for item in "${args[@]}"; do
        if [ "$item" = -- ] && [ "$placed" -eq 0 ]; then with+=(--overlap "${fields%%$'\n'*}"); placed=1; fi
        with+=("$item")
    done
    [ "$placed" -eq 1 ] || with+=(--overlap "${fields%%$'\n'*}")
    args=("${with[@]}")
}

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
