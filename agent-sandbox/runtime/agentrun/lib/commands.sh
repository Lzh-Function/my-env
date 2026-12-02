# agentrun core: Credentials (agentrun auth) and agentrun stop.
# Sourced by runtime/agentrun/agentrun; the backend's functions (backend_*) are already defined.

_auth_import_file() {
    local host_path="$1" store_path="$2"
    if [ ! -f "$host_path" ]; then
        printf '[SKIP] %s - ホストにありません\n' "$host_path"
        return 0
    fi
    # Called through "|| failed+=(...)", where set -e does not apply: each step checks itself.
    if ! mkdir -p "$(dirname "$store_path")" || ! cp "$host_path" "$store_path" || ! chmod 600 "$store_path"; then
        printf '[FAIL] %s を %s に取り込めませんでした\n' "$host_path" "$store_path" >&2
        return 1
    fi
    printf '[IMPORTED] %s -> %s\n' "$host_path" "$store_path"
}

_auth_login_agent() {
    local agent="$1"
    local cmd
    case "$agent" in
        claude)
            cmd="claude auth login"
            ;;
        codex)
            # The host is usually remote, so the browser callback on localhost is unreachable.
            cmd="codex login --device-auth"
            ;;
        antigravity)
            # agy has no login subcommand: sign in from its first screen, then /exit.
            printf 'agy が起動したらサインインし、終わったら /exit で戻ってください。\n'
            cmd="agy"
            ;;
        *)
            printf '[FAIL] 知らないエージェントです: %s\n' "$agent" >&2
            return 1
            ;;
    esac
    printf '\n[auth login] %s\n' "$agent"
    local cli
    cli="$(printf '%s' "$cmd" | awk '{print $1}')"
    if ! command -v "$cli" >/dev/null 2>&1; then
        printf '[FAIL] ホストに CLI がありません: %s\n' "$cli" >&2
        return 1
    fi
    if ! eval "$cmd"; then
        printf '[FAIL] %s のログインが完了しませんでした（%s が失敗しました）。取り込みはしていません\n' "$agent" "$cmd" >&2
        return 1
    fi
    printf '\n[auth import] 保管場所に取り込みます\n'
    _auth_import_agent "$agent"
}

_auth_import_agent() {
    local agent="$1"
    local store_root rc=0
    store_root="$(auth_store_root)/$agent"
    case "$agent" in
        claude)
            _auth_import_file "$HOME/.claude/.credentials.json" "$store_root/.claude/.credentials.json" || rc=1
            _auth_import_file "$HOME/.claude.json" "$store_root/.claude.json" || rc=1
            ;;
        codex)
            _auth_import_file "$HOME/.codex/auth.json" "$store_root/.codex/auth.json" || rc=1
            ;;
        antigravity)
            _auth_import_file "$HOME/.gemini/antigravity-cli/antigravity-oauth-token" \
                "$store_root/.gemini/antigravity-cli/antigravity-oauth-token" || rc=1
            _auth_import_file "$HOME/.gemini/antigravity-cli/installation_id" \
                "$store_root/.gemini/antigravity-cli/installation_id" || rc=1
            ;;
        *)
            printf '[FAIL] 知らないエージェントです: %s\n' "$agent" >&2
            return 1
            ;;
    esac
    return "$rc"
}

_auth_status_agent() {
    local agent="$1"
    local store_root
    store_root="$(auth_store_root)/$agent"
    _show_status() {
        local rel="$1"
        local store_f="$store_root/$rel" host_f="$HOME/$rel"
        local s h
        [ -f "$store_f" ] && s="present" || s="missing"
        [ -f "$host_f" ]  && h="present" || h="missing"
        printf '  %-50s  store:%-8s  host:%s\n' "$rel" "$s" "$h"
    }
    printf '%s:\n' "$agent"
    case "$agent" in
        claude)
            _show_status ".claude/.credentials.json"
            _show_status ".claude.json"
            ;;
        codex)
            _show_status ".codex/auth.json"
            ;;
        antigravity)
            _show_status ".gemini/antigravity-cli/antigravity-oauth-token"
            ;;
    esac
    unset -f _show_status
}

command_auth() {
    local subcmd="${1:-}"
    [ -n "$subcmd" ] || { printf '使い方: agentrun auth login|import|status|reset\n' >&2; exit 2; }
    shift || true
    case "$subcmd" in
        login|import)
            local agent_arg="" do_all=0 a
            AUTH_SYNC_RUNS=()
            while [ "$#" -gt 0 ]; do
                case "$1" in
                    --agent) need_value "$1" "$#"; require_supported_agent "$2" || return $?; agent_arg="$2"; shift 2 ;;
                    --all) do_all=1; shift ;;
                    --run) [ -n "${2:-}" ] || { printf -- '--run requires a run directory\n' >&2; exit 2; }
                        AUTH_SYNC_RUNS+=("$2"); shift 2 ;;
                    *) printf '知らないオプションです: %s\n' "$1" >&2; exit 2 ;;
                esac
            done
            if [ "$do_all" -eq 1 ]; then
                # One agent failing (its CLI missing, a login given up) leaves the others to do.
                local failed=() sync_rc=0
                for a in "${SUPPORTED_AGENTS[@]}"; do "_auth_${subcmd}_agent" "$a" || failed+=("$a"); done
                auth_sync_running "${SUPPORTED_AGENTS[@]}" || sync_rc=$?
                if [ "${#failed[@]}" -gt 0 ]; then
                    printf '\n[FAIL] 次のエージェントは %s できませんでした: %s\n' "$subcmd" "${failed[*]}" >&2
                    return 1
                fi
                return "$sync_rc"
            elif [ -n "$agent_arg" ]; then
                "_auth_${subcmd}_agent" "$agent_arg" && auth_sync_running "$agent_arg"
            else
                printf '使い方: agentrun auth %s --agent NAME|--all [--run RUN]\n' "$subcmd" >&2; exit 2
            fi
            ;;
        status)
            local agent_arg=""
            while [ "$#" -gt 0 ]; do
                case "$1" in
                    --agent) need_value "$1" "$#"; require_supported_agent "$2" || return $?; agent_arg="$2"; shift 2 ;;
                    *) printf '知らないオプションです: %s\n' "$1" >&2; exit 2 ;;
                esac
            done
            if [ -n "$agent_arg" ]; then
                _auth_status_agent "$agent_arg"
            else
                for a in "${SUPPORTED_AGENTS[@]}"; do _auth_status_agent "$a"; done
            fi
            ;;
        reset)
            local agent_arg=""
            while [ "$#" -gt 0 ]; do
                case "$1" in
                    --agent) need_value "$1" "$#"; require_supported_agent "$2" || return $?; agent_arg="$2"; shift 2 ;;
                    *) printf '知らないオプションです: %s\n' "$1" >&2; exit 2 ;;
                esac
            done
            [ -n "$agent_arg" ] || { printf '使い方: agentrun auth reset --agent NAME\n' >&2; exit 2; }
            local store_dir
            store_dir="$(auth_store_root)/$agent_arg"
            if [ -d "$store_dir" ]; then
                rm -rf "$store_dir"
                printf '[OK] 保存した認証を削除しました: %s\n' "$store_dir"
            else
                printf '[OK] 保存した認証はありません（削除するものはありません）: %s\n' "$store_dir"
            fi
            ;;
        *)
            printf 'auth に知らないサブコマンドです: %s\n' "$subcmd" >&2; exit 2
            ;;
    esac
}

# agentrun stop RUN: stop one running session, on either backend.
command_stop() {
    case "${1:-}" in
        -h|--help|"") printf '使い方: agentrun stop RUN_ID|RUN_DIR（動いているセッションを 1 つ止める）\n'; [ -n "${1:-}" ]; return $? ;;
    esac
    [ "$#" -eq 1 ] || { printf 'stop には止める run を 1 つ指定してください（RUN_ID か run ディレクトリ）\n' >&2; return 2; }
    local run="$1"
    [ -d "$run" ] || run="$(session_tool resolve "$PWD/.agent-runs" "$1")" || return $?
    # A run started by the local backend is stopped on this machine, whatever the current backend is.
    if [ -f "$run/live/local_job.json" ]; then
        python3 "$ROOT_DIR/runtime/backends/local/local_session.py" stop "$run"
    else
        backend_stop "$run"
    fi
}
