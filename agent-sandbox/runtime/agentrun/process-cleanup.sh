# host/compute nodeの補助processを、終了codeを保って有限時間で停止する。

# A log in the run folder the host may append to after a session: the path when it is a regular
# file (or not there yet) in a real folder, else /dev/null. The agent could leave a link, a folder
# or a fifo at the name: a redirection to a folder fails and skips its command, one to a fifo
# waits forever, one through a link writes elsewhere.
_agentrun_log_path() {
    local path="$1" folder
    folder="$(dirname -- "$path")"
    if [ -L "$folder" ] || [ ! -d "$folder" ] || [ -L "$path" ] || { [ -e "$path" ] && [ ! -f "$path" ]; } \
        || ! { : >> "$path"; } 2>/dev/null; then
        printf '/dev/null\n'
    else
        printf '%s\n' "$path"
    fi
}

_agentrun_cleanup_home() {
    local run_dir="$1" attempt log
    # The credential-bearing HOME is removed even when the log cannot be written (live/ gone,
    # a link, a folder or a fifo at its name, a full disk): a failed redirection would skip the
    # command itself, and a fifo would hold it until the caller's timeout.
    log="$(_agentrun_log_path "$run_dir/live/home_cleanup.log")"
    # Keep mutable CLI preferences before removing the credential-bearing HOME.
    python3 "$(dirname "${BASH_SOURCE[0]}")/run_settings.py" capture "$run_dir" \
        2>>"$log" || \
        printf 'warning: could not save CLI settings; see live/home_cleanup.log\n' >&2
    # The view of the repository's runs folders (run_views.py): empty folders, of no use afterwards.
    if [ -d "$run_dir/.runs-view" ] && [ ! -L "$run_dir/.runs-view" ]; then
        find "$run_dir/.runs-view" -depth -type d -empty -delete 2>/dev/null || true
    fi
    # NFS silly-renamed files can remain briefly after the job exits. Preserve
    # rm diagnostics and retry, inside the caller's existing 15-second timeout.
    for attempt in {1..5}; do
        if rm -rf -- "$run_dir/home" 2>>"$log"; then
            return 0
        fi
        printf 'home cleanup attempt %s failed\n' "$attempt" >> "$log"
        [ "$attempt" -eq 5 ] || sleep 0.5
    done
    return 1
}

_agentrun_stop_process() {
    local pid="$1" label="$2" attempt
    kill -TERM "$pid" 2>/dev/null || true
    for attempt in {1..50}; do
        if ! kill -0 "$pid" 2>/dev/null; then
            wait "$pid" 2>/dev/null
            return $?
        fi
        sleep 0.1 200>&-
    done
    printf '%sが5秒以内に終了しないため、強制停止します。\n' "$label" >&2
    kill -KILL "$pid" 2>/dev/null || true
    # Reap a killed child before returning, so Bash cannot report its death
    # during a later command. Keep the wait bounded for uninterruptible I/O.
    for attempt in {1..20}; do
        if ! kill -0 "$pid" 2>/dev/null; then
            wait "$pid" 2>/dev/null || true
            return 124
        fi
        sleep 0.05 200>&-
    done
    return 124
}
