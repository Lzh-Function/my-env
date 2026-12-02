# agentrun core: Basics: usage, agents and profiles, run folders and their layout, credentials staged into a run.
# Sourced by runtime/agentrun/agentrun; the backend's functions (backend_*) are already defined.

usage() {
    cat <<'USAGE'
Usage:
  agentrun agents
  agentrun sync-claude
  agentrun sync-codex
  agentrun sync-antigravity
  agentrun validate
  agentrun doctor [--agent NAME|--all]
  agentrun dry-run MODE [options] PROMPT
  agentrun assist [options] [PROMPT]        # interactive PTY session via srun --pty; PROMPT ignored if given
  agentrun assist --submit [options] PROMPT # batch via sbatch (non-interactive)
  agentrun assist --overlap JOBID [options]  # interactive, inside a running Slurm job of yours
  agentrun hold start [--partition P] [--time T]  # hold the node: an idle job that takes the partition's whole node
  agentrun hold status | stop [JOBID] [--yes]    # the hold job and the sessions in it; stop releases the node
  agentrun hold cancel RUN_ID|RUN_DIR             # stop one session in the hold job (others keep running)
  agentrun hold resume [--from JOBID|DIR] [--yes] [--no-attach]
                                                  # after a hold job ended: a new one like it, and its cut-off
                                                  # interactive sessions resumed with their settings, one tmux window each
  agentrun experiment|campaign [options] PROMPT  # prepare, or batch with --submit
  agentrun resume [RUN_ID|RUN_DIR] [run options] [--no-binds] [--fresh-config] [--overlap JOBID]
  agentrun resume --host [ID] [run options]   # continue a conversation had with claude/codex/agy directly in this repo, kept in step with it
  agentrun resume --list
  agentrun resume RUN_ID --preview
  agentrun history [RUN_ID|RUN_DIR] [--watch]  # export now, or recover a host-side batch collector
  agentrun history list [--agent A] [--repo TEXT] [--limit N]   # archived conversations, newest first
  agentrun history search WORD... [--agent A] [--repo TEXT] [--limit N]
  agentrun history export-md DIR [--agent A] [--repo TEXT]  # one note per conversation, e.g. for Obsidian
  agentrun history export-md DIR --live  # save running sessions first, then write their notes too
  agentrun history schedule [DIR [--at 04:00] | --off]  # run export-md DIR --live every day from crontab (Tokyo time)
  agentrun history rename RUN_ID NEW NAME | RUN_ID --clear  # name a conversation (ID from history list)
  agentrun history host [set NAME | unset]  # machine name for exported notes (host, host/NAME tag)
  agentrun reviews [RUN_ID|RUN_DIR] [NO] [--follow] [--reviewer NAME]  # read cross-review dialogues
  agentrun extension list | add FOLDER | remove NAME  # tools outside agentrun that new sessions use (agentrun-extension.json)
  agentrun NAME ...                                   # a command a registered extension adds (e.g. agentrun group)
  agentrun shared [set DIR | unset | scan | add FOLDER]  # folder parent and compute nodes see at one path (project list, overseer)
  agentrun overseer [--agent A] [run options]  # interactive session that reads the sessions of every project
  agentrun overseer resume [RUN_ID] [run options]  # continue an earlier overseer conversation
  agentrun wizard [options] [PROMPT]         # menus for launching and for every other feature; options skip to launching
  agentrun template list|show NAME|delete NAME [--yes]
  agentrun template save NAME [--mode MODE] [--force] [run options]   # save run options under a name
  agentrun template save NAME --from RUN_ID|RUN_DIR [--force]        # copy a running or finished run's settings
  agentrun skill-install SOURCE_DIR|GIT_URL [SKILL_NAME...] [--force]
  agentrun smoke-test [--agent NAME]
  agentrun init-goal
  agentrun ps [--scan DIR]                 # running agentrun sessions by Slurm job, with overlaps
  agentrun send RUN... "TEXT" | --all | --project NAME  # message a running session (--list, --status, --wait SECONDS)
  agentrun status
  agentrun logs [--follow]
  agentrun tail
  agentrun list-runs
  agentrun open-run [RUN_DIR]
  agentrun verify-run [RUN_DIR|--run-id RUN_ID]
  agentrun auth login --agent NAME|--all [--run RUN]
  agentrun auth import --agent NAME|--all [--run RUN]  # also updates running sessions
  agentrun auth status [--agent NAME]
  agentrun auth reset --agent NAME

Options:
  --agent NAME        codex, claude or antigravity (default: claude)
  --repo PATH         repository path, default: .
  --goal PATH         goal.yaml path
  --gpus N            GPU count, default: 0
  --mem SIZE          memory (e.g. 16000M), default comes from the selected profile
  --cpus N            CPU core count, default comes from the selected profile
  --time HH:MM:SS     walltime, default comes from the selected profile
  --partition NAME    Slurm partition, default: AGENTRUN_SLURM_PARTITION or cluster default
  --template NAME     start from a saved template (agent, repo, binds, resources, ...);
                      options given after it override the template
  --overlap JOBID     start this capsule as an extra step of your running Slurm job
                      (srun --jobid --overlap); shares its CPUs, memory, GPUs and time
                      limit, while repo, binds and other settings stay separate.
                      Interactive assist and resume; with --submit only a hold job
                      While a hold job (agentrun hold start) exists, interactive sessions
                      and --submit runs go into it by default
  --no-hold           start a separate Slurm job even when a hold job exists
  --bind SRC:DST[:OPTIONS]  extra bind mount (repeatable); OPTIONS: ro|rw
  --no-binds          clear inherited extra bind mounts
  --fresh-config      resume using repository CLI settings instead of saved preferences
  --allow-fuse        bind /dev/fuse into the capsule so nested apptainer/FUSE
                      mounts work (default off; AGENTRUN_ALLOW_FUSE=1 to opt in globally)
  --no-allow-fuse     force /dev/fuse off even if AGENTRUN_ALLOW_FUSE=1
  --secrets-file PATH pass KEY=VALUE lines from PATH into the capsule as environment
                      variables (default: secrets/.env if present; AGENTRUN_SECRETS_FILE)
  --no-secrets        do not pass any secrets file
  --no-gh-broker      do not start the GitHub CLI broker even if secrets/gh.env sets GH_TOKEN
  --gh-broker         enable the GitHub CLI broker when credentials are configured
  --show-mounts       print mount plan in dry-run
  --submit            submit prepared run with sbatch
USAGE
}

is_profile() {
    case " $PROFILES " in
        *" $1 "*) return 0 ;;
        *) return 1 ;;
    esac
}

is_supported_agent() {
    local candidate
    for candidate in "${SUPPORTED_AGENTS[@]}"; do
        [ "$1" != "$candidate" ] || return 0
    done
    return 1
}

require_supported_agent() {
    is_supported_agent "$1" || {
        printf '知らないエージェントです: %s（使えるのは codex、claude、antigravity）\n' "$1" >&2
        return 2
    }
}

# The command each agent's CLI is installed as.
agent_cli() {
    case "$1" in
        antigravity) printf 'agy\n' ;;
        *) printf '%s\n' "$1" ;;
    esac
}

# --- wizard UI backend: gum -> whiptail/dialog -> plain read/select ---

detect_wizard_ui() {
    [ -n "${WIZARD_UI:-}" ] && return 0
    if command -v gum >/dev/null 2>&1; then
        WIZARD_UI="gum"
        return 0
    fi
    printf 'gum がないので whiptail で表示します\n' >&2
    if command -v whiptail >/dev/null 2>&1; then
        WIZARD_UI="whiptail"
        DIALOG_BIN="whiptail"
        return 0
    fi
    printf 'whiptail がないので dialog で表示します\n' >&2
    if command -v dialog >/dev/null 2>&1; then
        WIZARD_UI="dialog"
        DIALOG_BIN="dialog"
        return 0
    fi
    printf 'dialog がないので文字だけの画面で表示します\n' >&2
    WIZARD_UI="plain"
}

source "$ROOT_DIR/runtime/agentrun/wizard.sh"
source "$ROOT_DIR/runtime/agentrun/wizard_tools.sh"

agent_command() {
    local agent="$1" mode="${2:-}" launch="${3:-batch}"
    case "$agent" in
        claude)
            if [ "$mode" = "assist" ] && [ "$launch" = "interactive" ]; then
                printf 'cd /workspace && claude --dangerously-skip-permissions "$(cat /runs/prompt.txt)"\n'
            else
                printf 'cd /workspace && claude --print --dangerously-skip-permissions "$(cat /runs/prompt.txt)"\n'
            fi
            ;;
        codex)
            if [ "$mode" = "assist" ] && [ "$launch" = "interactive" ]; then
                printf '%s\n' 'cd /workspace && codex --dangerously-bypass-approvals-and-sandbox --dangerously-bypass-hook-trust --cd /workspace -c '\''sqlite_home="/home/sandbox/.codex/sqlite"'\'' "$(cat /runs/prompt.txt)"'
            else
                printf '%s\n' 'cd /workspace && codex exec --dangerously-bypass-approvals-and-sandbox --dangerously-bypass-hook-trust --skip-git-repo-check --cd /workspace -c '\''sqlite_home="/home/sandbox/.codex/sqlite"'\'' "$(cat /runs/prompt.txt)"'
            fi
            ;;
        antigravity)
            # The prompt follows its flag directly; agy reads hooks, MCP servers, skills and
            # rules from ~/.gemini and its settings from ~/.gemini/antigravity-cli/settings.json.
            if [ "$mode" = "assist" ] && [ "$launch" = "interactive" ]; then
                printf 'cd /workspace && agy --dangerously-skip-permissions -i "$(cat /runs/prompt.txt)"\n'
            else
                printf 'cd /workspace && agy --dangerously-skip-permissions --print-timeout 0 --print "$(cat /runs/prompt.txt)"\n'
            fi
            ;;
        *) printf 'unknown agent: %s\n' "$agent" >&2; return 2 ;;
    esac
}

profile_cpus() {
    case "$1" in
        experiment|campaign) printf '8\n' ;;
        *) printf '4\n' ;;
    esac
}

profile_mem() {
    case "$1" in
        experiment|campaign) printf '64000M\n' ;;
        *) printf '32000M\n' ;;
    esac
}

profile_time() {
    case "$1" in
        experiment) printf '08:00:00\n' ;;
        campaign) printf '08:00:00\n' ;;
        *) printf '01:00:00\n' ;;
    esac
}

profile_required_outputs() {
    case "$1" in
        assist|experiment|campaign|smoke-test) ;;
        *) return 1 ;;
    esac
    printf '%s\n' \
        live/status.json \
        live/heartbeat.txt \
        live/stdout.log \
        live/stderr.log \
        live/command_log.jsonl \
        live/events.jsonl \
        live/current_task.md \
        artifacts/report.md \
        artifacts/git_diff.patch \
        artifacts/metrics.json \
        artifacts/run_title.txt
    case "$1" in
        experiment)
            printf '%s\n' artifacts/proposed_next.yaml ;;
        campaign)
            printf '%s\n' artifacts/proposed_next.yaml artifacts/proposed_train.sbatch ;;
    esac
}




run_id() {
    date +"%Y%m%d_%H%M%S_$1_$2"
}

allocate_run_dir() {
    local path="$PWD/.agent-runs/$(run_id "$1" "$2")"
    mkdir -p "$PWD/.agent-runs" || return $?
    record_runs_folder "$PWD/.agent-runs"
    # mkdir is atomic: concurrent or same-second launches must never reuse home/logs.
    if mkdir "$path" 2>/dev/null; then
        printf '%s\n' "$path"
    else
        mktemp -d "${path}_XXXXXX"
    fi
}

make_layout() {
    local run_dir="$1"
    # Called inside write_plan, where set -e does not apply.
    mkdir -p \
        "$run_dir/live" \
        "$run_dir/artifacts" \
        "$run_dir/reviews" \
        "$run_dir/workspace" \
        "$run_dir/scratch" \
        "$run_dir/cache" \
        "$run_dir/home/.claude" \
        "$run_dir/home/.codex" \
        "$run_dir/home/.codex/skills" \
        "$run_dir/home/.gemini/antigravity-cli" \
        "$run_dir/home/.gemini/config" \
        "$run_dir/home/.agents" || return $?
    : > "$run_dir/live/stdout.log" || return $?
    : > "$run_dir/live/stderr.log"
    : > "$run_dir/live/command_log.jsonl"
    : > "$run_dir/live/events.jsonl"
    : > "$run_dir/live/slurm.out"
    : > "$run_dir/live/slurm.err"
    : > "$run_dir/live/exit_code.txt"
    : > "$run_dir/live/slurm_job_id.txt"
    printf 'initialized\n' > "$run_dir/live/current_task.md"
    printf '{}\n' > "$run_dir/live/status.json"
    date -Iseconds > "$run_dir/live/heartbeat.txt"
    : > "$run_dir/artifacts/git_diff.patch"
    printf '{}\n' > "$run_dir/artifacts/metrics.json"
    : > "$run_dir/artifacts/environment.txt"
    : > "$run_dir/artifacts/container.txt"
    : > "$run_dir/artifacts/data_manifest.txt"
    : > "$run_dir/artifacts/proposed_next.yaml"
    : > "$run_dir/artifacts/proposed_train.sbatch"
    : > "$run_dir/artifacts/run_title.txt"
    ln -sfn "$(basename "$run_dir")" "$(dirname "$run_dir")/latest"
}

auth_store_root() {
    printf '%s/.agentrun/auth' "$HOME"
}

stage_auth_file() {
    local store_root="$1" agent="$2" rel="$3" run_dir="$4"
    local store_src="$store_root/$agent/$rel"
    local host_src="$HOME/$rel"
    local dst="$run_dir/home/$rel"
    if [ -f "$store_src" ]; then
        mkdir -p "$(dirname "$dst")"
        cp "$store_src" "$dst"
    elif [ -f "$host_src" ]; then
        mkdir -p "$(dirname "$dst")"
        cp "$host_src" "$dst"
    fi
}

# The credentials a run's home receives: AGENT:RELATIVE_PATH.
AUTH_FILES=(claude:.claude/.credentials.json claude:.claude.json codex:.codex/auth.json
    antigravity:.gemini/antigravity-cli/antigravity-oauth-token antigravity:.gemini/antigravity-cli/installation_id)

copy_auth_credentials() {
    local run_dir="$1"
    local store_root item
    store_root="$(auth_store_root)"
    # Both providers may be used, but missing peer auth must not prevent work.
    for item in "${AUTH_FILES[@]}"; do
        stage_auth_file "$store_root" "${item%%:*}" "${item#*:}" "$run_dir"
    done
    # Later logins and imports update running sessions found through this registry.
    python3 "$ROOT_DIR/runtime/agentrun/auth_sync.py" register --store "$store_root" "$run_dir" 2>/dev/null || \
        printf '認証の更新先として run を登録できませんでした: %s\n' "$run_dir" >&2
}

# A run that never started (the submission failed) keeps no copy of the credentials.
remove_auth_credentials() {
    local run_dir="$1" item
    for item in "${AUTH_FILES[@]}"; do
        rm -f -- "$run_dir/home/${item#*:}"
    done
}

auth_sync_running() {
    # Usage: auth_sync_running AGENT... ; AUTH_SYNC_RUNS adds explicit run directories.
    local -a args=(sync --store "$(auth_store_root)" --scan "$PWD")
    local agent run
    for agent in "$@"; do args+=(--agent "$agent"); done
    for run in "${AUTH_SYNC_RUNS[@]+"${AUTH_SYNC_RUNS[@]}"}"; do args+=(--run "$run"); done
    printf '\n[auth sync] 実行中のセッションの認証を更新します\n'
    python3 "$ROOT_DIR/runtime/agentrun/auth_sync.py" "${args[@]}"
}

# The SHA-256 of a file, as hex.
file_sha256() {
    local sum
    sum="$(sha256sum < "$1")" || return $?
    printf '%s\n' "${sum%% *}"
}

# A launch.json written by this launcher (write_plan) is recorded by digest under ~/.agentrun, which
# no container sees; a resume can then tell it from one changed afterwards in the run folder.
launch_digest_store() {
    printf '%s/.agentrun/launch-digests' "$HOME"
}

record_launch_digest() {
    local run_dir="$1" sum store
    [ -f "$run_dir/launch.json" ] || return 0
    store="$(launch_digest_store)"
    if ! sum="$(file_sha256 "$run_dir/launch.json")" || ! mkdir -p "$(dirname "$store")" \
        || ! (umask 077 && printf '%s\n' "$sum" >> "$store"); then
        printf '警告: 起動設定の記録（%s）に書けませんでした。この run を再開するときは確認を求めます\n' "$store" >&2
    fi
    return 0
}

launch_digest_known() {
    local run_dir="$1" sum store
    store="$(launch_digest_store)"
    [ -f "$store" ] && [ -f "$run_dir/launch.json" ] && [ ! -L "$run_dir/launch.json" ] || return 1
    sum="$(file_sha256 "$run_dir/launch.json")" || return 1
    grep -qxF -- "$sum" "$store"
}

# An option's value: "$2" exists (set -u would stop the launcher with bash's own message).
# Usage: need_value OPTION "$#"
need_value() {
    [ "$2" -ge 2 ] || { printf '%s には値が必要です\n' "$1" >&2; exit 2; }
}

# --mem, --time and --partition become #SBATCH lines of submit.sbatch and srun options: a value
# with a newline would put a shell line in the script, so they take Slurm's forms only.
# Usage: resource_value_ok OPTION VALUE (an empty value means the default).
resource_value_ok() {
    local option="$1" value="$2"
    [ -n "$value" ] || return 0
    case "$option" in
        --mem)
            [[ "$value" =~ ^[0-9]+([KMGTkmgt][Bb]?)?$ ]] && return 0
            printf -- '--mem は数と単位（K・M・G・T）で指定してください（例: 32000M、64G）: %q\n' "$value" >&2 ;;
        --time)
            [[ "$value" =~ ^([0-9]+-)?[0-9]+(:[0-9]+){0,2}$ || "$value" =~ ^(UNLIMITED|INFINITE|unlimited|infinite)$ ]] && return 0
            printf -- '--time は Slurm の時間の形で指定してください（例: 01:00:00、90、1-12:00:00）: %q\n' "$value" >&2 ;;
        --partition)
            [[ "$value" =~ ^[A-Za-z0-9_.,-]+$ ]] && return 0
            printf -- '--partition に使えない文字があります（英数字と「_ . , -」だけです）: %q\n' "$value" >&2 ;;
    esac
    return 2
}

# Every runs folder (.agent-runs) the launcher has used, by physical path, under ~/.agentrun where
# no container sees: a launch hides those inside its repository from /workspace (hidden_runs_lines),
# wherever in the repository they were started from.
runs_folders_store() {
    printf '%s/.agentrun/runs-folders' "$HOME"
}

record_runs_folder() {
    local folder store
    folder="$(cd "$1" 2>/dev/null && pwd -P)" || return 0
    case "$folder" in *$'\n'*|*,*|*:*) return 0 ;; esac
    store="$(runs_folders_store)"
    [ -f "$store" ] && grep -qxF -- "$folder" "$store" && return 0
    if ! mkdir -p "$(dirname "$store")" || ! (umask 077 && printf '%s\n' "$folder" >> "$store"); then
        printf '警告: run の置き場所の一覧（%s）に書けませんでした\n' "$store" >&2
    fi
    return 0
}
