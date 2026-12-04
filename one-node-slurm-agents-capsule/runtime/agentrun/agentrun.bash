# Bash completion for host paths. Source this file, or use bash-completion's
# ~/.local/share/bash-completion/completions/agentrun loader.

_agentrun_unquote_path() {
    # COMP_WORDS retains shell quoting. Decode it without eval or expansion.
    local text="$1" state='' char next i
    REPLY=''
    for ((i=0; i<${#text}; i++)); do
        char="${text:i:1}"
        case "$state" in
            single)
                if [ "$char" = "'" ]; then state=''; else REPLY+="$char"; fi ;;
            double)
                case "$char" in
                    '"') state='' ;;
                    '\')
                        next="${text:i+1:1}"
                        case "$next" in '$'|'`'|'"'|'\') REPLY+="$next"; i=$((i+1)) ;; *) REPLY+="$char" ;; esac ;;
                    *) REPLY+="$char" ;;
                esac ;;
            *)
                case "$char" in
                    "'") state=single ;;
                    '"') state=double ;;
                    '\') i=$((i+1)); REPLY+="${text:i:1}" ;;
                    *) REPLY+="$char" ;;
                esac ;;
        esac
    done
}

_agentrun_complete() {
    COMPREPLY=()
    local current="${COMP_WORDS[COMP_CWORD]}" previous="${COMP_WORDS[COMP_CWORD-1]:-}" REPLY candidate
    # agentrun quick-start: its options, and the overseer's agent.
    if [ "${COMP_WORDS[1]:-}" = quick-start ] && [ "$COMP_CWORD" -ge 2 ]; then
        case "$previous" in
            --overseer) mapfile -t COMPREPLY < <(compgen -W 'claude codex antigravity' -- "$current") ;;
            --partition|--time) ;;
            *) [[ "$current" != -* ]] || mapfile -t COMPREPLY < <(compgen -W '--partition --time --overseer --no-overseer
                --group --no-group --new --continue --save --save-only --yes --no-attach --help' -- "$current") ;;
        esac
        return 0
    fi
    case "$previous" in
        --bind|--repo|--goal) ;;
        *) return 0 ;;
    esac
    _agentrun_unquote_path "$current"
    # --bind SRC:DST:OPTIONS: only SRC names a host path.
    if [ "$previous" = --bind ] && [[ "$REPLY" == *:* ]]; then return 0; fi
    case "$REPLY" in '~') REPLY="$HOME/" ;; '~/'*) REPLY="$HOME/${REPLY:2}" ;; esac
    compopt -o filenames -o nospace
    while IFS= read -r candidate; do
        COMPREPLY+=("$candidate")
    done < <(compgen -f -- "$REPLY")
}

complete -o default -F _agentrun_complete agentrun
