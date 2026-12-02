# agentrun core: Checks and maintenance: agents, hook manifests and their sync, skill-install, validate, doctor.
# Sourced by runtime/agentrun/agentrun; the backend's functions (backend_*) are already defined.

command_agents() {
    printf '使えるエージェント:\n'
    local agent found cli
    for agent in "${SUPPORTED_AGENTS[@]}"; do
        cli="$(agent_cli "$agent")"
        if found="$(command -v "$cli")"; then
            printf '  %-12s あり  %s\n' "$agent" "$found"
        else
            printf '  %-12s なし  （%s コマンドが見つかりません）\n' "$agent" "$cli"
        fi
    done
}

check_agent_auth() {
    local agent="$1" failed=0
    local store_root
    store_root="$(auth_store_root)/$agent"
    _check_auth_file() {
        local store_path="$1" host_path="$2" label="$3"
        if [ -f "$store_path" ]; then
            printf '[OK] auth:%s - 保管場所にあります: %s\n' "$label" "$store_path"
        elif [ -f "$host_path" ]; then
            printf '[OK] auth:%s - ホストにあります: %s（保管場所に入れるには agentrun auth import --agent %s）\n' \
                "$label" "$host_path" "$agent"
        else
            printf '[FAIL] auth:%s - 保管場所（%s）にもホスト（%s）にもありません\n' \
                "$label" "$store_path" "$host_path"
            failed=1
        fi
    }
    case "$agent" in
        claude)
            _check_auth_file \
                "$store_root/.claude/.credentials.json" \
                "$HOME/.claude/.credentials.json" \
                "claude:.claude/.credentials.json"
            _check_auth_file \
                "$store_root/.claude.json" \
                "$HOME/.claude.json" \
                "claude:.claude.json"
            ;;
        codex)
            _check_auth_file \
                "$store_root/.codex/auth.json" \
                "$HOME/.codex/auth.json" \
                "codex:.codex/auth.json"
            ;;
        antigravity)
            _check_auth_file \
                "$store_root/.gemini/antigravity-cli/antigravity-oauth-token" \
                "$HOME/.gemini/antigravity-cli/antigravity-oauth-token" \
                "antigravity:.gemini/antigravity-cli/antigravity-oauth-token"
            ;;
        *)
            printf '[FAIL] auth:%s - 知らないエージェントです\n' "$agent"
            failed=1
            ;;
    esac
    unset -f _check_auth_file
    return "$failed"
}

# Each agent's hooks come from agents/AGENT/hooks.manifest.json: validate checks the manifest and
# that the generated file matches it, and sync-AGENT writes the generated file again.
hooks_manifest() {
    printf '%s\n' "$ROOT_DIR/agents/$1/hooks.manifest.json"
}

# The file sync-AGENT generates, and the agent's link to the shared rules.
hooks_generated() {
    case "$1" in
        codex) printf 'requirements.toml' ;;
        antigravity) printf 'hooks.json' ;;
        claude) printf 'settings.json' ;;
    esac
}

rules_link() {
    case "$1" in
        codex) printf 'AGENTS.md' ;;
        antigravity) printf 'GEMINI.md' ;;
        claude) printf 'CLAUDE.md' ;;
    esac
}

# The jq test of a manifest's shape: Claude's is the oldest and the strictest about matchers;
# agy accepts only the events it knows.
hooks_manifest_shape() {
    case "$1" in
        claude) printf '%s' '
      type == "object" and
      (.hooks | type == "array" and all(.[]; (
        .event | type == "string"
      ) and (
        .matcher | type == "string"
      ) and (
        .entries | type == "array" and all(.[]; (.script | type == "string"))
      ))) and
      ((.ignored // []) | type == "array" and all(.[]; type == "string"))
    ' ;;
        *)
            local event='(.event | type == "string" and length > 0)'
            [ "$1" != antigravity ] || event='(.event | IN("PreToolUse", "PostToolUse", "Stop", "SessionStart", "PreInvocation", "PostInvocation"))'
            printf '%s' '
      type == "object" and
      ((.hooks // []) | type == "array" and all(.[];
        type == "object" and
        '"$event"' and
        (.matcher | type == "string" or type == "null") and
        (.entries | type == "array" and all(.[]; type == "object" and (.script | type == "string" and length > 0)))
      )) and
      ((.ignored // []) | type == "array" and all(.[]; type == "string"))
    ' ;;
    esac
}

hook_name_ok() {
    case "$1" in
        ""|*/*|*..*|*[!A-Za-z0-9_.-]*) return 1 ;;
    esac
}

validate_hook_manifest() {
    local agent="$1" manifest hook failed=0 event label
    manifest="$(hooks_manifest "$agent")"
    if [ ! -f "$manifest" ]; then
        printf '[FAIL] agents/%s/hooks.manifest.json\n' "$agent"
        return 1
    fi
    if ! jq -e "$(hooks_manifest_shape "$agent")" "$manifest" >/dev/null; then
        printf '[FAIL] %s-hooks-manifest:shape\n' "$agent"
        return 1
    fi
    # Claude lists each hook once; the others list each hook with its event.
    local listing='.hooks[] | .event as $e | .entries[].script | [$e, .] | @tsv'
    [ "$agent" != claude ] || listing='[.hooks[].entries[].script] | unique[]'
    while IFS= read -r label; do
        hook="${label##*$'\t'}" event="${label%%$'\t'*}"
        [ -n "$hook" ] || continue
        [ "$hook" != "$event" ] && label="$event:$hook" || label="$hook"
        if ! hook_name_ok "$hook"; then
            printf '[FAIL] %s-hooks-manifest:invalid-name:%s\n' "$agent" "$hook"
            failed=1
        elif [ -x "$ROOT_DIR/common/hooks/$hook" ]; then
            printf '[OK] %s-hooks-manifest:%s\n' "$agent" "$label"
        else
            printf '[FAIL] %s-hooks-manifest:%s\n' "$agent" "$label"
            failed=1
        fi
    done < <(jq -r "$listing" "$manifest")
    while IFS= read -r hook; do
        [ -n "$hook" ] || continue
        if ! hook_name_ok "$hook"; then
            printf '[FAIL] %s-hooks-manifest:invalid-ignored-name:%s\n' "$agent" "$hook"
            failed=1
        elif [ -e "$ROOT_DIR/common/hooks/$hook" ]; then
            printf '[OK] %s-hooks-ignored:%s\n' "$agent" "$hook"
        else
            printf '[FAIL] %s-hooks-ignored:%s\n' "$agent" "$hook"
            failed=1
        fi
    done < <(jq -r '(.ignored // [])[]' "$manifest")
    local covered unclassified=0 hook_path
    covered="$(jq -r '.hooks[].entries[].script, (.ignored // [])[]' "$manifest")"
    for hook_path in "$ROOT_DIR"/common/hooks/*.py; do
        [ -e "$hook_path" ] || continue
        hook="$(basename "$hook_path")"
        if ! printf '%s\n' "$covered" | grep -Fxq "$hook"; then
            printf '[FAIL] %s-hooks-unclassified:%s - hooks か ignored に追加してください\n' "$agent" "$hook"
            unclassified=1
            failed=1
        fi
    done
    if [ "$unclassified" -eq 0 ]; then
        printf '[OK] %s-hooks-classified:all-common-hooks\n' "$agent"
    fi
    return "$failed"
}

render_codex_requirements_toml() {
    local output="$1"
    local prefix="$CONTAINER_CONFIG_DIR/common/hooks/"
    local manifest
    manifest="$(hooks_manifest codex)"
    {
        printf '[features]\nhooks = true\n\n[hooks]\nmanaged_dir = "%s"\n\n' "${prefix%/}"
        jq -rj --arg prefix "$prefix" '
            .hooks[] |
            . as $g |
            .event as $e |
            (
                "[[hooks." + $e + "]]\n" +
                (if (($g.matcher // "") != "") then "matcher = \"" + $g.matcher + "\"\n" else "" end) +
                "\n",
                (
                    $g.entries[] |
                    "[[hooks." + $e + ".hooks]]\ntype = \"command\"\ncommand = " +
                    (($prefix + "worker_hook.py " + $prefix + .script) | @json) +
                    "\ntimeout = 30\n\n"
                )
            )
        ' "$manifest"
    } > "$output"
}

# agy hooks.json: one named hook "agentrun". Tool events group handlers under a
# matcher; the other events take a flat handler list. Each handler goes through
# worker_hook.py, which translates agy's payload and answer for the shared hooks.
render_antigravity_hooks_json() {
    local output="$1"
    local prefix="$CONTAINER_CONFIG_DIR/common/hooks/"
    jq --arg prefix "$prefix" '
      def handler($event): {
        "type": "command",
        "command": ($prefix + "worker_hook.py --antigravity " + $event + " " + $prefix + .script),
        "timeout": 30
      };
      {agentrun: (
        .hooks | group_by(.event) | map(
          .[0].event as $event |
          {key: $event, value: (
            if ($event == "PreToolUse" or $event == "PostToolUse") then
              [.[] | {matcher: (.matcher // ""), hooks: [.entries[] | handler($event)]}]
            else
              [.[].entries[] | handler($event)]
            end)}
        ) | from_entries)}
    ' "$(hooks_manifest antigravity)" > "$output"
}

render_claude_settings_hooks() {
    local output="$1"
    jq '
      .hooks |
      group_by(.event) |
      map({
        key: .[0].event,
        value: [
          .[] | {
            matcher: .matcher,
            hooks: [
              .entries[] |
              {"type": "command", "command": ("~/.claude/hooks/" + .script)} +
              if .if then {"if": .if} else {} end
            ]
          }
        ]
      }) |
      from_entries
    ' "$(hooks_manifest claude)" > "$output"
}

# What sync-AGENT writes: Codex's and agy's whole file, or the "hooks" of Claude's settings.json.
render_hooks() {
    case "$1" in
        codex) render_codex_requirements_toml "$2" ;;
        antigravity) render_antigravity_hooks_json "$2" ;;
        claude) render_claude_settings_hooks "$2" ;;
    esac
}

command_sync_agent() {
    local agent="$1"; shift
    if [ "$#" -ne 0 ]; then
        printf 'sync-%s に引数は要りません\n' "$agent" >&2
        return 2
    fi
    if ! command -v jq >/dev/null 2>&1; then
        printf 'sync-%s には jq が必要です\n' "$agent" >&2
        return 1
    fi
    # Its [FAIL] lines say what is wrong; without them sync would stop with no reason given.
    if ! validate_hook_manifest "$agent" >&2; then
        printf 'agents/%s/hooks.manifest.json が不正なので、sync-%s を中止しました（上の [FAIL] を直してください。agentrun validate でも確かめられます）\n' "$agent" "$agent" >&2
        return 1
    fi
    local dir="$ROOT_DIR/agents/$agent" generated rules tmp settings_tmp
    generated="$(hooks_generated "$agent")" rules="$(rules_link "$agent")"
    # Callers use "command_sync_agent X || failed=1", where set -e does not apply inside the
    # function: each step checks itself, so a failed render or jq never replaces the tracked file.
    tmp="$(mktemp)" || { printf 'sync-%s: 一時ファイルを作れませんでした\n' "$agent" >&2; return 1; }
    if ! render_hooks "$agent" "$tmp" || [ ! -s "$tmp" ]; then
        rm -f "$tmp"
        printf 'sync-%s: hooks.manifest.json からフックを作れませんでした。agents/%s/%s は変えていません\n' \
            "$agent" "$agent" "$generated" >&2
        return 1
    fi
    if [ "$agent" = claude ]; then
        settings_tmp="$(mktemp)" || { rm -f "$tmp"; printf 'sync-claude: 一時ファイルを作れませんでした\n' >&2; return 1; }
        if ! jq --slurpfile h "$tmp" '.hooks = $h[0]' "$dir/settings.json" > "$settings_tmp" \
            || [ ! -s "$settings_tmp" ]; then
            rm -f "$tmp" "$settings_tmp"
            printf 'sync-claude: agents/claude/settings.json にフックを入れられませんでした（jq が失敗しました）。settings.json は変えていません\n' >&2
            return 1
        fi
        rm -f "$tmp"
        tmp="$settings_tmp"
    fi
    if ! chmod 0644 "$tmp" || ! mv "$tmp" "$dir/$generated"; then
        rm -f "$tmp"
        printf 'sync-%s: agents/%s/%s を置き換えられませんでした\n' "$agent" "$agent" "$generated" >&2
        return 1
    fi
    ln -sfnT ../../common/AGENTS.md "$dir/$rules" \
        || { printf 'sync-%s: agents/%s/%s のリンクを張れませんでした\n' "$agent" "$agent" "$rules" >&2; return 1; }
    ln -sfnT ../../common/skills "$dir/skills" \
        || { printf 'sync-%s: agents/%s/skills のリンクを張れませんでした\n' "$agent" "$agent" >&2; return 1; }
    if [ "$agent" = claude ]; then
        printf '[OK] agents/claude/hooks.manifest.json から agents/claude/settings.json のフックを作り直しました\n'
    else
        printf '[OK] agents/%s/hooks.manifest.json から agents/%s/%s を作り直しました\n' "$agent" "$agent" "$generated"
    fi
    printf '[OK] agents/%s/%s -> ../../common/AGENTS.md のリンクを張り直しました\n' "$agent" "$rules"
    printf '[OK] agents/%s/skills -> ../../common/skills のリンクを張り直しました\n' "$agent"
}

validate_sync() {
    local agent="$1" failed=0 tmp current generated rules
    local dir="$ROOT_DIR/agents/$agent"
    generated="$(hooks_generated "$agent")" rules="$(rules_link "$agent")"
    if validate_hook_manifest "$agent"; then
        printf '[OK] %s-hooks-manifest\n' "$agent"
    else
        failed=1
    fi
    tmp="$(mktemp)" current="$dir/$generated"
    render_hooks "$agent" "$tmp"
    if [ "$agent" = claude ]; then
        current="$(mktemp)"
        jq '.hooks' "$dir/settings.json" > "$current"
    fi
    if cmp -s "$tmp" "$current"; then
        printf '[OK] %s-hooks-generated:agents/%s/%s\n' "$agent" "$agent" "$generated"
    else
        printf '[FAIL] %s-hooks-generated:agents/%s/%s - agentrun sync-%s で直してください\n' "$agent" "$agent" "$generated" "$agent"
        failed=1
    fi
    rm -f "$tmp"
    [ "$agent" != claude ] || rm -f "$current"
    if [ "$(readlink "$dir/$rules" 2>/dev/null || true)" = "../../common/AGENTS.md" ]; then
        printf '[OK] %s-agents-link:agents/%s/%s\n' "$agent" "$agent" "$rules"
    else
        printf '[FAIL] %s-agents-link:agents/%s/%s - agentrun sync-%s で直してください\n' "$agent" "$agent" "$rules" "$agent"
        failed=1
    fi
    if [ "$(readlink "$dir/skills" 2>/dev/null || true)" = "../../common/skills" ]; then
        printf '[OK] %s-skills-link:agents/%s/skills\n' "$agent" "$agent"
    else
        printf '[FAIL] %s-skills-link:agents/%s/skills - agentrun sync-%s で直してください\n' "$agent" "$agent" "$agent"
        failed=1
    fi
    return "$failed"
}


is_remote_skill_source() {
    case "$1" in
        http://*|https://*|git@*|ssh://*|git://*|*.git) return 0 ;;
        *) return 1 ;;
    esac
}

command_skill_install() {
    local source_arg="" force=0
    local -a wanted=()
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --force) force=1; shift ;;
            -*) printf '知らないオプションです: %s\n' "$1" >&2; exit 2 ;;
            *)
                if [ -z "$source_arg" ]; then
                    source_arg="$1"
                else
                    wanted+=("$1")
                fi
                shift
                ;;
        esac
    done
    if [ -z "$source_arg" ]; then
        printf '使い方: agentrun skill-install SOURCE_DIR|GIT_URL [SKILL_NAME...] [--force]\n' >&2
        exit 2
    fi

    local source_dir tmp_clone=""
    if is_remote_skill_source "$source_arg"; then
        command -v git >/dev/null 2>&1 || {
            printf '[FAIL] %s を取得するには git が必要です\n' "$source_arg" >&2
            exit 1
        }
        tmp_clone="$(mktemp -d "${TMPDIR:-/tmp}/agentrun-skill-install.XXXXXX")"
        trap "rm -rf $(printf '%q' "$tmp_clone")" EXIT INT TERM
        printf '[..] %s を取得しています\n' "$source_arg"
        if ! git clone --depth 1 --quiet "$source_arg" "$tmp_clone"; then
            printf '[FAIL] git clone に失敗しました: %s\n' "$source_arg" >&2
            exit 1
        fi
        source_dir="$tmp_clone"
    else
        source_dir="$(cd "$source_arg" 2>/dev/null && pwd)" || {
            printf '[FAIL] スキルのフォルダがありません: %s\n' "$source_arg" >&2
            exit 1
        }
    fi
    local skills_dir="$source_dir/skills"
    [ -d "$skills_dir" ] || {
        printf '[FAIL] %s の下に skills/ フォルダがありません\n' "$source_dir" >&2
        exit 1
    }

    local -a candidates=()
    if [ "${#wanted[@]}" -gt 0 ]; then
        candidates=("${wanted[@]}")
    else
        while IFS= read -r d; do
            candidates+=("$(basename "$d")")
        done < <(find "$skills_dir" -mindepth 1 -maxdepth 1 -type d | sort)
    fi

    local installed=0 skipped=0 failed=0 name
    for name in "${candidates[@]}"; do
        local src="$skills_dir/$name"
        if [ ! -d "$src" ]; then
            printf '[FAIL] スキルが見つかりません: %s\n' "$name" >&2
            failed=1
            continue
        fi
        if [ ! -f "$src/SKILL.md" ]; then
            printf '[SKIP] %s - SKILL.md がありません\n' "$name"
            skipped=$((skipped + 1))
            continue
        fi
        local dest="$ROOT_DIR/common/skills/$name"
        if [ -e "$dest" ] && [ "$force" -ne 1 ]; then
            printf '[SKIP] %s - common/skills に既にあります（上書きするには --force）\n' "$name"
            skipped=$((skipped + 1))
            continue
        fi
        rm -rf "$dest"
        cp -r "$src" "$dest"
        printf '[OK] %s を追加しました\n' "$name"
        installed=$((installed + 1))
    done

    if [ -n "$tmp_clone" ]; then
        rm -rf "$tmp_clone"
        trap - EXIT INT TERM
    fi

    if [ "$installed" -gt 0 ]; then
        command_sync_agent claude || failed=1
        command_sync_agent codex || failed=1
        command_sync_agent antigravity || failed=1
    fi

    printf 'skill-install: 追加 %d 件、スキップ %d 件\n' "$installed" "$skipped"
    [ "$failed" -eq 0 ]
}

# check_line LABEL COMMAND...: prints "[OK] LABEL" when the command succeeds, else "[FAIL] LABEL" and fails.
check_line() {
    local label="$1"; shift
    if "$@"; then
        printf '[OK] %s\n' "$label"
    else
        printf '[FAIL] %s\n' "$label"
        return 1
    fi
}

json_ok() { jq empty "$1" >/dev/null 2>&1; }
jsonl_ok() { sed '/^[[:space:]]*$/d' "$1" | jq -c . >/dev/null 2>&1; }

command_validate() {
    local missing=0
    for path in \
        common/AGENTS.md \
        agents/claude/CLAUDE.md \
        agents/claude/settings.json \
        agents/claude/hooks.manifest.json \
        agents/codex/AGENTS.md \
        agents/codex/config.toml \
        agents/codex/hooks.manifest.json \
        agents/codex/requirements.toml \
        agents/antigravity/GEMINI.md \
        agents/antigravity/settings.json \
        agents/antigravity/settings.assist.json \
        agents/antigravity/settings.experiment.json \
        agents/antigravity/hooks.manifest.json \
        agents/antigravity/hooks.json \
        agents/antigravity/statusline.sh \
        runtime/apptainer/base-system.def \
        runtime/agentrun/sessions.py \
        runtime/agentrun/run_settings.py \
        runtime/agentrun/common_util.py \
        runtime/agentrun/inbox.py \
        runtime/agentrun/review_inputs.py \
        runtime/agentrun/history.py \
        runtime/agentrun/history_export.py \
        runtime/agentrun/history_index.py \
        runtime/agentrun/obsidian_note.py \
        runtime/agentrun/history_schedule.py \
        runtime/agentrun/active.py \
        runtime/agentrun/review_view.py \
        runtime/agentrun/review_hook.py \
        runtime/agentrun/overlap.py \
        runtime/agentrun/hold.py \
        runtime/agentrun/backend.py \
        runtime/agentrun/lib/basics.sh \
        runtime/agentrun/lib/container.sh \
        runtime/agentrun/lib/checks.sh \
        runtime/agentrun/lib/launch.sh \
        runtime/agentrun/lib/commands.sh \
        runtime/backends/slurm/backend.sh \
        runtime/backends/slurm/hold.py \
        runtime/backends/slurm/overlap.py \
        runtime/backends/slurm/interactive-runner.py \
        runtime/backends/slurm/slurm_util.py \
        runtime/backends/slurm/slurm_history.py \
        runtime/backends/slurm/ps.py \
        runtime/backends/slurm/wizard.sh \
        runtime/backends/local/backend.sh \
        runtime/backends/local/local_session.py \
        runtime/backends/local/ps.py \
        runtime/backends/local/wizard.sh \
        runtime/agentrun/auth_sync.py \
        runtime/agentrun/agent-review \
        runtime/agentrun/agent_cli.py \
        runtime/agentrun/review.py \
        runtime/agentrun/review_launch.py \
        runtime/agentrun/review_mcp.py \
        runtime/agentrun/review_snapshot.py \
        common/skills/cross-review/SKILL.md \
        runtime/agentrun/wizard.sh \
        runtime/agentrun/wizard_tools.sh \
        runtime/agentrun/run_menu.py \
        runtime/agentrun/wizard-state.py \
        runtime/agentrun/templates.py \
        runtime/agentrun/path-input.py \
        runtime/agentrun/install-agent.sh \
        runtime/agentrun/interactive-runner.py \
        runtime/agentrun/terminal-session.py \
        runtime/agentrun/vendor/pyte/__init__.py \
        runtime/agentrun/vendor/wcwidth/__init__.py \
        runtime/agentrun/process-cleanup.sh \
        runtime/agentrun/node-scratch.sh \
        runtime/gh-broker/gh_broker.py \
        runtime/gh-broker/git_bridge.py \
        runtime/gh-broker/git-remote-agentrun \
        runtime/agentrun/agentrun.bash
    do
        check_line "$path" test -e "$ROOT_DIR/$path" || missing=1
    done
    for profile in $PROFILES; do
        local profile_path="$ROOT_DIR/profiles/$profile.yaml"
        if check_line "profiles/$profile.yaml" test -e "$profile_path"; then
            for key in "name:" "resources:" "outputs:" "policy:"; do
                check_line "profiles/$profile.yaml:$key" grep -q "^$key" "$profile_path" || missing=1
            done
        else
            missing=1
        fi
    done
    for hook in "$ROOT_DIR"/common/hooks/*; do
        [ -e "$hook" ] || continue
        check_line "executable:${hook#$ROOT_DIR/}" test -x "$hook" || missing=1
    done
    if command -v jq >/dev/null 2>&1; then
        while IFS= read -r json_file; do
            check_line "json:${json_file#$ROOT_DIR/}" json_ok "$json_file" || missing=1
        done < <(find "$ROOT_DIR/agents" -name '*.json' -type f)
    else
        printf '[FAIL] jq:not-found - jq がないので JSON を検証できません\n'
        missing=1
    fi
    while IFS= read -r toml_file; do
        check_line "toml-shape:${toml_file#$ROOT_DIR/}" grep -Eq '^\[.+\]' "$toml_file" || missing=1
    done < <(find "$ROOT_DIR/agents" "$ROOT_DIR/tests" -name '*.toml' -type f)
    while IFS= read -r link; do
        check_line "symlink:${link#$ROOT_DIR/}" test -e "$link" || missing=1
    done < <(find "$ROOT_DIR" \
        -path "$ROOT_DIR/.git" -prune -o \
        -path "$ROOT_DIR/.agent-runs" -prune -o \
        -type l -print)
    validate_sync claude || missing=1
    validate_sync codex || missing=1
    validate_sync antigravity || missing=1
    return "$missing"
}

# Nested `apptainer exec` inside the capsule needs three things at once: the host
# device, the shared libraries squashfuse_ll links against, and the --allow-fuse
# bind that lets the capsule see the device. Report all three, never fail the run
# on them — plenty of capsules never nest a container.
check_fuse_support() {
    local image="$ROOT_DIR/runtime/apptainer/base-system.sif"
    if [ -e "$FUSE_DEVICE" ]; then
        printf '[OK] fuse:%s - %s\n' "$FUSE_DEVICE" "$(ls -l "$FUSE_DEVICE" | awk '{print $1}')"
    else
        printf '[WARN] fuse:%s - このホストにありません。これがないノードでは、コンテナ内の apptainer が失敗します\n' "$FUSE_DEVICE"
        return 0
    fi
    if ! command -v apptainer >/dev/null 2>&1 || [ ! -e "$image" ]; then
        printf '[WARN] fuse:image-libs - このホストに apptainer と base-system.sif がないので確認できません\n'
        return 0
    fi
    local missing="" lib libraries
    libraries="$(apptainer exec "$image" ldconfig -p 2>/dev/null)"  # one container start for both
    for lib in libfuse3 liblzo2; do
        if ! grep -q "$lib" <<< "$libraries"; then
            missing="${missing:+$missing }$lib"
        fi
    done
    if [ -n "$missing" ]; then
        printf '[WARN] fuse:image-libs - base-system.sif にありません: %s（イメージを作り直してください。runtime/apptainer/base-system.def を参照）\n' "$missing"
    else
        printf '[OK] fuse:image-libs - base-system.sif に libfuse3 と liblzo2 があります\n'
    fi
}

# Secrets are optional, so nothing here fails the doctor run.
check_secrets_file() {
    local file="${AGENTRUN_SECRETS_FILE:-$DEFAULT_SECRETS_FILE}" keys
    if [ ! -f "$file" ]; then
        printf '[WARN] secrets:file - %s がありません。秘密情報は渡しません（雛形: %s）\n' "$file" "$SECRETS_TEMPLATE"
        return 0
    fi
    if secrets_file_mode_ok "$file"; then
        printf '[OK] secrets:permissions - %s\n' "$(stat -c '%a' "$file")"
    else
        printf '[WARN] secrets:permissions - %s をグループや他人が読めます。chmod 600 %s を実行してください\n' "$file" "$file"
    fi
    keys="$(secret_keys_csv "$file")"
    printf '[OK] secrets:keys - %s\n' "${keys:-（設定なし）}"
    if path_is_within "$file" "$PWD"; then
        printf '[WARN] secrets:visibility - %s は今のディレクトリの中にあります。既定の --repo . で起動すると /workspace から見えてしまいます\n' "$file"
    fi
    return 0
}

check_gh_broker() {
    local file="$DEFAULT_GH_ENV_FILE"
    if [ ! -f "$file" ] || ! file_sets_key "$file" GH_TOKEN; then
        printf '[WARN] gh-broker:disabled - %s に GH_TOKEN がありません\n' "$file"
    elif secrets_file_mode_ok "$file"; then
        printf '[OK] gh-broker:token - %s (%s)\n' "$file" "$(stat -c '%a' "$file")"
    else
        printf '[WARN] gh-broker:permissions - %s をグループや他人が読めます。chmod 600 %s を実行してください\n' "$file" "$file"
    fi
    if [ -f "$file" ] && file_sets_key "$file" GH_TOKEN; then
        if file_sets_key "$file" GH_BROKER_REPOS; then
            printf '[OK] gh-broker:repos - %s\n' "$(sed -nE 's/^[[:space:]]*(export[[:space:]]+)?GH_BROKER_REPOS=//p' "$file" | tail -n 1)"
        else
            printf '[WARN] gh-broker:repos - GH_BROKER_REPOS がありません。トークンで触れるすべてのリポジトリが操作の対象になります\n'
        fi
    fi
    local secrets="${AGENTRUN_SECRETS_FILE:-$DEFAULT_SECRETS_FILE}"
    if [ -f "$secrets" ] && file_sets_key "$secrets" GH_TOKEN; then
        printf '[WARN] gh-broker:bypass - %s に GH_TOKEN があり、エージェントにトークンがそのまま渡ります。%s に移してください\n' "$secrets" "$file"
    fi
    return 0
}

command_doctor() {
    local agent="$DEFAULT_AGENT" all=0 gpus=0 failed=0
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --agent) need_value "$1" "$#"; require_supported_agent "$2" || return $?; agent="$2"; shift 2 ;;
            --all) all=1; shift ;;
            --gpus) need_value "$1" "$#"
                [[ "$2" =~ ^[0-9]+$ ]] || { printf -- '--gpus は 0 以上の整数で指定してください: %s\n' "$2" >&2; return 2; }
                gpus="$((10#$2))"; shift 2 ;;
            *) shift ;;
        esac
    done
    local DOCTOR_FAILED=0
    backend_doctor_tools
    [ "$DOCTOR_FAILED" -eq 0 ] || failed=1
    if [ "$all" -eq 1 ]; then
        command_agents
    else
        command_agents | grep -E "(^使えるエージェント| $agent[[:space:]])" || true
    fi
    if [ "$all" -eq 1 ]; then
        for auth_agent in "${SUPPORTED_AGENTS[@]}"; do
            check_agent_auth "$auth_agent" || failed=1
        done
    else
        check_agent_auth "$agent" || failed=1
    fi
    if [ -e "$ROOT_DIR/runtime/apptainer/base-system.sif" ]; then
        printf '[OK] image:base-system.sif\n'
    else
        printf '[FAIL] image:base-system.sif - まだ作られていません\n'
        failed=1
    fi
    check_fuse_support || true
    check_secrets_file || true
    check_gh_broker || true
    check_line "writable:$PWD/.agent-runs" test -w "$PWD" || failed=1
    if [ "$gpus" -gt 0 ]; then
        DOCTOR_FAILED=0
        backend_doctor_gpu
        [ "$DOCTOR_FAILED" -eq 0 ] || failed=1
    fi
    if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        printf '[OK] git:repo\n'
        printf '[OK] git:branch - %s\n' "$(git branch --show-current 2>/dev/null || true)"
        if git diff --quiet --ignore-submodules -- 2>/dev/null; then
            printf '[OK] git:worktree-clean\n'
        else
            printf '[WARN] git:worktree-dirty\n'
        fi
    else
        printf '[FAIL] git:repo - git のリポジトリの中ではありません\n'
        failed=1
    fi
    return "$failed"
}
