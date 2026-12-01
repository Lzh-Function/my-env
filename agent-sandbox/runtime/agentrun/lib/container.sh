# agentrun core: The container: its configuration, mounts, start prompt, secrets, the GitHub broker, the overseer's service, templates, history and reviews commands, the apptainer command and the run plan (write_plan).
# Sourced by runtime/agentrun/agentrun; the backend's functions (backend_*) are already defined.

generate_container_config() {
    local run_dir="$1" agent="$2" mode="$3"
    local config_dir="$run_dir/container_config"
    mkdir -p "$config_dir"
    if [ "$agent" = "claude" ] || [ "$agent" = "antigravity" ]; then
        # Both keep JSON settings with allow/deny/ask permission lists.
        local base="$ROOT_DIR/agents/$agent/settings.json"
        local overlay=""
        if [ "$mode" = "assist" ] && [ -f "$ROOT_DIR/agents/$agent/settings.assist.json" ]; then
            overlay="$ROOT_DIR/agents/$agent/settings.assist.json"
        elif [ "$mode" = "experiment" ] && [ -f "$ROOT_DIR/agents/$agent/settings.experiment.json" ]; then
            overlay="$ROOT_DIR/agents/$agent/settings.experiment.json"
        fi
        if [ -n "$overlay" ] && command -v jq >/dev/null 2>&1; then
            # Deep-merge base + overlay; concatenate permission arrays so hooks are preserved.
            jq -s '
              .[0] as $b | .[1] as $o |
              ($b + $o + {
                permissions: {
                  allow: (($b.permissions.allow // []) + ($o.permissions.allow // [])),
                  deny:  (($b.permissions.deny  // []) + ($o.permissions.deny  // [])),
                  ask:   (($b.permissions.ask   // []) + ($o.permissions.ask   // []))
                }
              }) | del(.extends)
            ' "$base" "$overlay" > "$config_dir/settings.json"
        else
            cp "$base" "$config_dir/settings.json"
        fi
    elif [ "$agent" = "codex" ]; then
        cp "$(codex_config_source "$mode")" "$config_dir/config.toml"
    fi
    python3 - "$config_dir" "$agent" <<'PY'
import json
from pathlib import Path
import sys
directory, agent = Path(sys.argv[1]), sys.argv[2]
server = {"command": "/opt/agentrun/agent-review", "args": ["mcp"]}
(directory / "review-mcp.json").write_text(json.dumps({"mcpServers": {"cross-review": server}}) + "\n")
if agent == "antigravity":
    # agy reads MCP servers only from ~/.gemini/config/mcp_config.json.
    (directory / "mcp_config.json").write_text(json.dumps({"mcpServers": {"cross-review": server}}, indent=2) + "\n")
if agent == "codex":
    with (directory / "config.toml").open("a") as stream:
        stream.write('\n[mcp_servers.cross-review]\ncommand = "/opt/agentrun/agent-review"\nargs = ["mcp"]\nstartup_timeout_sec = 120\ntool_timeout_sec = 900\n')
PY
}

# A mode's own config.MODE.toml, when someone adds one, takes the place of config.toml.
codex_config_source() {
    local mode="${1:-}"
    if [ "$mode" = "assist" ] && [ -f "$ROOT_DIR/agents/codex/config.assist.toml" ]; then
        printf '%s\n' "$ROOT_DIR/agents/codex/config.assist.toml"
    elif [ "$mode" = "experiment" ] && [ -f "$ROOT_DIR/agents/codex/config.experiment.toml" ]; then
        printf '%s\n' "$ROOT_DIR/agents/codex/config.experiment.toml"
    else
        printf '%s\n' "$ROOT_DIR/agents/codex/config.toml"
    fi
}

# agy files every conversation under a project (default-cli-project unless the person made others)
# and reads ~/.gemini/config/projects/<id>.json when it resumes one. A run's home starts empty, so a
# resumed conversation (agentrun's own or one taken from the host) would open as "Invalid Project".
# The host's project files are copied (names and resources, no credentials); the default is written
# as agy itself writes it on first start.
stage_agy_projects() {
    local run_dir="$1" target="$1/home/.gemini/config/projects" file
    mkdir -p "$target"
    for file in "$HOME/.gemini/config/projects/"*.json; do
        [ -f "$file" ] || continue
        [ -e "$target/$(basename "$file")" ] || cp "$file" "$target/"
    done
    [ -e "$target/default-cli-project.json" ] || printf '%s\n' \
        '{' '  "id":  "default-cli-project",' '  "name":  "CLI Project",' '  "projectResources":  {}' '}' \
        > "$target/default-cli-project.json"
}

link_codex_shared_assets() {
    local run_dir="$1"
    local skill skill_name
    mkdir -p "$run_dir/home/.codex/skills"
    cp "$run_dir/container_config/config.toml" "$run_dir/home/.codex/config.toml"
    for skill in "$ROOT_DIR"/common/skills/*; do
        [ -d "$skill" ] || continue
        skill_name="$(basename "$skill")"
        ln -sfn "$CONTAINER_CONFIG_DIR/common/skills/$skill_name" \
            "$run_dir/home/.codex/skills/$skill_name"
    done
}

home_config_mounts() {
    local agent="$1" run_dir="${2:-}" mode="${3:-}"
    # Rules: the agent's own file, or the run's copy with its extensions' rules (extensions.py apply).
    local rules=""
    [ -z "$run_dir" ] || [ ! -f "$run_dir/container_config/rules.md" ] || rules="$run_dir/container_config/rules.md"
    case "$agent" in
        claude)
            printf ' --bind %q:%q:ro' "${rules:-$ROOT_DIR/agents/claude/CLAUDE.md}" "/home/sandbox/.claude/CLAUDE.md"
            printf ' --bind %q:%q:ro' "$ROOT_DIR/common/hooks" "/home/sandbox/.claude/hooks"
            printf ' --bind %q:%q:ro' "$ROOT_DIR/agents/claude/skills" "/home/sandbox/.claude/skills"
            printf ' --bind %q:%q:ro' "$ROOT_DIR/agents/claude/statusline.sh" "/home/sandbox/.claude/statusline.sh"
            ;;
        codex)
            printf ' --bind %q:%q:ro' "$ROOT_DIR/agents/codex/requirements.toml" "/etc/codex/requirements.toml"
            printf ' --bind %q:%q:ro' "${rules:-$ROOT_DIR/agents/codex/AGENTS.md}" "/home/sandbox/.codex/AGENTS.md"
            printf ' --bind %q:%q:ro' "$ROOT_DIR/agents/codex/rules" "/home/sandbox/.codex/rules"
            ;;
        antigravity)
            # Global rules, skills and hooks; the hooks run from the shared common/hooks mount.
            printf ' --bind %q:%q:ro' "${rules:-$ROOT_DIR/agents/antigravity/GEMINI.md}" "/home/sandbox/.gemini/GEMINI.md"
            printf ' --bind %q:%q:ro' "$ROOT_DIR/agents/antigravity/skills" "/home/sandbox/.gemini/config/skills"
            local agy_hooks="$ROOT_DIR/agents/antigravity/hooks.json"
            # A run whose extensions add hooks has its own copy (extensions.py apply).
            [ -z "$run_dir" ] || [ ! -f "$run_dir/container_config/antigravity-hooks.json" ] || \
                agy_hooks="$run_dir/container_config/antigravity-hooks.json"
            printf ' --bind %q:%q:ro' "$agy_hooks" "/home/sandbox/.gemini/config/hooks.json"
            printf ' --bind %q:%q:ro' "$ROOT_DIR/agents/antigravity/statusline.sh" "/home/sandbox/.gemini/antigravity-cli/statusline.sh"
            ;;
    esac
}

# history_index.py recognises these prompts by their wording (CAPSULE_PROMPT, INTERACTIVE_PROMPT, GOAL)
# to hide conversations nobody asked anything in; tests/test_history.py fails if the wording drifts.
write_prompt() {
    local path="$1" mode="$2" agent="$3" repo="$4" prompt="$5" launch="${6:-batch}" \
        mem="${7:-}" cpus="${8:-}" gpus="${9:-}" time_limit="${10:-}" partition="${11:-}"
    local resources
    resources="$(backend_resources "$mem" "$cpus" "$gpus" "$time_limit" "$partition")"

    if [ "$mode" = "assist" ] && [ "$launch" = "interactive" ]; then
        cat > "$path" <<EOF
You are running inside an HPC agent capsule.

Mode: $mode
Agent: $agent
Workspace: /workspace
Runs: /runs
Scratch: /scratch (per-run directory under /runs)
Compute-node SSD: /node-scratch, only when AGENTRUN_NODE_SCRATCH=/node-scratch; files are node-local and are not archived automatically. Save final outputs under /runs.
Resources: $resources
Host repo: $repo

This is an interactive session: answer each request; the batch-run outputs in the shared rules apply only when the user asks for them.

Wait for the user's first instruction. Do not read files, explore the repository, or run any commands until the user tells you what to do.
EOF
        append_gh_broker_note "$path"
        return 0
    fi

    local prefix=""
    if [ "$mode" = "experiment" ] || [ "$mode" = "campaign" ]; then
        prefix="/goal "
    fi

    cat > "$path" <<EOF
${prefix}You are running inside an HPC agent capsule.

Mode: $mode
Agent: $agent
Workspace: /workspace
Runs: /runs
Scratch: /scratch (per-run directory under /runs)
Compute-node SSD: /node-scratch, only when AGENTRUN_NODE_SCRATCH=/node-scratch; files are node-local and are not archived automatically. Save final outputs under /runs.
Resources: $resources

User goal:
$prompt

Required outputs (paths are inside the capsule):
$(profile_required_outputs "$mode" | sed 's|^|- /runs/|')

Run title: At the very end, write a ~5-word summary of what you accomplished (single line, lowercase, e.g. "trained cifar baseline model") to /runs/artifacts/run_title.txt.

Host repo: $repo
EOF
    if [ -n "${GOAL:-}" ]; then
        printf '\nGoal file: /runs/goal.yaml\n' >> "$path"
    fi
    append_gh_broker_note "$path"
}

extension_tool() {
    python3 "$ROOT_DIR/runtime/agentrun/extensions.py" "$@"
}

append_gh_broker_note() {
    gh_broker_enabled || return 0
    local allowed
    allowed="$(sed -e 's/#.*//' -e '/^[[:space:]]*$/d' -e 's/[[:space:]]*$//' "$GH_BROKER_SRC/allowlist.txt" | sed 's/^/- gh /')"
    cat >> "$1" <<EOF

GitHub CLI: \`gh\` works through a broker; no GitHub credentials exist in this capsule, so do not look for them.
Normal \`git push\` to GitHub also uses the broker automatically. Keep the origin URL as configured; no credential setup or token extraction is needed.
Only these commands, with only the listed long flags (\`--flag value\`), are accepted:
$allowed
Pass issue/PR numbers explicitly (no URLs), and use --body-file FILE (or --body-file -) for bodies. \`gh api\` is not available; read issue comments with \`gh issue view <number> --json comments\`.
EOF
}

# `--containall` gives the capsule a minimal /dev, so /dev/fuse is absent even
# when the host exposes it. Without it a nested `apptainer exec` cannot mount the
# inner .sif (squashfuse_ll fails) — bind it back in when the run opts in.
FUSE_DEVICE="/dev/fuse"

fuse_enabled() {
    [ "${ALLOW_FUSE:-0}" -eq 1 ]
}

fuse_bind_spec() {
    printf '%s:%s:rw\n' "$FUSE_DEVICE" "$FUSE_DEVICE"
}

# Only the pieces the capsule actually needs from this repository are bound in,
# never the whole of ROOT_DIR, so anything else kept here (e.g. secrets files)
# stays invisible to the agent. Codex's /etc/codex/requirements.toml and its
# ~/.codex/skills symlinks point at these exact container paths.
CONTAINER_CONFIG_DIR="/home/sandbox/ai-agent-config"
SHARED_CONFIG_SUBDIRS="common/hooks common/skills"

shared_config_bind_specs() {
    local sub
    for sub in $SHARED_CONFIG_SUBDIRS; do
        printf '%s:%s:ro\n' "$ROOT_DIR/$sub" "$CONTAINER_CONFIG_DIR/$sub"
    done
}

# Secrets reach the capsule only through `apptainer exec --env-file`: the file is
# read by apptainer on the compute node and is never bound into the container, and
# no value is ever written to the run directory (which the agent sees as /runs).
# Only the path and the variable names appear in generated files. Values still
# end up in the agent's environment, so they must be treated as readable by it.
DEFAULT_SECRETS_FILE="$ROOT_DIR/secrets/.env"
SECRETS_TEMPLATE="$ROOT_DIR/secrets/.env.example"

secrets_enabled() {
    [ -n "${SECRETS_FILE:-}" ]
}

# Names of the variables actually assigned (non-empty) in a secrets file.
secret_keys() {
    local file="$1"
    [ -r "$file" ] || return 0
    sed -nE 's/^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)=[[:space:]]*[^[:space:]#].*$/\2/p' "$file"
}

secret_keys_csv() {
    secret_keys "$1" | paste -sd, -
}

secrets_file_mode_ok() {
    local mode
    mode="$(stat -c '%a' "$1" 2>/dev/null)" || return 1
    [ "${mode: -2}" = "00" ]
}

# Create the default secrets file from the committed template, owner-only.
ensure_default_secrets_file() {
    [ -e "$DEFAULT_SECRETS_FILE" ] && return 0
    [ -f "$SECRETS_TEMPLATE" ] || return 0
    (umask 077 && cp "$SECRETS_TEMPLATE" "$DEFAULT_SECRETS_FILE")
    printf '%s を雛形から作りました（中身はすべてコメントアウトしてあります）\n' "$DEFAULT_SECRETS_FILE" >&2
}

path_is_within() {
    local path="$1" dir="$2"
    [ -n "$dir" ] || return 1
    dir="$(cd "$dir" 2>/dev/null && pwd -P)" || return 1
    case "$path" in
        "$dir"|"$dir"/*) return 0 ;;
        *) return 1 ;;
    esac
}

# GitHub CLI broker: GH_TOKEN from secrets/gh.env is given only to a separate
# apptainer container running runtime/gh-broker/gh_broker.py. The agent's capsule
# gets `gh` replaced by gh-client, which forwards allowlisted commands over a
# Unix socket; neither the token file nor the broker process is visible to it.
GH_BROKER_SRC="$ROOT_DIR/runtime/gh-broker"
DEFAULT_GH_ENV_FILE="$ROOT_DIR/secrets/gh.env"
GH_ENV_TEMPLATE="$ROOT_DIR/secrets/gh.env.example"
GH_BROKER_CONTAINER_DIR="/opt/gh-broker"

gh_broker_enabled() {
    [ -n "${GH_ENV_FILE:-}" ]
}

file_sets_key() {
    local file="$1" key="$2"
    secret_keys "$file" | grep -qx "$key"
}

apptainer_env_file_arg() {
    # --env-file is a CSV-parsed StringSlice flag. Shell quoting alone does not
    # preserve a single filename containing commas or literal double quotes.
    # The same as Python's csv.writer with QUOTE_ALL: wrap in quotes, double every quote.
    local dq='"'
    printf '"%s"' "${1//"$dq"/$dq$dq}"
}

# shlex.quote in bash: a word of only safe characters stays as it is; anything else
# is wrapped in single quotes, each single quote written as '"'"'.
sh_single_quote() {
    local LC_ALL=C
    if [ -z "$1" ]; then
        printf "''"
    elif [[ "$1" =~ ^[A-Za-z0-9_@%+=:,./-]+$ ]]; then
        printf '%s' "$1"
    else
        local q="'"
        printf "'%s'" "${1//"$q"/$q\"$q\"$q}"
    fi
}

# Printed into apptainer_exec.sh before the agent's apptainer exec. The socket
# directory lives in the node's /tmp (not the run directory) and is removed on exit.
gh_broker_launch_lines() {
    local run_dir="$1" image="$2"
    cat <<EOF
GH_BROKER_DIR="\$(mktemp -d /tmp/agentrun-gh.XXXXXX)"
_cleanup_gh_broker() {
    local rc=\$?
    trap - EXIT
    trap '' HUP INT TERM
    if [ -n "\${GH_BROKER_PID:-}" ]; then
        _agentrun_stop_process "\$GH_BROKER_PID" 'GitHub broker process' || true
    fi
    timeout --kill-after=2s 5s rm -rf "\$GH_BROKER_DIR" || true
    # An overseer session's reader service (overseer_launch_lines) is stopped here too.
    ! declare -F _agentrun_stop_overseer >/dev/null || _agentrun_stop_overseer
    exit "\$rc"
} >>$(printf '%q' "$run_dir/live/gh_broker.log") 2>&1
trap _cleanup_gh_broker EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
apptainer exec --containall --cleanenv --no-mount hostfs,bind-paths,cwd --pwd /tmp --bind /etc/resolv.conf:/etc/resolv.conf:ro --bind /etc/hosts:/etc/hosts:ro --env-file $(printf '%q' "$(apptainer_env_file_arg "$GH_ENV_FILE")") --bind $(printf '%q' "$GH_BROKER_SRC"):$GH_BROKER_CONTAINER_DIR-src:ro --bind "\$GH_BROKER_DIR":$GH_BROKER_CONTAINER_DIR:rw $(printf '%q' "$image") python3 $GH_BROKER_CONTAINER_DIR-src/gh_broker.py $GH_BROKER_CONTAINER_DIR/gh.sock </dev/null >>$(printf '%q' "$run_dir/live/gh_broker.log") 2>&1 &
GH_BROKER_PID=\$!
for _ in \$(seq 150); do
    [ -S "\$GH_BROKER_DIR/gh.sock" ] && break
    kill -0 "\$GH_BROKER_PID" 2>/dev/null || break
    sleep 0.2
done
[ -S "\$GH_BROKER_DIR/gh.sock" ] || { printf 'GitHub CLI broker did not start; see %s\\n' $(printf '%q' "$run_dir/live/gh_broker.log") >&2; exit 1; }
EOF
}

ensure_default_gh_env_file() {
    [ -e "$DEFAULT_GH_ENV_FILE" ] && return 0
    [ -f "$GH_ENV_TEMPLATE" ] || return 0
    (umask 077 && cp "$GH_ENV_TEMPLATE" "$DEFAULT_GH_ENV_FILE")
    printf '%s を雛形から作りました（GH_TOKEN はコメントアウトしてあります）\n' "$DEFAULT_GH_ENV_FILE" >&2
}

session_tool() {
    command -v python3 >/dev/null 2>&1 || {
        printf 'セッション管理にはホストの python3 が必要です\n' >&2
        return 2
    }
    python3 "$ROOT_DIR/runtime/agentrun/sessions.py" "$@"
}

# Conversations had with the CLIs directly on this machine: list, import, keep in step (host_sessions.py).
host_tool() {
    python3 "$ROOT_DIR/runtime/agentrun/host_sessions.py" "$@"
}

# The run to resume for a host conversation in this repository: chosen from a list, or by ID.
pick_host_conversation() {
    local wanted="${1:-}" lines choice
    if [ -z "$wanted" ]; then
        lines="$(host_tool list "$PWD")" || return $?
        if [ -z "$lines" ]; then
            printf 'このリポジトリ（%s）で、ホストの claude・codex・agy を直接使った会話はありません\n' "$PWD" >&2
            return 2
        fi
        local -a options=()
        mapfile -t options < <(printf '%s\n' "$lines" | awk -F '\t' '{printf "%s  %s  %s  %s\n", $1, $2, $3, $4}')
        choice="$(WIZARD_UI="${WIZARD_UI:-plain}" wizard_select 'ホストで直接使った会話から、agentrun で続けるものを選択（ID / エージェント / 最終更新 / 最初の依頼）' "${options[@]}")" || return $?
        wanted="${choice%% *}"
    fi
    host_tool import "$PWD" "$PWD/.agent-runs" "$wanted"
}

history_tool() {
    python3 "$ROOT_DIR/runtime/agentrun/history.py" "$@"
}

overseer_tool() {
    python3 "$ROOT_DIR/runtime/agentrun/overseer.py" "$@"
}

# The overseer's reader service: started on the node before the session's container, outside it.
# It reads the records of every project's runs when asked (overseer.py serve); the container gets
# only its socket and the agentrun-sessions command. This script stops it and removes the socket
# folder when it ends (Slurm kills what is left of a step without a signal it could handle); with
# the GitHub broker, whose EXIT trap replaces this one, the broker's cleanup calls the same function.
# The service also ends by itself when this script is gone.
overseer_launch_lines() {
    local run_dir="$1" shared
    shared="$(overseer_tool shared-of "$run_dir")" || return $?
    cat <<EOF
OVERSEER_DIR="\$(mktemp -d /tmp/agentrun-overseer.XXXXXX)"
_agentrun_stop_overseer() {
    [ -z "\${OVERSEER_PID:-}" ] || kill -TERM "\$OVERSEER_PID" 2>/dev/null || true
    rm -rf "\$OVERSEER_DIR" 2>/dev/null || true
}
_agentrun_overseer_exit() {
    local rc=\$?
    trap - EXIT
    _agentrun_stop_overseer
    exit "\$rc"
}
trap _agentrun_overseer_exit EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null || { printf '監督セッションの読み出しサービスには、計算ノードの python3（3.9 以上）が必要です（今の python3: %s）\\n' "\$(python3 -V 2>&1 || echo なし)" >&2; exit 1; }
python3 $(printf '%q' "$ROOT_DIR/runtime/agentrun/overseer.py") serve "\$OVERSEER_DIR/sessions.sock" --shared $(printf '%q' "$shared") --skip $(printf '%q' "$(dirname "$run_dir")") --self $(printf '%q' "$run_dir") </dev/null >>$(printf '%q' "$run_dir/live/overseer_reader.log") 2>&1 &
OVERSEER_PID=\$!
for _ in \$(seq 150); do
    [ -S "\$OVERSEER_DIR/sessions.sock" ] && break
    kill -0 "\$OVERSEER_PID" 2>/dev/null || break
    sleep 0.2
done
[ -S "\$OVERSEER_DIR/sessions.sock" ] || { printf '監督セッションの読み出しサービスが起動しませんでした（詳細: %s）\\n' $(printf '%q' "$run_dir/live/overseer_reader.log") >&2; exit 1; }
EOF
}

command_overseer() {
    local workspace action="${1:-}"
    case "$action" in
        -h|--help) usage; return 0 ;;
    esac
    local arg
    for arg in "$@"; do
        case "$arg" in
            --submit|--repo|--goal) printf '監督セッションは対話でだけ使います（%s は指定できません）\n' "$arg" >&2; return 2 ;;
        esac
    done
    workspace="$(overseer_tool prepare)" || return $?
    cd "$workspace" || return $?
    OVERSEER=1
    if [ "$action" = resume ]; then
        shift
        command_resume "$@"
    else
        command_prepare assist --repo "$workspace" "$@"
    fi
}

template_tool() {
    python3 "$ROOT_DIR/runtime/agentrun/templates.py" "$@"
}

# Turn a saved template into run options; parse_run_args splices them in place.
template_expand() {
    local name="$1" temporary status=0 count i
    local -a fields=()
    temporary="$(mktemp)" || return $?
    template_tool load "$name" > "$temporary" || status=$?
    [ "$status" -ne 0 ] || mapfile -d '' -t fields < "$temporary"
    rm -f "$temporary"
    [ "$status" -eq 0 ] || return "$status"
    TEMPLATE_NAME="$name" TEMPLATE_MODE="${fields[0]}" count="${fields[3]}"
    TEMPLATE_EXPANDED=(--agent "${fields[1]}")
    [ "${fields[2]}" != 1 ] || TEMPLATE_EXPANDED+=(--submit)
    TEMPLATE_EXPANDED+=("${fields[@]:4:count}")
    # Saved reviewer models apply unless the environment already sets them.
    for ((i = 4 + count; i + 1 < ${#fields[@]}; i += 2)); do
        [ -n "${!fields[i]:-}" ] || export "${fields[i]}=${fields[i + 1]}"
    done
}

# The current run options as template arguments (no overlap job, submit or prompt).
template_state_args() {
    local bind repo
    repo="$(cd "$REPO" && pwd)" || return $?
    TEMPLATE_STATE=(--repo "$repo")
    [ -z "$MEM" ] || TEMPLATE_STATE+=(--mem "$MEM")
    [ -z "$CPUS" ] || TEMPLATE_STATE+=(--cpus "$CPUS")
    [ -z "$TIME_LIMIT" ] || TEMPLATE_STATE+=(--time "$TIME_LIMIT")
    [ -z "$PARTITION" ] || TEMPLATE_STATE+=(--partition "$PARTITION")
    TEMPLATE_STATE+=(--gpus "$GPUS")
    for bind in "${EXTRA_BINDS[@]+"${EXTRA_BINDS[@]}"}"; do TEMPLATE_STATE+=(--bind "$bind"); done
    if fuse_enabled; then TEMPLATE_STATE+=(--allow-fuse); else TEMPLATE_STATE+=(--no-allow-fuse); fi
    if secrets_enabled; then TEMPLATE_STATE+=(--secrets-file "$SECRETS_FILE"); else TEMPLATE_STATE+=(--no-secrets); fi
    if [ "$GH_BROKER_DISABLED" -eq 1 ]; then TEMPLATE_STATE+=(--no-gh-broker); else TEMPLATE_STATE+=(--gh-broker); fi
    [ -z "$GOAL" ] || TEMPLATE_STATE+=(--goal "$(readlink -f "$GOAL")")
}

command_template() {
    local action="${1:-list}"
    shift || true
    case "$action" in
        list) template_tool list ;;
        show) [ "$#" -eq 1 ] || { usage; exit 2; }; template_tool show "$1" ;;
        delete)
            local name="${1:-}" yes=0 answer
            [ "${2:-}" != --yes ] || yes=1
            [ -n "$name" ] && [ "$#" -le 1 -o "$yes" -eq 1 ] || { usage; exit 2; }
            template_tool show "$name" || return $?
            if [ "$yes" -eq 0 ]; then
                [ -t 0 ] || { printf '確認できる端末がありません。--yes を付けてください\n' >&2; return 2; }
                read -r -p "テンプレート「$name」を削除しますか？ [y/N] " answer || return 1
                case "$answer" in y|Y|yes|Yes|YES) ;; *) printf '削除しませんでした\n'; return 0 ;; esac
            fi
            template_tool delete "$name" ;;
        save)
            local name="${1:-}" from='' mode=''
            local -a force=() rest=()
            [ -n "$name" ] || { usage; exit 2; }
            shift
            while [ "$#" -gt 0 ]; do
                case "$1" in
                    --from) from="$2"; shift 2 ;;
                    --force) force=(--force); shift ;;
                    --mode) is_profile "$2" || { printf '知らないモードです: %s\n' "$2" >&2; exit 2; }; mode="$2"; shift 2 ;;
                    *) rest+=("$1"); shift ;;
                esac
            done
            if [ -n "$from" ]; then
                [ "${#rest[@]}" -eq 0 ] || { printf -- '--from と起動オプションは同時に指定できません\n' >&2; exit 2; }
                template_tool from-run "$name" --run "$PWD/.agent-runs" "${force[@]+"${force[@]}"}" -- "$from"
                return $?
            fi
            ensure_default_secrets_file
            ensure_default_gh_env_file
            parse_run_args "${rest[@]+"${rest[@]}"}"
            [ -z "$OVERLAP_JOB" ] || printf '注意: --overlap はテンプレートに保存しません（起動時に選びます）\n' >&2
            [ -z "$PROMPT" ] || printf '注意: prompt はテンプレートに保存しません\n' >&2
            template_state_args || return $?
            template_tool save "$name" --mode "${mode:-${TEMPLATE_MODE:-assist}}" --agent "$AGENT" --submit "$SUBMIT" \
                "${force[@]+"${force[@]}"}" -- "${TEMPLATE_STATE[@]}" ;;
        *) usage; exit 2 ;;
    esac
}






repo_lock_busy() {
    local lock="$1/.agentrun.lock"
    [ -e "$lock" ] && ! flock -n "$lock" true 2>/dev/null
}



command_history_schedule() {
    local directory="" at="04:00" off=0
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --at) at="${2:?--at には 04:00 のような時刻が必要です}"; shift 2 ;;
            --off) off=1; shift ;;
            --*) printf 'history schedule に知らないオプションです: %s\n' "$1" >&2; return 2 ;;
            *) [ -z "$directory" ] || { printf 'history schedule に指定できる書き出し先は 1 つです\n' >&2; return 2; }
               directory="$1"; shift ;;
        esac
    done
    if [ "$off" -eq 1 ]; then
        [ -z "$directory" ] || { printf '--off には書き出し先を付けません\n' >&2; return 2; }
        python3 "$ROOT_DIR/runtime/agentrun/history_schedule.py" remove
    elif [ -n "$directory" ]; then
        python3 "$ROOT_DIR/runtime/agentrun/history_schedule.py" install "$directory" --at "$at"
    else
        python3 "$ROOT_DIR/runtime/agentrun/history_schedule.py" show
    fi
}

command_history() {
    local target="" watch=0 run_dir
    case "${1:-}" in
        list|search|export-md|rename|host) python3 "$ROOT_DIR/runtime/agentrun/history_index.py" "$@"; return $? ;;
        schedule) shift; command_history_schedule "$@"; return $? ;;
    esac
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --watch) watch=1; shift ;;
            --*) printf 'history に知らないオプションです: %s\n' "$1" >&2; return 2 ;;
            *) [ -z "$target" ] || { printf 'history に指定できる run は 1 つです\n' >&2; return 2; }
               target="$1"; shift ;;
        esac
    done
    run_dir="$(session_tool resolve "$PWD/.agent-runs" "${target:-$PWD/.agent-runs/latest}")" || return $?
    if [ "$watch" -eq 1 ]; then
        history_tool collect "$run_dir"
    else
        history_tool export "$run_dir"
    fi
}

command_reviews() {
    local -a positional=() options=()
    local run_dir
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --follow) options+=(--follow); shift ;;
            --reviewer) options+=(--reviewer "${2:?--reviewer requires a name}"); shift 2 ;;
            --*) printf 'reviews に知らないオプションです: %s\n' "$1" >&2; return 2 ;;
            *) positional+=("$1"); shift ;;
        esac
    done
    [ "${#positional[@]}" -le 2 ] || { printf '使い方: agentrun reviews [RUN_ID|RUN_DIR] [番号] [--follow] [--reviewer NAME]\n' >&2; return 2; }
    local target="${positional[0]:-$PWD/.agent-runs/latest}" review="${positional[1]:-}"
    # A single argument that does not resolve to a run is a review number in the latest run.
    if [ "${#positional[@]}" -eq 1 ] && ! session_tool resolve "$PWD/.agent-runs" "$target" >/dev/null 2>&1; then
        review="$target"; target="$PWD/.agent-runs/latest"
    fi
    run_dir="$(session_tool resolve "$PWD/.agent-runs" "$target")" || return $?
    # The viewer is the last step; exec so Ctrl+C and its exit code reach Python directly.
    exec python3 "$ROOT_DIR/runtime/agentrun/review_view.py" "$run_dir" ${review:+"$review"} "${options[@]+"${options[@]}"}"
}

apptainer_command() {
    local mode="$1" agent="$2" run_dir="$3" gpus="$4" repo="${5:-$PWD}" launch="${6:-batch}"
    local nv image="$ROOT_DIR/runtime/apptainer/base-system.sif"
    nv="$(backend_gpu_flags "$gpus")"
    local cmd runtime_setup="" extension_path="" extensions extension_kind extension_line
    local -a extension_binds=() extension_env=()
    # One call for the run's extensions: "path\tP", then "bind\tSPEC" and "env\tKEY=VALUE" lines.
    extensions="$(extension_tool launch "$run_dir" "$launch")" || return $?
    while IFS= read -r extension_line; do
        extension_kind="${extension_line%%$'\t'*}" extension_line="${extension_line#*$'\t'}"
        case "$extension_kind" in
            path) extension_path="$extension_line" ;;
            bind) extension_binds+=("$extension_line") ;;
            env) extension_env+=("$extension_line") ;;
        esac
    done <<< "$extensions"
    cmd="$(agent_command "$agent" "$mode" "$launch")"
    if [ -f "$run_dir/session.json" ] && [ -n "${RESUME_SOURCE:-}" ]; then
        cmd="$(session_tool command "$run_dir")" || return $?
    elif [ "$mode" = assist ] && [ "$launch" = interactive ]; then
        # The start prompt only asks the agent to wait; session_log.py skips that reply's log line.
        cmd=": > /runs/live/.session_log_waiting && $cmd"
    fi
    if [ "$agent" = codex ]; then
        # Codex deletes arg0 helpers while their lock file is open. On NFS this
        # leaves .nfs* files and causes ENOTEMPTY. Only tmp lives in the private
        # container /tmp; config, auth and persisted session mounts stay put.
        # Prepare before install-agent's --version check, which also uses arg0.
        runtime_setup='mkdir -p "$HOME/.codex" || exit $?; AGENTRUN_CODEX_TMP=$(mktemp -d /tmp/agentrun-codex.XXXXXX) || exit $?; trap '\''rm -rf -- "$AGENTRUN_CODEX_TMP"'\'' EXIT; ln -sfnT "$AGENTRUN_CODEX_TMP" "$HOME/.codex/tmp" || exit $?; '
    fi
    if [ "$agent" = claude ]; then
        cmd="${cmd/claude /claude --mcp-config /runs/container_config/review-mcp.json }"
    fi
    local worker_command
    worker_command="$(sh_single_quote "$cmd")"
    cmd="${runtime_setup}AGENTRUN_AGENT_BIN=\$(bash /opt/agentrun/install-agent.sh $(printf '%q' "$agent")) || exit \$?; export PATH=\"\$AGENTRUN_AGENT_BIN${extension_path:+:$extension_path}:\$PATH\"; hash -r; unset -f claude codex agy; python3 /opt/agentrun/review_launch.py --agent $(printf '%q' "$agent") -- bash -c ${worker_command}"
    # Do not inherit implicit host mounts or inject GitHub broker credentials.
    printf '%s\n' 'unset APPTAINER_BIND APPTAINER_BINDPATH APPTAINER_MOUNT SINGULARITY_BIND SINGULARITY_BINDPATH SINGULARITY_MOUNT'
    printf '%s\n' 'unset GH_TOKEN GITHUB_TOKEN GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN APPTAINERENV_GH_TOKEN APPTAINERENV_GITHUB_TOKEN APPTAINERENV_GH_ENTERPRISE_TOKEN APPTAINERENV_GITHUB_ENTERPRISE_TOKEN SINGULARITYENV_GH_TOKEN SINGULARITYENV_GITHUB_TOKEN SINGULARITYENV_GH_ENTERPRISE_TOKEN SINGULARITYENV_GITHUB_ENTERPRISE_TOKEN'
    printf 'source %q\n' "$ROOT_DIR/runtime/agentrun/process-cleanup.sh"
    # Freeze the submission user's identity, but check the path only on the node.
    local submit_user
    submit_user="$(id -un)" || return $?
    printf 'source %q\n' "$ROOT_DIR/runtime/agentrun/node-scratch.sh"
    printf '_agentrun_node_scratch_setup %q\n' "/scratch/$submit_user"
    backend_job_lines "$run_dir"
    # The overseer's service first: the broker's EXIT trap replaces its trap and stops it too.
    if [ -f "$run_dir/overseer.json" ]; then
        overseer_launch_lines "$run_dir" || return $?
    fi
    if gh_broker_enabled; then
        gh_broker_launch_lines "$run_dir" "$image"
    fi
    backend_container_env "$gpus"
    printf 'apptainer exec%s --containall --cleanenv --no-mount hostfs,bind-paths,cwd --pwd /workspace --home %q:%q --bind %q:%q --bind %q:%q --bind %q:%q --bind %q:%q' \
        "$nv" \
        "$run_dir/home" "/home/sandbox" \
        "$repo" "/workspace:rw" \
        "$run_dir" "/runs:rw" \
        "$run_dir/scratch" "/scratch:rw" \
        "$run_dir/cache" "/cache:rw"
    printf ' "${AGENTRUN_NODE_SCRATCH_ARGS[@]}"'
    printf ' --bind /etc/resolv.conf:/etc/resolv.conf:ro --bind /etc/hosts:/etc/hosts:ro'
    # --containall omits /dev/full, which bubblewrap's inner /dev expects.
    printf ' --bind /dev/full:/dev/full'
    local spec
    while IFS= read -r spec; do
        printf ' --bind %q' "$spec"
    done < <(shared_config_bind_specs)
    if secrets_enabled; then
        printf ' --env-file %q' "$(apptainer_env_file_arg "$SECRETS_FILE")"
    fi
    if gh_broker_enabled; then
        printf ' --bind "$GH_BROKER_DIR":%s:ro --bind %q:/usr/local/bin/gh:ro' \
            "$GH_BROKER_CONTAINER_DIR" "$GH_BROKER_SRC/gh-client"
        printf ' --bind %q:/opt/gh-broker-src:ro --bind %q:/usr/local/bin/git-remote-agentrun:ro' \
            "$GH_BROKER_SRC" "$GH_BROKER_SRC/git-remote-agentrun"
    fi
    printf ' --bind %q:/opt/agentrun:ro' "$ROOT_DIR/runtime/agentrun"
    if [ -f "$run_dir/overseer.json" ]; then
        printf ' --bind "$OVERSEER_DIR":/opt/agentrun-overseer:ro --bind %q:/usr/local/bin/agentrun-sessions:ro' \
            "$ROOT_DIR/runtime/agentrun/overseer-client"
    fi
    local review_key
    for review_key in "${REVIEW_ENV_KEYS[@]}" AGENTRUN_TIMEZONE AGENTRUN_SESSION_LOG_INTERVAL \
        AGENTRUN_TERMINAL_RELAY AGENTRUN_INBOX_QUIET; do
        if [ -n "${!review_key:-}" ]; then
            printf ' --env %q' "$review_key=${!review_key}"
        fi
    done
    if [ "$agent" = "claude" ]; then
        printf ' --env CLAUDE_CODE_TMPDIR=/scratch/claude'
    fi
    for extension_line in "${extension_binds[@]+"${extension_binds[@]}"}"; do
        printf ' --bind %q' "$extension_line"
    done
    for extension_line in "${extension_env[@]+"${extension_env[@]}"}"; do
        printf ' --env %q' "$extension_line"
    done
    home_config_mounts "$agent" "$run_dir" "$mode"
    local session_mounts session_src session_dst
    session_mounts="$(session_tool mounts "$run_dir" "$agent")" || return $?
    SESSION_MOUNTS="$session_mounts"  # dry-run lists them again
    while IFS=$'\t' read -r session_src session_dst; do
        printf ' --bind %q:%q:rw' "$session_src" "$session_dst"
    done <<< "$session_mounts"
    if fuse_enabled; then
        printf ' --bind %q:%q:rw' "$FUSE_DEVICE" "$FUSE_DEVICE"
    fi
    local bind
    for bind in "${EXTRA_BINDS[@]+"${EXTRA_BINDS[@]}"}"; do
        printf ' --bind %q' "$bind"
    done
    if [ "$launch" = interactive ]; then
        printf ' %q python3 /opt/agentrun/terminal-session.py bash -l -c %q\n' "$image" "$cmd"
    else
        printf ' %q bash -l -c %q\n' "$image" "$cmd"
    fi
}

# AGENTRUN_RUN_DIR_FILE: whoever started this launch (agent-groupchat, for one) learns its run folder.
report_run_dir() {
    [ -n "${AGENTRUN_RUN_DIR_FILE:-}" ] || return 0
    local tmp="$AGENTRUN_RUN_DIR_FILE.tmp.$$"
    if ! { printf '%s\n' "$1" > "$tmp" && mv -f "$tmp" "$AGENTRUN_RUN_DIR_FILE"; }; then
        rm -f "$tmp"
        printf 'run のフォルダを AGENTRUN_RUN_DIR_FILE（%s）に書けませんでした\n' "$AGENTRUN_RUN_DIR_FILE" >&2
        return 1
    fi
}

write_plan() {
    local mode="$1" agent="$2" repo="$3" goal="$4" gpus="$5" time_limit="$6" prompt="$7" run_dir="$8" partition="${9:-}" launch="${10:-batch}"
    local cpus mem _runs_dir _run_base
    cpus="${CPUS:-$(profile_cpus "$mode")}"
    mem="${MEM:-$(profile_mem "$mode")}"
    repo="$(cd "$repo" && pwd)"
    _runs_dir="$(dirname "$run_dir")"
    _run_base="$(basename "$run_dir")"
    make_layout "$run_dir"
    local session_args=(init "$run_dir" "$agent" "$repo" "$mode")
    [ -z "${RESUME_SOURCE:-}" ] || session_args+=("$RESUME_SOURCE")
    session_tool "${session_args[@]}" || return $?
    generate_container_config "$run_dir" "$agent" "$mode"
    if [ "$agent" = "claude" ]; then
        # Claude atomically replaces settings.json for /effort and other settings.
        # A file bind mount cannot be renamed over, even if mounted read-write.
        cp "$run_dir/container_config/settings.json" "$run_dir/home/.claude/settings.json"
        mkdir -p "$run_dir/scratch/claude"
    fi
    if [ "$agent" = "codex" ]; then
        link_codex_shared_assets "$run_dir"
    fi
    if [ "$agent" = "antigravity" ]; then
        # agy rewrites settings.json at startup and for /model, /config and /permissions,
        # and /mcp edits mcp_config.json, so both are copies rather than file mounts.
        cp "$run_dir/container_config/settings.json" "$run_dir/home/.gemini/antigravity-cli/settings.json"
        cp "$run_dir/container_config/mcp_config.json" "$run_dir/home/.gemini/config/mcp_config.json"
        stage_agy_projects "$run_dir"
    fi
    if [ -n "${RESUME_SOURCE:-}" ] && [ "${RESUME_FRESH_CONFIG:-0}" -ne 1 ]; then
        settings_tool restore "$RESUME_SOURCE" "$run_dir" || return $?
    fi
    if [ "${OVERSEER:-0}" -eq 1 ]; then
        # Before extension_tool apply, which adds the overseer's rules to the run's rules copy.
        overseer_tool mark "$run_dir" || return $?
    else
        # The project joins the overseer's list in the shared folder (agentrun shared); no-op without it.
        overseer_tool register "$run_dir" || true
    fi
    # Registered extensions (agentrun extension add): recorded in the run, hooks into its settings.
    extension_tool apply "$run_dir" "$agent" "$ROOT_DIR" || return $?
    if gh_broker_enabled; then
        cat > "$run_dir/home/.gitconfig" <<'GITCONFIG'
[url "agentrun://github.com/"]
    insteadOf = https://github.com/
    insteadOf = git@github.com:
    insteadOf = ssh://git@github.com/
GITCONFIG
        chmod 600 "$run_dir/home/.gitconfig"
    fi
    write_prompt "$run_dir/prompt.txt" "$mode" "$agent" "$repo" "$prompt" "$launch" \
        "$mem" "$cpus" "$gpus" "$time_limit" "$partition"
    if [ -n "$goal" ]; then
        cp "$goal" "$run_dir/goal.yaml"
    else
        printf 'mode: %s\nagent: %s\n' "$mode" "$agent" > "$run_dir/goal.yaml"
    fi
    cat > "$run_dir/capsule.yaml" <<EOF
run_id: $(basename "$run_dir")
mode: $mode
agent: $agent
repo: $repo
goal: $goal
allow_fuse: $(fuse_enabled && printf 'true' || printf 'false')
secret_keys: $(secrets_enabled && secret_keys_csv "$SECRETS_FILE")
gh_broker: $(gh_broker_enabled && printf 'true' || printf 'false')
overlap_job: ${OVERLAP_JOB:-}
hold_job: ${HOLD_JOB:-}
overseer: $([ "${OVERSEER:-0}" -eq 1 ] && printf 'true' || printf 'false')
backend: $BACKEND
EOF
    apptainer_command "$mode" "$agent" "$run_dir" "$gpus" "$repo" "$launch" > "$run_dir/apptainer_exec.sh" || return $?
    sed -i '1i#!/usr/bin/env bash\nset -euo pipefail' "$run_dir/apptainer_exec.sh"
    backend_batch_header "$run_dir" "$mode" "$agent" "$partition" "$time_limit" "$mem" "$cpus" "$gpus" > "$run_dir/submit.sbatch"
    cat >> "$run_dir/submit.sbatch" <<EOF

set -euo pipefail
run_dir=$(printf '%q' "$run_dir")
repo=$(printf '%q' "$repo")
runs_dir=$(printf '%q' "$_runs_dir")
run_base=$(printf '%q' "$_run_base")
session_helper=$(printf '%q' "$ROOT_DIR/runtime/agentrun/sessions.py")
cleanup_done=0
_cleanup_home() {
    local cleanup_rc=\$?
    local final_rc=\${rc:-\$cleanup_rc}
    [ "\$cleanup_done" -eq 0 ] || return 0
    cleanup_done=1
    trap '' HUP INT TERM
    timeout --kill-after=2s 15s bash -c 'source "\$1"; _agentrun_cleanup_home "\$2"' bash $(printf '%q' "$ROOT_DIR/runtime/agentrun/process-cleanup.sh") "\$run_dir" 200>&- || \
        printf '一時homeの削除を完了できませんでした: %s/home（exit=%s、詳細: live/home_cleanup.log）\n' "\$run_dir" "\$?" >&2
    timeout --kill-after=2s 10s python3 "\$session_helper" finalize "\$run_dir" --exit-code "\$final_rc" 200>&- || \
        printf 'セッションの終了記録を完了できませんでした。保存済みの会話はresume時に再検出します。\n' >&2
    if [ -f "\$run_dir/artifacts/run_title.txt" ]; then
        _title="\$(tr ' ' '-' < "\$run_dir/artifacts/run_title.txt" | tr -cd 'a-zA-Z0-9_-')"
        if [ -n "\$_title" ]; then
            _renamed="\$runs_dir/\${run_base}_\${_title}"
            if timeout --kill-after=2s 5s bash -c '
                mv -- "\$1" "\$2" || exit
                if [ "\$(readlink "\$3")" = "\$4" ]; then ln -sfn -- "\${2##*/}" "\$3"; fi
            ' bash "\$run_dir" "\$_renamed" "\$runs_dir/latest" "\$run_base" 200>&-; then
                run_dir="\$_renamed"
            else
                printf '実行ディレクトリの改名を完了できませんでした。\n' >&2
                if [ ! -d "\$run_dir" ] && [ -d "\$_renamed" ]; then run_dir="\$_renamed"; fi
            fi
        fi
    fi
    exec 200>&-
    date -Iseconds > "\$run_dir/live/session_finished.txt.tmp"
    mv "\$run_dir/live/session_finished.txt.tmp" "\$run_dir/live/session_finished.txt"
}
trap _cleanup_home EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
printf '%s\n' "\${SLURM_JOB_ID:-}" > "\$run_dir/live/slurm_job_id.txt"
python3 -c 'import os; keys = ["SLURM_JOB_ID", "SLURM_JOB_PARTITION", "SLURM_CPUS_PER_TASK", "SLURM_MEM_PER_NODE", "SLURM_GPUS", "SLURMD_NODENAME", "SLURM_JOB_NAME", "SLURM_ARRAY_JOB_ID", "SLURM_ARRAY_TASK_ID", "PATH", "PWD", "HOME", "LANG", "LC_ALL", "HOSTNAME", "SHELL", "TMPDIR", "USER"]; print("\\n".join(key + "=" + repr(os.environ[key]) for key in sorted(keys) if key in os.environ))' > "\$run_dir/artifacts/environment.txt"
apptainer --version > "\$run_dir/artifacts/container.txt" 2>/dev/null || true

# Match interactive runs: refuse concurrent git operations in this repository.
exec 200>"\$repo/.agentrun.lock"
if ! flock -n 200; then
    printf 'このリポジトリ（%s）では既に agentrun が動いています。\n' "\$repo" >&2
    exit 1
fi
set +e
bash "\$run_dir/apptainer_exec.sh" 200>&- 2>>"\$run_dir/live/stderr.log"
rc=\$?
set -e
printf '%s\n' "\$rc" > "\$run_dir/live/exit_code.txt"
if [ "\$rc" -eq 0 ]; then
    printf '{"status":"success","agent":"$agent","mode":"$mode","job_id":"%s"}\n' "\${SLURM_JOB_ID:-}" > "\$run_dir/live/status.json"
else
    printf '{"status":"failed","exit_code":"%s","agent":"$agent","mode":"$mode","job_id":"%s"}\n' "\$rc" "\${SLURM_JOB_ID:-}" > "\$run_dir/live/status.json"
fi
exit "\$rc"
EOF
    chmod +x "$run_dir/apptainer_exec.sh" "$run_dir/submit.sbatch"
    local -a saved_options=(save "$run_dir" "--repo=$repo" "--mem=$mem" "--cpus=$cpus"
        "--time=$time_limit" "--partition=$partition" "--gpus=$gpus" "--goal=$goal"
        "--secrets-file=${SECRETS_FILE:-}" "--gh-env-file=${GH_ENV_FILE:-}" "--overlap-job=${OVERLAP_JOB:-}")
    local saved_bind
    for saved_bind in "${EXTRA_BINDS[@]+"${EXTRA_BINDS[@]}"}"; do saved_options+=("--bind=$saved_bind"); done
    if fuse_enabled; then saved_options+=(--allow-fuse); fi
    settings_tool "${saved_options[@]}" || return $?
}

settings_tool() {
    python3 "$ROOT_DIR/runtime/agentrun/run_settings.py" "$@"
}
