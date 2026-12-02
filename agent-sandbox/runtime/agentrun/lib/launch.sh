# agentrun core: Launching: options, dry-run, the interactive session's lifecycle, prepare/submit, smoke-test, status and logs, resume, verify-run.
# Sourced by runtime/agentrun/agentrun; the backend's functions (backend_*) are already defined.

parse_run_args() {
    AGENT="$DEFAULT_AGENT"
    REPO="."
    GOAL=""
    GPUS=0
    MEM=""
    CPUS=""
    TIME_LIMIT=""
    PARTITION="${AGENTRUN_SLURM_PARTITION:-}"
    SHOW_MOUNTS=0
    SUBMIT=0
    PROMPT=""
    OVERLAP_JOB=""
    OVERLAP_SUMMARY=""
    HOLD_JOB="" HOLD_FIELDS=""
    NO_HOLD=0
    TEMPLATE_NAME=""
    TEMPLATE_MODE=""
    EXTRA_BINDS=()
    SECRETS_FILE="${AGENTRUN_SECRETS_FILE:-}"
    GH_BROKER_DISABLED=0
    local secrets_explicit=0 no_secrets=0 no_gh_broker=0
    [ -n "$SECRETS_FILE" ] && secrets_explicit=1
    ALLOW_FUSE="${AGENTRUN_ALLOW_FUSE:-0}"
    case "$ALLOW_FUSE" in
        1|true|yes) ALLOW_FUSE=1 ;;
        *) ALLOW_FUSE=0 ;;
    esac
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --agent|--repo|--goal|--gpus|--mem|--cpus|--time|--partition|--template|--overlap|--bind|--secrets-file)
                need_value "$1" "$#" ;;
        esac
        case "$1" in
            --agent) require_supported_agent "$2" || return $?; AGENT="$2"; shift 2 ;;
            --repo) REPO="$2"; shift 2 ;;
            --goal) GOAL="$2"; shift 2 ;;
            --gpus) GPUS="$2"; shift 2 ;;
            --mem) MEM="$2"; shift 2 ;;
            --cpus) CPUS="$2"; shift 2 ;;
            --time) TIME_LIMIT="$2"; shift 2 ;;
            --partition) PARTITION="$2"; shift 2 ;;
            --template)
                template_expand "$2" || exit $?
                set -- "${TEMPLATE_EXPANDED[@]}" "${@:3}"
                continue ;;
            --overlap)
                [[ "$2" =~ ^[0-9]+$ ]] || { printf -- '--overlap requires a numeric Slurm job ID: %s\n' "$2" >&2; exit 2; }
                OVERLAP_JOB="$2"; shift 2 ;;
            --no-hold) NO_HOLD=1; shift ;;
            --bind) EXTRA_BINDS+=("$2"); shift 2 ;;
            --no-binds) EXTRA_BINDS=(); shift ;;
            --allow-fuse) ALLOW_FUSE=1; shift ;;
            --no-allow-fuse) ALLOW_FUSE=0; shift ;;
            --secrets-file) SECRETS_FILE="$2"; secrets_explicit=1; no_secrets=0; shift 2 ;;
            --no-secrets) no_secrets=1; shift ;;
            --no-gh-broker) no_gh_broker=1; shift ;;
            --gh-broker) no_gh_broker=0; shift ;;
            --show-mounts) SHOW_MOUNTS=1; shift ;;
            --submit) SUBMIT=1; shift ;;
            --) shift; PROMPT="$*"; break ;;
            --*) printf '知らないオプションです: %s\n' "$1" >&2; exit 2 ;;
            *) PROMPT="${PROMPT:+$PROMPT }$1"; shift ;;
        esac
    done
    local bind
    local -a kept_binds=()
    for bind in "${EXTRA_BINDS[@]+"${EXTRA_BINDS[@]}"}"; do
        local src="${bind%%:*}"
        if [ "$src" = "$FUSE_DEVICE" ]; then
            # `--bind /dev/fuse:...` was the manual workaround; fold it into the
            # supported flag so the device is never bound twice.
            ALLOW_FUSE=1
            continue
        fi
        [ -e "$src" ] || { printf 'bind mount の元がありません: %s\n' "$src" >&2; exit 2; }
        # An explicit mount for an inherited destination replaces that mount.
        # A bind without a destination is mounted at its source as written (Apptainer, and
        # run_settings.bind when it saves one): compare that path, links in it not resolved.
        local destination="${bind#*:}" i replaced=0 previous
        if [ "$destination" = "$bind" ]; then destination="$(realpath -s -m -- "$src")"
        else destination="${destination%%:*}"; fi
        for i in "${!kept_binds[@]}"; do
            previous="${kept_binds[i]#*:}"
            if [ "$previous" = "${kept_binds[i]}" ]; then previous="$(realpath -s -m -- "$previous")"
            else previous="${previous%%:*}"; fi
            if [ "$destination" = "$previous" ]; then kept_binds[i]="$bind"; replaced=1; break; fi
        done
        [ "$replaced" -eq 1 ] || kept_binds+=("$bind")
    done
    EXTRA_BINDS=("${kept_binds[@]+"${kept_binds[@]}"}")
    # They become #SBATCH lines, srun options and `[ "$gpus" -gt 0 ]`: numbers only.
    [[ "$GPUS" =~ ^[0-9]+$ ]] || { printf -- '--gpus は 0 以上の整数で指定してください: %s\n' "$GPUS" >&2; exit 2; }
    GPUS="$((10#$GPUS))"
    [ -z "$CPUS" ] || [[ "$CPUS" =~ ^0*[1-9][0-9]*$ ]] || { printf -- '--cpus は 1 以上の整数で指定してください: %s\n' "$CPUS" >&2; exit 2; }
    resource_value_ok --mem "$MEM" || exit 2
    resource_value_ok --time "$TIME_LIMIT" || exit 2
    resource_value_ok --partition "$PARTITION" || exit 2
    resolve_secrets_file "$secrets_explicit" "$no_secrets"
    GH_BROKER_DISABLED="$no_gh_broker"
    resolve_gh_broker "$no_gh_broker"
    # agentrun usually runs on a login node while the capsule runs on a compute
    # node, so a missing device here is a warning, never a hard failure.
    if fuse_enabled && [ ! -e "$FUSE_DEVICE" ]; then
        printf '警告: このホストに %s がありません。--allow-fuse は、計算ノードにあるときだけ効きます\n' \
            "$FUSE_DEVICE" >&2
    fi
}

# --repo must be a folder and --goal a file, before anything is prepared or submitted.
check_repo_and_goal() {
    [ -d "$REPO" ] || { printf '作業リポジトリのフォルダがありません: %s\n' "$REPO" >&2; return 2; }
    [ -z "$GOAL" ] || [ -f "$GOAL" ] || { printf '目標ファイル（--goal）がありません: %s\n' "$GOAL" >&2; return 2; }
}

resolve_secrets_file() {
    local explicit="$1" disabled="$2"
    if [ "$disabled" -eq 1 ]; then
        SECRETS_FILE=""
        return 0
    fi
    if [ "$explicit" -eq 1 ]; then
        [ -f "$SECRETS_FILE" ] || { printf '秘密情報ファイルがありません: %s\n' "$SECRETS_FILE" >&2; exit 2; }
    elif [ -f "$DEFAULT_SECRETS_FILE" ]; then
        SECRETS_FILE="$DEFAULT_SECRETS_FILE"
    else
        SECRETS_FILE=""
        return 0
    fi
    SECRETS_FILE="$(cd "$(dirname "$SECRETS_FILE")" && pwd -P)/$(basename "$SECRETS_FILE")"
    warn_exposed_secret "$SECRETS_FILE" '秘密情報ファイル '
}

# Warn when a file of secrets can be read by others, or reached through --repo or a --bind:
# the file itself must never be reachable through a mount. PREFIX names it in the messages.
warn_exposed_secret() {
    local file="$1" prefix="${2:-}" bind
    if ! secrets_file_mode_ok "$file"; then
        printf '警告: %s をグループや他人が読めます。chmod 600 %q を実行してください\n' "$file" "$file" >&2
    fi
    if path_is_within "$file" "$REPO"; then
        printf '警告: %s%s は --repo %s の中にあり、/workspace からエージェントに見えます\n' "$prefix" "$file" "$REPO" >&2
    fi
    for bind in "${EXTRA_BINDS[@]+"${EXTRA_BINDS[@]}"}"; do
        if path_is_within "$file" "${bind%%:*}"; then
            printf '警告: %s%s は --bind %s からエージェントに見えます\n' "$prefix" "$file" "$bind" >&2
        fi
    done
}

resolve_gh_broker() {
    local disabled="${1:-${GH_BROKER_DISABLED:-0}}"
    GH_ENV_FILE=""
    if secrets_enabled && file_sets_key "$SECRETS_FILE" GH_TOKEN; then
        printf '警告: %s に GH_TOKEN があり、エージェントにトークンがそのまま渡ります。GitHub 仲介を使うには %s に移してください\n' \
            "$SECRETS_FILE" "$DEFAULT_GH_ENV_FILE" >&2
    fi
    [ "$disabled" -eq 0 ] || return 0
    [ -f "$DEFAULT_GH_ENV_FILE" ] && file_sets_key "$DEFAULT_GH_ENV_FILE" GH_TOKEN || return 0
    GH_ENV_FILE="$(cd "$(dirname "$DEFAULT_GH_ENV_FILE")" && pwd -P)/$(basename "$DEFAULT_GH_ENV_FILE")"
    warn_exposed_secret "$GH_ENV_FILE"
}


command_dry_run() {
    local mode="$1"; shift
    parse_run_args "$@"
    backend_check_options "$mode" || return $?
    if [ "$mode" = "assist" ] && [ "$SUBMIT" -eq 0 ]; then
        [ -z "$PROMPT" ] || printf '警告: 対話の assist では PROMPT を使いません\n' >&2
        PROMPT=""
    else
        [ -n "$PROMPT" ] || { printf '作業の指示（PROMPT）を指定してください\n' >&2; exit 2; }
    fi
    local id run_dir kind=none
    check_repo_and_goal || return $?
    [ -n "$TIME_LIMIT" ] || TIME_LIMIT="$(profile_time "$mode")"
    REPO="$(cd "$REPO" && pwd)"
    if [ "$mode" = "assist" ] && [ "$SUBMIT" -eq 0 ]; then kind=interactive
    elif [ "$SUBMIT" -eq 1 ]; then kind=batch; fi
    backend_prepare "$mode" "$kind" dry || return $?
    id="$(run_id "$mode" "$AGENT")"
    run_dir="$PWD/.agent-runs/$id"
    printf 'run_id: %s\nselected_profile: %s\nselected_agent: %s\nrepo: %s\nhost_run_directory: %s\n' "$id" "$mode" "$AGENT" "$REPO" "$run_dir"
    backend_dry_run_launch "$mode"
    local launch="batch"
    if [ "$mode" = "assist" ] && [ "$SUBMIT" -eq 0 ]; then
        launch="interactive"
    fi
    printf 'apptainer: '
    local SESSION_MOUNTS=""
    apptainer_command "$mode" "$AGENT" "$run_dir" "$GPUS" "$REPO" "$launch" || return $?
    printf '\nbind_mounts:\n'
    printf '  /etc/resolv.conf:/etc/resolv.conf:ro\n  /etc/hosts:/etc/hosts:ro\n'
    printf '  %s/home:/home/sandbox\n' "$run_dir"
    printf '  %s:/workspace:rw\n' "$REPO"
    printf '  %s:/runs:rw\n' "$run_dir"
    printf '  %s/scratch:/scratch:rw\n' "$run_dir"
    printf '  %s/cache:/cache:rw\n' "$run_dir"
    printf '  /scratch/%s:/node-scratch:rw %s\n' "$(id -un)" "$(backend_node_scratch_note)"
    shared_config_bind_specs | sed 's/^/  /'
    printf '  %s:/opt/agentrun:ro\n' "$ROOT_DIR/runtime/agentrun"
    extension_tool binds - | sed '/^$/d; s/^/  /'
    local session_src session_dst
    while IFS=$'\t' read -r session_src session_dst; do
        printf '  %s:%s:rw\n' "$session_src" "$session_dst"
    done <<< "$SESSION_MOUNTS"
    if fuse_enabled; then
        printf '  %s\n' "$(fuse_bind_spec)"
    fi
    local bind
    for bind in "${EXTRA_BINDS[@]+"${EXTRA_BINDS[@]}"}"; do
        printf '  %s\n' "$bind"
    done
    if [ "$SHOW_MOUNTS" -eq 1 ]; then
        home_config_mounts "$AGENT" "$run_dir" "$mode"
        printf '\n'
    fi
    if secrets_enabled; then
        printf 'secrets_file: %s\nsecret_keys: %s\n' "$SECRETS_FILE" "$(secret_keys_csv "$SECRETS_FILE")"
    else
        printf 'secrets_file: none\n'
    fi
    printf 'gh_broker: %s\n' "$(gh_broker_enabled && printf 'enabled (token: %s)' "$GH_ENV_FILE" || printf 'disabled')"
    printf '\n--- capsule.yaml ---\n'
    printf 'run_id: %s\nmode: %s\nagent: %s\nrepo: %s\ngoal: %s\nallow_fuse: %s\nsecret_keys: %s\ngh_broker: %s\noverlap_job: %s\n' \
        "$id" "$mode" "$AGENT" "$REPO" "$GOAL" "$(fuse_enabled && printf 'true' || printf 'false')" \
        "$(secrets_enabled && secret_keys_csv "$SECRETS_FILE")" "$(gh_broker_enabled && printf 'true' || printf 'false')" "$OVERLAP_JOB"
    printf '\n--- prompt.txt ---\n'
    local _ptmp
    _ptmp="$(mktemp)"
    write_prompt "$_ptmp" "$mode" "$AGENT" "$REPO" "$PROMPT" "$launch" \
        "${MEM:-$(profile_mem "$mode")}" "${CPUS:-$(profile_cpus "$mode")}" "$GPUS" "$TIME_LIMIT" "$PARTITION"
    cat "$_ptmp"
    rm -f "$_ptmp"
    printf '\n--- expected artifacts ---\n'
    profile_required_outputs "$mode"
}

# One line per shutdown step, so a slow step reads as "working on X", not as a hang.
_post_step_begin() {
    _post_step_started="$(date +%s%N)"
    printf '  %s…' "$1" >&2
}

_post_step_end() {
    local took=$(( ($(date +%s%N) - _post_step_started) / 100000000 ))
    if [ "$1" -eq 0 ]; then
        printf ' 完了（%d.%d 秒）\n' "$((took / 10))" "$((took % 10))" >&2
    elif [ "$1" -eq 124 ] || [ "$1" -eq 137 ]; then
        printf ' 時間切れで打ち切りました\n' >&2
    else
        printf ' 失敗（exit=%s）\n' "$1" >&2
    fi
}

# Usage: run_interactive_session RUN_DIR REPO LABEL COMMAND... (the backend's runner command).
run_interactive_session() {
    local run_dir="$1" repo_abs="$2" launch_label="$3"; shift 3
    local history_rc=0
    local terminal_fd="" terminal_state="" runner_pid="" session_started=0 agent_started=0 rc=0 cleanup_done=0

    _cleanup_interactive_session() {
        [ "$cleanup_done" -eq 0 ] || return 0
        cleanup_done=1
        trap '' HUP INT TERM
        # The agent wrote in the run folder until now: links it left at the names written below go first.
        python3 "$ROOT_DIR/runtime/agentrun/safe_files.py" prepare-run "$run_dir" 200>&- || true
        if [ "$session_started" -eq 1 ]; then
            # TTY自体が応答しない場合も、終了処理全体を止めない。
            timeout --foreground --kill-after=1s 3s bash -c '
                stty "$1" <&0 2>/dev/null || true
                printf "\033[?9l\033[?1000l\033[?1001l\033[?1002l\033[?1003l\033[?1004l\033[?1005l\033[?1006l\033[?1015l\033[?1016l\033[?2004l\033[?1l\033>" >&0
                # Enter, then leave the alternate screen: leaving restores the cursor saved on entry.
                # A bare ?1049l after the CLI already left would jump back to where the CLI started,
                # and the shell prompt would then overwrite the last lines the CLI printed (e.g. its resume hint).
                printf "\033[<u\033[=0u\033[>4;0m\033[?1049h\033[?1049l\033[?1047l\033[?47l\033[<u\033[=0u\033[>4;0m\033[0m\033[?25h" >&0
            ' bash "$terminal_state" <&"$terminal_fd" 200>&- || true
            session_started=0
        fi
        if [ -n "$terminal_fd" ]; then
            exec {terminal_fd}>&-
            terminal_fd=""
        fi
        local announce="$agent_started" step_rc post_log export_log home_log
        [ "$announce" -eq 0 ] || printf '\n' >&2
        # Logs the agent could have replaced (a folder or a fifo at the name) fall back to /dev/null.
        post_log="$(_agentrun_log_path "$run_dir/live/post_exit.log")"
        export_log="$(_agentrun_log_path "$run_dir/live/history_export.log")"
        home_log="$(_agentrun_log_path "$run_dir/live/home_cleanup.log")"
        if [ "$agent_started" -eq 1 ] && [ -f "$run_dir/session.json" ]; then
            _post_step_begin "会話の終了を記録しています（最大 10 秒）"
            step_rc=0
            # The braces send bash's own "Killed" notice for a timed-out step to the log, not the terminal.
            { timeout --kill-after=2s 10s python3 "$ROOT_DIR/runtime/agentrun/sessions.py" finalize "$run_dir" --exit-code "$rc" 200>&-; } \
                2>>"$post_log" || step_rc=$?
            _post_step_end "$step_rc"
            [ "$step_rc" -eq 0 ] || \
                printf 'セッションの終了記録を完了できませんでした。保存済みの会話はresume時に再検出します（詳細: %s）。\n' "$run_dir/live/post_exit.log" >&2
            # A conversation continued from the host's own copy goes back there (agentrun resume --host).
            if python3 "$ROOT_DIR/runtime/agentrun/host_sessions.py" linked "$run_dir" 2>/dev/null 200>&-; then
                _post_step_begin "ホストの会話に書き戻しています（最大 60 秒）"
                step_rc=0
                { timeout --kill-after=2s 60s python3 "$ROOT_DIR/runtime/agentrun/host_sessions.py" sync-out "$run_dir" 200>&-; } \
                    2>>"$post_log" || step_rc=$?
                _post_step_end "$step_rc"
                tail -n 3 "$post_log" 2>/dev/null | grep -E '書き戻しました|上書きはしません|同期しません' >&2 || true
            fi
            # Archiving must not hold the repository lock after the agent exits.
            exec 200>&-
            history_rc=0
            _post_step_begin "会話履歴を保存しています（最大 10 分）"
            { timeout --kill-after=2s 600s python3 "$ROOT_DIR/runtime/agentrun/history.py" export "$run_dir" 200>&-; } >> "$export_log" 2>&1 || history_rc=$?
            _post_step_end "$history_rc"
            if [ "$history_rc" -ne 0 ]; then
                case "$history_rc" in
                    124|137) timeout --kill-after=2s 5s python3 "$ROOT_DIR/runtime/agentrun/history.py" failure "$run_dir" "Conversation export timed out (exit=$history_rc); retry with agentrun history" 200>&- || true ;;
                esac
                printf '警告: 会話履歴の保存に失敗しました（exit=%s）。元の履歴は残っています。詳細: %s\n' "$history_rc" "$run_dir/live/history_export.log" >&2
            fi
            agent_started=0
        fi
        # 会話の保存後に一時HOMEを削除する。子processにはロックFDを渡さない。
        [ "$announce" -eq 0 ] || _post_step_begin "一時 home を削除しています（最大 15 秒）"
        step_rc=0
        { timeout --kill-after=2s 15s bash -c 'source "$1"; _agentrun_cleanup_home "$2"' bash "$ROOT_DIR/runtime/agentrun/process-cleanup.sh" "$run_dir" 200>&-; } \
            2>>"$home_log" || step_rc=$?
        [ "$announce" -eq 0 ] || _post_step_end "$step_rc"
        [ "$step_rc" -eq 0 ] || \
            printf '一時homeの削除を完了できませんでした: %s/home（exit=%s、詳細: live/home_cleanup.log）\n' "$run_dir" "$step_rc" >&2
        exec 200>&-
    }

    _stop_interactive_session() {
        local signal_status="$1" _stop_wait
        rc="$signal_status"
        trap '' HUP INT TERM
        if [ -n "$runner_pid" ]; then
            kill -TERM "$runner_pid" 2>/dev/null || true
            # 監視processへの停止要求も無期限には待たない。
            for ((_stop_wait = 0; _stop_wait < ${BACKEND_STOP_WAIT:-100}; _stop_wait++)); do
                kill -0 "$runner_pid" 2>/dev/null || break
                sleep 0.1 200>&-
            done
            if kill -0 "$runner_pid" 2>/dev/null; then
                kill -KILL "$runner_pid" 2>/dev/null || true
            else
                wait "$runner_pid" 2>/dev/null || true
            fi
        fi
        exit "$signal_status"
    }

    trap _cleanup_interactive_session EXIT
    trap '_stop_interactive_session 129' HUP
    trap '_stop_interactive_session 130' INT
    trap '_stop_interactive_session 143' TERM
    if ! { exec {terminal_fd}<>/dev/tty; } 2>/dev/null; then
        printf '対話の assist には端末が必要です。バッチで動かすときは --submit を付けてください\n' >&2
        rc=1
        exit 1
    fi
    terminal_state="$(stty -g <&"$terminal_fd")"
    copy_auth_credentials "$run_dir"
    # An overseer's workspace is a shared notes folder, not a repository with git work: several
    # overseers (a group chat, for one) may run at once, so each locks only its own run.
    local lock_file="$repo_abs/.agentrun.lock"
    [ ! -f "$run_dir/overseer.json" ] || lock_file="$run_dir/live/.session.lock"
    # The lock lives where agents write (/workspace): never through a link they left there.
    if [ -L "$lock_file" ]; then
        printf 'ロックファイル %s がシンボリックリンクになっているので、起動しません（消してからやり直してください）\n' "$lock_file" >&2
        rc=1
    elif ! exec 200>>"$lock_file"; then
        rc=1
    elif ! flock -n 200; then
        printf 'このリポジトリ（%s）では既に agentrun が動いています。git の操作がぶつからないよう、起動しません。\n' "$repo_abs" >&2
        rc=1
    else
        printf '対話セッションを起動します: %s\n' "$launch_label"
        session_started=1
        agent_started=1
        # ロックを持つlauncher/監視processと、FDを継承しないsrunを分ける。
        "$@" <&0 &
        runner_pid=$!
        wait "$runner_pid" || rc=$?
        runner_pid=""
    fi
    _cleanup_interactive_session
    trap - EXIT HUP INT TERM
    printf 'agentrun: 後片付けが終わりました。対話セッション終了（exit=%s）。実行記録: %s\n' "$rc" "$run_dir" >&2
    return "$rc"
}

command_prepare() {
    local mode="$1"; shift
    ensure_default_secrets_file
    ensure_default_gh_env_file
    parse_run_args "$@"
    if [ -n "$TEMPLATE_MODE" ] && [ "$TEMPLATE_MODE" != "$mode" ]; then
        printf '警告: テンプレート %s は %s 用に保存したものですが、%s として起動します\n' "$TEMPLATE_NAME" "$TEMPLATE_MODE" "$mode" >&2
    fi
    backend_check_options "$mode" || return $?
    if [ "$mode" = "assist" ] && [ "$SUBMIT" -eq 0 ]; then
        [ -z "$PROMPT" ] || printf '警告: 対話の assist では PROMPT を使いません\n' >&2
        PROMPT=""
        [ -t 0 ] || { printf '対話の assist には端末が必要です。バッチで動かすときは --submit を付けてください\n' >&2; return 1; }
    else
        [ -n "$PROMPT" ] || { printf '作業の指示（PROMPT）を指定してください\n' >&2; exit 2; }
    fi
    local run_dir kind=none
    check_repo_and_goal || return $?
    bind_paths_ok "$PWD/.agent-runs" "$(cd "$REPO" && pwd)" || return $?
    [ -n "$TIME_LIMIT" ] || TIME_LIMIT="$(profile_time "$mode")"
    if [ "$mode" = "assist" ] && [ "$SUBMIT" -eq 0 ]; then kind=interactive
    elif [ "$SUBMIT" -eq 1 ]; then kind=batch; fi
    backend_prepare "$mode" "$kind" || return $?
    run_dir="$(allocate_run_dir "$mode" "$AGENT")" || return $?
    local launch="batch"
    if [ "$mode" = "assist" ] && [ "$SUBMIT" -eq 0 ]; then
        launch="interactive"
    fi
    write_plan "$mode" "$AGENT" "$REPO" "$GOAL" "$GPUS" "$TIME_LIMIT" "$PROMPT" "$run_dir" "$PARTITION" "$launch" || return $?
    report_run_dir "$run_dir" || return $?
    printf '起動の準備をしました: %s\n' "$run_dir"
    if [ "$mode" = "assist" ] && [ "$SUBMIT" -eq 0 ]; then
        local repo_abs
        repo_abs="$(cd "$REPO" && pwd)"
        backend_run_interactive "$run_dir" "$repo_abs" "$mode"
        return $?
    fi
    printf '投入用スクリプト: %s\n' "$run_dir/submit.sbatch"
    if [ "$SUBMIT" -eq 1 ]; then
        # A batch job that starts while the repository is in use ends at once (its lock is taken).
        if [ -z "${HOLD_JOB:-}" ] && repo_lock_busy "$(cd "$REPO" && pwd -P)"; then
            printf '警告: このリポジトリ（%s）では今 agentrun が動いています。ジョブが始まる時にまだ動いていると、ジョブは起動せずに終わります\n' "$REPO" >&2
        fi
        copy_auth_credentials "$run_dir"
        local submit_rc=0
        # The backend sets it when the job may be queued although a step of the submission failed.
        SUBMIT_MAY_HAVE_STARTED=0
        backend_submit "$run_dir" || submit_rc=$?
        if [ "$submit_rc" -ne 0 ]; then
            if [ "${SUBMIT_MAY_HAVE_STARTED:-0}" -eq 1 ]; then
                # The job needs its credentials when it starts; submitting again would run the task twice.
                printf 'ジョブは投入された可能性があります（投入のあとの手順が失敗したか、投入できたかを確かめられませんでした）。認証ファイルは残しました。\n' >&2
                printf 'もう一度起動する前に、squeue（確保ジョブなら agentrun hold status）でジョブを確かめてください。会話の回収は agentrun history --watch %s で始められます\n' "$run_dir" >&2
                return "$submit_rc"
            fi
            # Nothing will start this run, so nothing would remove the credentials staged for it.
            remove_auth_credentials "$run_dir"
            printf '投入できなかったので、この run に配置した認証ファイルを消しました。もう一度起動してください: %s\n' "$run_dir" >&2
            return "$submit_rc"
        fi
    else
        backend_prepared_note
    fi
}

command_smoke_test() {
    local agent="$DEFAULT_AGENT"
    local submit=0 partition="${AGENTRUN_SLURM_PARTITION:-}" time_limit="00:10:00" mem="4000M"
    while [ "$#" -gt 0 ]; do
        case "$1" in --agent|--partition|--time|--mem) need_value "$1" "$#" ;; esac
        case "$1" in
            --agent) require_supported_agent "$2" || return $?; agent="$2"; shift 2 ;;
            --partition) partition="$2"; shift 2 ;;
            --time) time_limit="$2"; shift 2 ;;
            --mem) mem="$2"; shift 2 ;;
            --submit) submit=1; shift ;;
            *) printf '知らないオプションです: %s\n' "$1" >&2; exit 2 ;;
        esac
    done
    resource_value_ok --mem "$mem" || exit 2
    resource_value_ok --time "$time_limit" || exit 2
    resource_value_ok --partition "$partition" || exit 2
    local id run_dir
    run_dir="$(allocate_run_dir smoke-test "$agent")" || return $?
    id="$(basename "$run_dir")"
    make_layout "$run_dir"
    cat > "$run_dir/live/status.json" <<EOF
{"status":"prepared","agent":"$agent","mode":"smoke-test","note":"$(backend_smoke_note)"}
EOF
    printf 'run_id: %s\nagent: %s\nmode: smoke-test\n' "$id" "$agent" > "$run_dir/capsule.yaml"
    printf 'Write {"smoke_test": true, "status": "passed"} to /runs/artifacts/metrics.json.\n' > "$run_dir/prompt.txt"
    printf 'mode: smoke-test\nagent: %s\n' "$agent" > "$run_dir/goal.yaml"
    backend_smoke_header "$run_dir" "$agent" "$partition" "$time_limit" "$mem" > "$run_dir/submit.sbatch"
    cat >> "$run_dir/submit.sbatch" <<EOF

set -euo pipefail
run_dir=$(printf '%q' "$run_dir")
_cleanup_home() {
    timeout --kill-after=2s 15s bash -c 'source "\$1"; _agentrun_cleanup_home "\$2"' bash $(printf '%q' "$ROOT_DIR/runtime/agentrun/process-cleanup.sh") "\$run_dir" || \
        printf '一時homeの削除を完了できませんでした: %s/home（exit=%s、詳細: live/home_cleanup.log）\n' "\$run_dir" "\$?" >&2
}
trap _cleanup_home EXIT
printf '%s\n' "\${SLURM_JOB_ID:-}" > "\$run_dir/live/slurm_job_id.txt"
printf '{"status":"running","agent":"%s","mode":"smoke-test","job_id":"%s"}\n' "$agent" "\${SLURM_JOB_ID:-}" > "\$run_dir/live/status.json"
date -Iseconds > "\$run_dir/live/heartbeat.txt"
printf 'Smoke test running on node %s\n' "\${SLURMD_NODENAME:-unknown}" > "\$run_dir/live/stdout.log"
: > "\$run_dir/live/stderr.log"
printf '{"event":"smoke-test","agent":"%s","status":"running","job_id":"%s"}\n' "$agent" "\${SLURM_JOB_ID:-}" > "\$run_dir/live/command_log.jsonl"
printf '{"event":"slurm-job","status":"running"}\n' > "\$run_dir/live/events.jsonl"
printf 'Smoke test completed on compute node.\n' > "\$run_dir/live/current_task.md"
: > "\$run_dir/artifacts/git_diff.patch"
printf '# Smoke Test Report\n\nPassed on Slurm job %s.\n' "\${SLURM_JOB_ID:-}" > "\$run_dir/artifacts/report.md"
printf 'verified capsule smoke test execution\n' > "\$run_dir/artifacts/run_title.txt"
printf '{"smoke_test":true,"status":"passed","agent":"%s","job_id":"%s"}\n' "$agent" "\${SLURM_JOB_ID:-}" > "\$run_dir/artifacts/metrics.json"
printf '{"status":"success","agent":"%s","mode":"smoke-test","job_id":"%s"}\n' "$agent" "\${SLURM_JOB_ID:-}" > "\$run_dir/live/status.json"
printf '0\n' > "\$run_dir/live/exit_code.txt"
EOF
    chmod +x "$run_dir/submit.sbatch"
    printf 'smoke-test の準備をしました: %s\n' "$run_dir"
    printf '投入用スクリプト: %s\n' "$run_dir/submit.sbatch"
    if [ "$submit" -eq 1 ]; then
        backend_smoke_submit "$run_dir"
    fi
}

command_init_goal() {
    local dest="goal.yaml"
    if [ -e "$dest" ]; then
        printf 'エラー: %s は既にあります\n' "$dest" >&2
        exit 2
    fi
    cp "$ROOT_DIR/templates/goal.yaml" "$dest"
    printf '%s を作りました\n' "$dest"
}

command_status() {
    cat "$PWD/.agent-runs/latest/live/status.json"
}

command_logs() {
    if [ "${1:-}" = "--follow" ]; then
        tail -f "$PWD/.agent-runs/latest/live/slurm.out"
    else
        cat "$PWD/.agent-runs/latest/live/slurm.out"
    fi
}

command_list_runs() {
    [ -d "$PWD/.agent-runs" ] || return 0
    find "$PWD/.agent-runs" -mindepth 1 -maxdepth 1 -type d ! -name '.*' -printf '%f\n' | sort
}

remember_review_environment() {
    local key
    for key in "${REVIEW_ENV_KEYS[@]}"; do
        [ -z "${!key+x}" ] || RESUME_ENV_INPUT["$key"]="${!key}"
    done
}

load_resume_settings() {
    local source="$1"; shift
    local temporary status=0
    temporary="$(mktemp)" || return $?
    # One call: the broker path, the number of saved arguments, the arguments, then the saved environment.
    local -a saved=() saved_args=() saved_env=()
    if settings_tool resume "$source" > "$temporary"; then
        mapfile -d '' -t saved < "$temporary"
    else status=$?; fi
    rm -f "$temporary"
    [ "$status" -eq 0 ] || return "$status"
    local broker_path="${saved[0]}" count="${saved[1]}"
    saved_args=("${saved[@]:2:count}")
    saved_env=("${saved[@]:2+count}")
    # The caller keeps this local so it remains available when generating the plan.
    DEFAULT_GH_ENV_FILE="${broker_path:-$_RESUME_DEFAULT_GH_ENV_FILE}"
    parse_run_args "${saved_args[@]}" "$@"
    if [ -n "$broker_path" ] && [ "$GH_BROKER_DISABLED" -eq 0 ] && [ -z "$GH_ENV_FILE" ]; then
        printf '保存された GitHub 仲介サービスの認証設定が使えません: %s（--no-gh-broker で無効化できます）\n' "$broker_path" >&2
        return 2
    fi
    local key value
    for key in "${REVIEW_ENV_KEYS[@]}"; do
        if [ -n "${RESUME_ENV_INPUT[$key]+x}" ]; then export "$key=${RESUME_ENV_INPUT[$key]}"
        else unset "$key"; fi
    done
    local index
    for ((index = 0; index + 1 < ${#saved_env[@]}; index += 2)); do
        key="${saved_env[index]}" value="${saved_env[index + 1]}"
        # Explicit environment overrides take precedence over saved reviewer settings.
        if [ -z "${RESUME_ENV_INPUT[$key]+x}" ]; then export "$key=$value"; fi
    done
}

resume_summary() {
    local source="$1" bind key
    printf '\n再開する設定\n  元の実行: %q\n  エージェント / モード: %s / %s\n  作業リポジトリ: %q\n' "$source" "$AGENT" "$mode" "$REPO" >&2
    backend_resume_resources "$mode"
    printf '  FUSE: %s\n  秘密情報ファイル: %s\n  GitHub 仲介: %s\n' "$([ "$ALLOW_FUSE" -eq 1 ] && printf 渡す || printf 渡さない)" "${SECRETS_FILE:-（渡さない）}" "${GH_ENV_FILE:-（使わない）}" >&2
    printf '  追加の bind mount:\n' >&2
    for bind in "${EXTRA_BINDS[@]+"${EXTRA_BINDS[@]}"}"; do printf '    %q\n' "$bind" >&2; done
    [ "${#EXTRA_BINDS[@]}" -ne 0 ] || printf '    なし\n' >&2
    printf '  目標ファイル: %q\n' "$GOAL" >&2
    if [ "${RESUME_FRESH_CONFIG:-0}" -eq 1 ]; then printf '  エージェント設定: 現在のリポジトリから生成\n' >&2
    else settings_tool describe "$source" >&2 || return $?; fi
    for key in "${REVIEW_ENV_KEYS[@]}"; do
        [ -z "${!key:-}" ] || printf '  %s=%q\n' "$key" "${!key}" >&2
    done
    backend_resume_note
}

# The resume settings go beyond what a fresh launch from this checkout would use: extra binds,
# FUSE, a repository other than the conversation's, a goal file other than the run's own, or
# secrets files other than the defaults.
# Usage: resume_settings_reach_out SESSION_REPO SOURCE_RUN
resume_settings_reach_out() {
    local session_repo="$1" source="${2:-}" default repo_real source_real runs_parent
    [ "${#EXTRA_BINDS[@]}" -eq 0 ] && [ "$ALLOW_FUSE" -ne 1 ] || return 0
    repo_real="$(cd "$REPO" 2>/dev/null && pwd -P)" || return 0
    [ "$repo_real" = "$(cd "$session_repo" 2>/dev/null && pwd -P)" ] || return 0
    if [ -n "$source" ]; then
        # session.json sits in the same run folder as launch.json, so the agent could have changed
        # both: the repository is also held against where the run folder lies, which no container
        # moves (the folder that holds .agent-runs).
        source_real="$(cd "$source" 2>/dev/null && pwd -P)" || return 0
        runs_parent="$(cd "$source_real/../.." 2>/dev/null && pwd -P)" || return 0
        [ "$repo_real" = "$runs_parent" ] || return 0
        # A goal file is copied into the new run, where the agent reads it: only the run's own one
        # stays inside (write_plan copies it without following links).
        if [ -n "${GOAL:-}" ]; then
            [ "$(basename "$GOAL")" = goal.yaml ] \
                && [ "$(cd "$(dirname "$GOAL")" 2>/dev/null && pwd -P)" = "$source_real" ] || return 0
        fi
    elif [ -n "${GOAL:-}" ]; then
        return 0
    fi
    if [ -n "${SECRETS_FILE:-}" ]; then
        default="$(cd "$(dirname "$DEFAULT_SECRETS_FILE")" 2>/dev/null && pwd -P)/$(basename "$DEFAULT_SECRETS_FILE")"
        [ "$SECRETS_FILE" = "$default" ] || return 0
    fi
    if [ -n "${GH_ENV_FILE:-}" ]; then
        default="$(cd "$(dirname "$_RESUME_DEFAULT_GH_ENV_FILE")" 2>/dev/null && pwd -P)/$(basename "$_RESUME_DEFAULT_GH_ENV_FILE")"
        [ "$GH_ENV_FILE" = "$default" ] || return 0
    fi
    return 1
}

command_resume() {
    local target="" list=0 preview=0 source fields run_dir mode status=0 host=0 host_id=""
    local RESUME_FRESH_CONFIG=0 DEFAULT_GH_ENV_FILE="$DEFAULT_GH_ENV_FILE"
    local _RESUME_DEFAULT_GH_ENV_FILE="$DEFAULT_GH_ENV_FILE"
    local -A RESUME_ENV_INPUT=()
    remember_review_environment
    local -a overrides=()
    while [ "$#" -gt 0 ]; do
        case "$1" in
            -h|--help) usage; return 0 ;;
            --list) list=1; shift ;;
            --preview) preview=1; shift ;;
            --fresh-config) RESUME_FRESH_CONFIG=1; shift ;;
            --host)
                host=1; shift
                if [ "$#" -gt 0 ] && [ "${1#-}" = "$1" ]; then host_id="$1"; shift; fi ;;
            --time|--mem|--cpus|--bind|--partition|--gpus|--repo|--goal|--secrets-file|--overlap)
                [ "$#" -ge 2 ] || { printf '%s には値が必要です\n' "$1" >&2; return 2; }
                overrides+=("$1" "$2"); shift 2 ;;
            --no-binds|--allow-fuse|--no-allow-fuse|--no-secrets|--no-gh-broker|--gh-broker|--no-hold)
                overrides+=("$1"); shift ;;
            --*) printf 'resume に知らないオプションです: %s\n' "$1" >&2; return 2 ;;
            *) [ -z "$target" ] || { printf '指定できる run は1件です\n' >&2; return 2; }
                target="$1"; shift ;;
        esac
    done
    if [ "$list" -eq 1 ]; then
        [ -z "$target" ] && [ "$preview" -eq 0 ] || { printf '--list は単独で指定してください\n' >&2; return 2; }
        session_tool list "$PWD/.agent-runs" || status=$?
        local host_lines
        host_lines="$(host_tool list "$PWD" 2>/dev/null)" || host_lines=""
        if [ -n "$host_lines" ]; then
            printf '\nホストで直接使った会話（agentrun resume --host ID で、ホストと同期したまま続けられます）:\n'
            printf '%s\n' "$host_lines" | awk -F '\t' '{printf "%s  %s  %s  %s\n", $1, $2, $3, $4}'
        fi
        return "$status"
    fi
    if [ "$host" -eq 1 ]; then
        [ -z "$target" ] || { printf -- '--host と run の指定は同時に使えません\n' >&2; return 2; }
        source="$(pick_host_conversation "$host_id")" || return $?
    elif [ -n "$target" ]; then source="$(session_tool resolve "$PWD/.agent-runs" "$target")" || return $?
    else source="$(session_tool pick "$PWD/.agent-runs")" || return $?; fi
    # A conversation linked to the host's own copy takes what the host added since (agentrun resume --host).
    if host_tool linked "$source" 2>/dev/null; then host_tool sync-in "$source" || return $?; fi
    if [ "$preview" -eq 1 ]; then session_tool preview "$source"; return $?; fi
    # An overseer conversation resumes as one (with its reader service), from wherever it is resumed.
    if overseer_tool is-overseer "$source"; then OVERSEER=1; fi
    fields="$(session_tool fields "$source")" || return $?
    local -a values
    mapfile -t values <<< "$fields"
    mode="${values[2]}"
    case "$mode" in review|multi-review) printf 'review / multi-review モードは廃止したので、この run は再開できません\n' >&2; return 2 ;; esac
    is_profile "$mode" || { printf '保存された profile が不正です\n' >&2; return 2; }
    [ -t 0 ] || { printf 'resume には端末が必要です。会話の確認は --preview を使ってください\n' >&2; return 2; }
    load_resume_settings "$source" "${overrides[@]}" || return $?
    AGENT="${values[0]}"
    [ -d "$REPO" ] || { printf '再開先の repo がありません: %s\n' "$REPO" >&2; return 2; }
    [ -n "$TIME_LIMIT" ] || TIME_LIMIT="$(profile_time "$mode")"
    backend_check_options assist || return $?
    backend_prepare "$mode" interactive || return $?
    resume_summary "$source" || return $?
    # launch.json is in the run folder, which its container could write: settings that reach out of
    # the defaults (binds, another repository, other secrets) are asked about unless this launcher
    # recorded the file as it saved it, even when the caller (wizard, hold resume) confirmed already.
    # A run without launch.json (an early version's) is read from its apptainer_exec.sh, which its
    # container could write as well.
    local confirm_anyway=0
    if ! launch_digest_known "$source" && resume_settings_reach_out "${values[1]}" "$source"; then
        confirm_anyway=1
        printf '\n警告: この run の起動設定（launch.json、無ければ apptainer_exec.sh）は、agentrun が保存したときのままだと確かめられません（以前の版で作った run か、保存のあとで書き換えられたものです）。\n上の作業リポジトリ・目標ファイル・bind mount・秘密情報ファイルを確かめてから答えてください。\n' >&2
    fi
    if [ "${_AGENTRUN_RESUME_CONFIRMED:-0}" -ne 1 ] || [ "$confirm_anyway" -eq 1 ]; then
        # Confirmation precedes run allocation, auth staging, and all scheduler calls.
        WIZARD_UI=plain wizard_confirm 'この設定を引き継いで再開しますか？' 0 || status=$?
        case "$status" in
            0) ;;
            1) printf '再開を中止しました。新しい実行は作成していません。\n'; return 0 ;;
            *) return "$status" ;;
        esac
    fi
    run_dir="$(mktemp -d "$(dirname "$source")/$(run_id "resume-$mode" "$AGENT")_XXXXXX")" || return $?
    local RESUME_SOURCE="$source"
    write_plan "$mode" "$AGENT" "$REPO" "$GOAL" "$GPUS" "$TIME_LIMIT" "" "$run_dir" "$PARTITION" interactive || return $?
    report_run_dir "$run_dir" || return $?
    # A resumed CLI gets no start prompt, so no Stop hook marks it idle: it starts idle, and the
    # terminal relay (and an inbox message's reply check) may count from now.
    printf '%s\n' "$(date +%s)" > "$run_dir/live/.agent_stopped_at"
    printf 'resume: %s → %s\n' "$(basename "$source")" "$(basename "$run_dir")"
    backend_run_interactive "$run_dir" "$REPO" "$mode"
}

command_open_run() {
    local target="${1:-$PWD/.agent-runs/latest}"
    if [ -L "$target" ]; then
        readlink -f "$target"
    else
        printf '%s\n' "$target"
    fi
}

command_verify_run() {
    local run_dir=""
    if [ "${1:-}" = "--run-id" ]; then
        need_value "$1" "$#"
        run_dir="$PWD/.agent-runs/$2"
    else
        run_dir="${1:-$PWD/.agent-runs/latest}"
    fi
    [ -L "$run_dir" ] && run_dir="$(readlink -f "$run_dir")"
    local failed=0
    if [ ! -d "$run_dir" ]; then
        printf '[FAIL] run directory: %s（見つかりません）\n' "$run_dir"
        return 1
    fi
    printf '[OK] run directory: %s\n' "$run_dir"
    for path in capsule.yaml prompt.txt goal.yaml; do
        check_line "$path" test -e "$run_dir/$path" || failed=1
    done
    for path in artifacts/report.md artifacts/run_title.txt; do
        check_line "nonempty:$path" test -s "$run_dir/$path" || failed=1
    done
    local mode
    mode="$(sed -n 's/^mode:[[:space:]]*//p' "$run_dir/capsule.yaml" 2>/dev/null | sed -n '1p')"
    if [ -n "$mode" ] && profile_required_outputs "$mode" >/dev/null 2>&1; then
        while IFS= read -r path; do
            [ -n "$path" ] || continue
            check_line "profile_required:$path" test -e "$run_dir/$path" || failed=1
        done < <(profile_required_outputs "$mode")
    else
        printf '[FAIL] profile_required:unknown-mode:%s\n' "${mode:-missing}"
        failed=1
    fi
    if command -v jq >/dev/null 2>&1; then
        for json_file in live/status.json artifacts/metrics.json; do
            # A missing file fails too: jq cannot read it.
            check_line "json:$json_file" json_ok "$run_dir/$json_file" || failed=1
        done
        for json_file in live/command_log.jsonl live/events.jsonl; do
            [ ! -e "$run_dir/$json_file" ] || check_line "jsonl:$json_file" jsonl_ok "$run_dir/$json_file" || failed=1
        done
        if [ -e "$run_dir/live/status.json" ]; then
            local final_status
            final_status="$(jq -r '.status // empty' "$run_dir/live/status.json" 2>/dev/null || true)"
            case "$final_status" in
                success|failed|cancelled|timeout)
                    printf '[OK] final_status:%s\n' "$final_status"
                    ;;
                *)
                    printf '[FAIL] final_status:%s\n' "${final_status:-missing}"
                    failed=1
                    ;;
            esac
        fi
    else
        printf '[FAIL] jq:not-found - jq がないので JSON / JSONL を検証できません\n'
        failed=1
    fi
    if [ -e "$run_dir/live/exit_code.txt" ]; then
        printf '[OK] exit_code\n'
    else
        printf '[FAIL] exit_code がありません\n'
        failed=1
    fi
    if [ -e "$run_dir/live/slurm_job_id.txt" ]; then
        printf '[OK] slurm_job_id\n'
    else
        printf '[FAIL] slurm_job_id がありません\n'
        failed=1
    fi
    return "$failed"
}
