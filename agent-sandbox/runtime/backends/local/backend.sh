# The local backend of agentrun: sessions start on this machine with apptainer, without Slurm.
# Sourced by runtime/agentrun/agentrun when the backend is local (see runtime/agentrun/backend.py);
# it defines the same backend_* functions as runtime/backends/slurm/backend.sh.
#
# Resource options (--mem, --cpus, --time, --gpus count) are recorded but not enforced; --gpus N
# (N >= 1) makes the GPUs visible with --nv. --partition, --overlap and hold jobs belong to Slurm.

BACKEND_STOP_WAIT=450  # tenths of a second: the runner stops the session like Slurm's KillWait (30 s)
LOCAL_SESSION="$ROOT_DIR/runtime/backends/local/local_session.py"

backend_label() { printf 'ローカル（このマシンで直接起動）\n'; }

backend_check_options() {
    if [ -n "${OVERLAP_JOB:-}" ]; then
        printf -- '--overlap は Slurm のジョブに重ねるための指定で、ローカル版（このマシンで直接起動）では使えません\n' >&2
        return 2
    fi
}

# Nothing to choose: the session runs here.
backend_prepare() { return 0; }

backend_resources() {
    local mem="$1" cpus="$2" gpus="$3" time_limit="$4"
    printf 'this machine (local backend, no Slurm); mem=%s, cpus=%s, time=%s are requested but not enforced; gpus=%s\n' \
        "$mem" "$cpus" "$time_limit" "$gpus"
}

# --nv, and on WSL the GPU device and the driver's libraries, which live outside --nv's search.
backend_gpu_flags() {
    [ "$1" -gt 0 ] || return 0
    printf ' --nv'
    if [ -e /dev/dxg ] && [ -d /usr/lib/wsl/lib ]; then
        printf ' --bind /dev/dxg:/dev/dxg --bind /usr/lib/wsl:/usr/lib/wsl:ro'
    fi
}

# Nothing to record per job: live/local_job.json is written by local_session.py.
backend_job_lines() { return 0; }

backend_container_env() {
    printf 'export APPTAINERENV_AGENTRUN_BACKEND=local\n'
    if [ "${1:-0}" -gt 0 ] && [ -e /dev/dxg ] && [ -d /usr/lib/wsl/lib ]; then
        # The CUDA image's own library path, with WSL's driver libraries first.
        printf 'export APPTAINERENV_LD_LIBRARY_PATH=/usr/lib/wsl/lib:/usr/local/nvidia/lib:/usr/local/nvidia/lib64\n'
    fi
}

# The batch wrapper starts as a plain script (no #SBATCH lines).
backend_batch_header() {
    printf '#!/usr/bin/env bash\n# agentrun batch run (local backend): started by local_session.py detach on this machine.\n'
}

backend_smoke_header() {
    printf '#!/usr/bin/env bash\n# agentrun smoke test (local backend): runs on this machine.\n'
}

backend_smoke_note() { printf 'submit.sbatch runs on this machine (local backend) to complete this smoke test'; }

backend_smoke_submit() {
    local run_dir="$1" rc=0
    bash "$run_dir/submit.sbatch" >"$run_dir/live/slurm.out" 2>"$run_dir/live/slurm.err" || rc=$?
    printf 'smoke-test をこのマシンで実行しました（exit=%s）。結果: %s\n' "$rc" "$run_dir/live/status.json"
    return "$rc"
}

backend_run_interactive() {
    local run_dir="$1" repo_abs="$2"
    # The scripts run only as write_plan wrote them (runtime/agentrun/lib/run_checked.sh).
    run_interactive_session "$run_dir" "$repo_abs" "このマシン（ローカル版）" \
        python3 "$LOCAL_SESSION" run "$run_dir" -- \
        bash "$ROOT_DIR/runtime/agentrun/lib/run_checked.sh" "$EXEC_SHA256" "$run_dir/apptainer_exec.sh"
}

backend_submit() {
    python3 "$LOCAL_SESSION" detach "$1" -- bash "$ROOT_DIR/runtime/agentrun/lib/run_checked.sh" "$SUBMIT_SHA256" "$1/submit.sbatch"
}

backend_prepared_note() {
    printf '認証情報はまだ配置していません。--submit を付けて実行すると、起動の前に配置します\n'
}

backend_dry_run_launch() {
    local mode="$1"
    if [ "$mode" = assist ] && [ "$SUBMIT" -eq 0 ]; then
        printf 'launch_method: local (interactive, on this machine)\n'
    else
        printf 'launch_method: local batch (detached on this machine; logs in live/slurm.out and live/slurm.err)\n'
    fi
    printf 'resources: mem=%s, cpus=%s, time=%s recorded, not enforced; gpus=%s\n' \
        "${MEM:-$(profile_mem "$mode")}" "${CPUS:-$(profile_cpus "$mode")}" "$TIME_LIMIT" "$GPUS"
}

backend_node_scratch_note() { printf '(if directory exists on this machine)'; }

backend_resume_resources() {
    local mode="$1"
    printf '  メモリ / CPU / 制限時間: %q / %q / %q（ローカル版では上限をかけません）\n  GPU: %q\n' \
        "${MEM:-$(profile_mem "$mode")}" "${CPUS:-$(profile_cpus "$mode")}" "$TIME_LIMIT" "$GPUS" >&2
}

backend_resume_note() {
    printf '  このマシン（ローカル版）で対話再開します。\n' >&2
}

backend_doctor_tools() {
    local cmd
    printf '[OK] backend:local - %s\n' "${BACKEND_REASON:-}"
    for cmd in apptainer jq python3 setsid flock; do
        if command -v "$cmd" >/dev/null 2>&1; then
            printf '[OK] command:%s - %s\n' "$cmd" "$(command -v "$cmd")"
        else
            printf '[FAIL] command:%s - 見つかりません\n' "$cmd"
            DOCTOR_FAILED=1
        fi
    done
    if command -v uv >/dev/null 2>&1; then
        printf '[OK] command:uv - %s\n' "$(command -v uv)"
    else
        printf '[WARN] command:uv - このマシンにはありません（イメージの中にあれば問題ありません）\n'
    fi
    # Building the image without root maps the user's /etc/subuid range, which needs newuidmap.
    if grep -q "^$(id -un):" /etc/subuid 2>/dev/null && ! command -v newuidmap >/dev/null 2>&1; then
        printf '[WARN] command:newuidmap - ありません。イメージを作る（build-images.sh --run）には sudo apt install uidmap が要ります\n'
    fi
    if [ -r /proc/sys/user/max_user_namespaces ] && [ "$(cat /proc/sys/user/max_user_namespaces)" -eq 0 ]; then
        printf '[FAIL] userns - ユーザー名前空間が無効です（/proc/sys/user/max_user_namespaces が 0）\n'
        DOCTOR_FAILED=1
    elif [ "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns 2>/dev/null || echo 0)" = 1 ]; then
        printf '[WARN] userns - AppArmor が非特権のユーザー名前空間を制限しています（apptainer が失敗するときは管理者に相談してください）\n'
    else
        printf '[OK] userns\n'
    fi
}

backend_doctor_gpu() {
    if command -v nvidia-smi >/dev/null 2>&1 || [ -x /usr/lib/wsl/lib/nvidia-smi ]; then
        printf '[OK] gpu:nvidia-smi - %s\n' "$(command -v nvidia-smi || printf '/usr/lib/wsl/lib/nvidia-smi')"
    else
        printf '[FAIL] gpu:nvidia-smi - 見つかりません\n'
        DOCTOR_FAILED=1
    fi
}

backend_hold() {
    case "${1:-}" in
        -h|--help) usage; return 0 ;;
    esac
    printf '確保ジョブ（agentrun hold）は Slurm のための機能で、ローカル版（このマシンで直接起動）では使いません。\n' >&2
    printf 'このマシンでは、セッションをいくつでも並べて起動できます（止めるのは agentrun stop RUN）。\n' >&2
    return 2
}

backend_stop() { python3 "$LOCAL_SESSION" stop "$1"; }

# The wizard's steps that belong to this backend.
source "$ROOT_DIR/runtime/backends/local/wizard.sh"
