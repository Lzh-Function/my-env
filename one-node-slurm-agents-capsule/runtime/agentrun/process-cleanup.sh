_agentrun_cleanup_home() {
    local run_dir="$1" attempt
    # Keep mutable CLI preferences before removing the credential-bearing HOME.
    python3 "$(dirname "${BASH_SOURCE[0]}")/run_settings.py" capture "$run_dir" \
        2>>"$run_dir/live/home_cleanup.log" || \
        printf 'warning: could not save CLI settings; see live/home_cleanup.log\n' >&2
    # On the host (AGENTRUN_HOME_CLEANUP_DETACH=1, the interactive launcher): a home full of caches
    # (uv, torch) can take minutes to delete on a shared file system. It is renamed out of the way at
    # once (the run no longer counts as live) and deleted by an rm in a session of its own, which the
    # caller's 15-second timeout does not kill; after a short wait it goes on in the background.
    # Never inside a job: the step's end would kill that rm half-way.
    if [ "${AGENTRUN_HOME_CLEANUP_DETACH:-}" = 1 ]; then
        _agentrun_cleanup_home_detached "$run_dir"
        return
    fi
    # NFS silly-renamed files can remain briefly after the job exits. Preserve
    # rm diagnostics and retry, inside the caller's existing 15-second timeout.
    for attempt in {1..5}; do
        if rm -rf -- "$run_dir/home" 2>>"$run_dir/live/home_cleanup.log"; then
            return 0
        fi
        printf 'home cleanup attempt %s failed\n' "$attempt" >> "$run_dir/live/home_cleanup.log"
        [ "$attempt" -eq 5 ] || sleep 0.5
    done
    return 1
}

_agentrun_cleanup_home_detached() {
    local run_dir="$1" trash="$1/.home-removing" log="$1/live/home_cleanup.log" pid attempt waited rc
    if [ -e "$run_dir/home" ] || [ -L "$run_dir/home" ]; then
        [ ! -e "$trash" ] && [ ! -L "$trash" ] || trash="$trash.$$"
        if ! mv -T -- "$run_dir/home" "$trash" 2>>"$log"; then
            printf 'home rename failed; removing it in place\n' >> "$log"
            trash="$run_dir/home"
        fi
    elif [ ! -e "$trash" ]; then
        return 0
    fi
    for attempt in {1..5}; do
        # Also what an earlier background rm left (.home-removing.*). rm -rf never follows links.
        # Its output away from the caller's terminal or pipe, which it would otherwise hold open.
        setsid rm -rf -- "$trash" "$run_dir/.home-removing" "$run_dir"/.home-removing.* </dev/null >/dev/null 2>>"$log" &
        pid=$!
        for waited in {1..40}; do
            kill -0 "$pid" 2>/dev/null || break
            sleep 0.2
        done
        if kill -0 "$pid" 2>/dev/null; then
            printf 'home is large: removing %s goes on in the background (pid %s)\n' "$trash" "$pid" >> "$log"
            return 0
        fi
        rc=0
        wait "$pid" || rc=$?
        [ "$rc" -ne 0 ] || return 0
        printf 'home cleanup attempt %s failed\n' "$attempt" >> "$log"
        [ "$attempt" -eq 5 ] || sleep 0.5
    done
    # Left as home, where agentrun and the person look for it (the run still counts as live).
    if [ "$trash" != "$run_dir/home" ] && [ ! -e "$run_dir/home" ]; then
        mv -T -- "$trash" "$run_dir/home" 2>>"$log" || true
    fi
    return 1
}

# After the home: the view of the repository's runs folders (run_views.py, RUN/.runs-view) is only
# empty folders the container used as mount points, of no use afterwards. Never follows a link.
_agentrun_cleanup_views() {
    local views="$1/.runs-view"
    [ -d "$views" ] && [ ! -L "$views" ] || return 0
    find "$views" -depth -type d -empty -delete 2>/dev/null || true
}

# host/compute nodeの補助processを、終了codeを保って有限時間で停止する。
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
