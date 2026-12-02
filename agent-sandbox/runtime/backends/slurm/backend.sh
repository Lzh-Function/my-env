# The Slurm backend of agentrun: sessions start as Slurm jobs or steps (srun --pty, sbatch),
# optionally inside a hold job or another running job of the user's (--overlap).
# Sourced by runtime/agentrun/agentrun when the backend is slurm; every backend defines the
# backend_* functions below (see runtime/backends/local/backend.sh for the other one).

BACKEND_STOP_WAIT=100  # tenths of a second the launcher waits for the runner after a signal

slurm_partition_args() {
    local partition="${1-${AGENTRUN_SLURM_PARTITION:-}}"
    [ -n "$partition" ] || return 0
    printf '#SBATCH --partition=%s\n' "$partition"
}

srun_partition_args() {
    local partition="${1-${AGENTRUN_SLURM_PARTITION:-}}"
    [ -n "$partition" ] || return 0
    printf ' --partition=%s' "$partition"
}

slurm_log_directives() {
    # SBATCH parses its own arguments; do not use Bash's $'...' quoting here.
    local path="$1"
    path="${path//\\/\\\\}"
    path="${path//\"/\\\"}"
    printf '#SBATCH --output="%s/live/slurm.out"\n' "$path"
    printf '#SBATCH --error="%s/live/slurm.err"\n' "$path"
}

# A step started with `srun --jobid --overlap` lives inside the running job's
# allocation: CPU and GPU counts come from that job, and its end stops the step.
# Repository, mounts, secrets and agent settings remain those of this run.
apply_overlap_job() {
    local fields
    fields="$(overlap_tool info "$OVERLAP_JOB")" || return $?
    local -a info
    mapfile -t info <<< "$fields"
    CPUS="${info[1]}" GPUS="${info[2]}" PARTITION="${info[3]}"
    OVERLAP_SUMMARY="Slurm job $OVERLAP_JOB${info[7]:+ (${info[7]})} on ${info[4]}: cpus=${info[1]}, gpus=${info[2]}, partition=${info[3]}, time limit=${info[5]}, elapsed=${info[6]}"
    printf 'overlap: %s の割り当て内で起動します。CPU・メモリ・GPU・制限時間はそのジョブと共有します。\n' "$OVERLAP_SUMMARY" >&2
}

require_overlap_launch() {
    [ -n "$OVERLAP_JOB" ] || return 0
    [ "$1" != assist ] || [ "$SUBMIT" -eq 1 ] || return 0
    # A batch run can join a hold job: the hold job starts it as a step.
    if [ "$SUBMIT" -eq 1 ] && hold_tool is-holder "$OVERLAP_JOB" 2>/dev/null; then
        HOLD_JOB="$OVERLAP_JOB" OVERLAP_JOB=""
        return 0
    fi
    printf -- '--overlap は対話式の assist と resume で使えます。--submit と使えるのは確保ジョブ（agentrun hold）だけです\n' >&2
    return 2
}

# While a hold job exists, launches go into it unless --no-hold or --overlap says otherwise.
# kind: interactive (the hold job must be running) or batch (it may still wait for its node).
choose_holder() {
    local kind="$1" fields rc=0 errors
    [ -z "$OVERLAP_JOB" ] && [ -z "$HOLD_JOB" ] && [ "$NO_HOLD" -eq 0 ] || return 0
    command -v squeue >/dev/null 2>&1 || return 0
    local -a args=(select)
    [ -z "$PARTITION" ] || args+=(--partition "$PARTITION")
    [ "$kind" = interactive ] || args+=(--any)
    errors="$(mktemp)" || return $?
    fields="$(hold_tool "${args[@]}" 2>"$errors")" || rc=$?
    case "$rc" in
        0)
            local -a info
            mapfile -t info <<< "$fields"
            if [ "$kind" = interactive ]; then OVERLAP_JOB="${info[0]}"
            else HOLD_JOB="${info[0]}" HOLD_FIELDS="$fields"; fi  # apply_hold_job reuses the fields
            printf '確保ジョブ %s に載せます（専用のジョブで動かすときは --no-hold）\n' "${info[0]}" >&2 ;;
        3) ;;
        4) printf '確保ジョブが複数あります。--overlap JOBID で選ぶか、--no-hold で専用のジョブにしてください:\n' >&2
           sed 's/^/  /' "$errors" >&2 ;;
        5) printf '確保ジョブがまだ割り当て待ちです。動き始めてから起動するか（agentrun hold status）、--no-hold で専用のジョブにしてください:\n' >&2
           sed 's/^/  /' "$errors" >&2 ;;
        *) printf '確保ジョブを確認できませんでした（専用のジョブで起動します）: %s\n' "$(tr '\n' ' ' < "$errors")" >&2; rc=3 ;;
    esac
    rm -f "$errors"
    case "$rc" in 0|3) return 0 ;; *) return 2 ;; esac
}

# An interactive session in a hold job is noted in the hold job's folder, so the dispatcher on
# the node can list it in the job's comment. Only a convenience: never stop the launch over it.
note_hold_member() {
    [ -n "$OVERLAP_JOB" ] || return 0
    hold_tool join "$OVERLAP_JOB" "$1" 2>/dev/null || true
}

# A batch run in a hold job shares the hold job's resources, like an overlapping session.
apply_hold_job() {
    local fields="${HOLD_FIELDS:-}"
    # choose_holder already printed the same fields as `info` for the job it picked.
    [ "${fields%%$'\n'*}" = "$HOLD_JOB" ] || { fields="$(hold_tool info "$HOLD_JOB")" || return $?; }
    local -a info
    mapfile -t info <<< "$fields"
    CPUS="${info[3]}" GPUS="${info[4]}" PARTITION="${info[2]}"
    OVERLAP_SUMMARY="hold job $HOLD_JOB: cpus=${info[3]}, gpus=${info[4]}, partition=${info[2]}, time limit=${info[5]}"
    printf '確保ジョブ %s の中で実行します。CPU・メモリ・GPU・制限時間は確保ジョブのものを、ほかのセッションと共有します。\n' "$HOLD_JOB" >&2
}

# The original session usually holds this repository's lock; refuse before
# creating a run directory rather than after the step has been requested.
require_overlap_repo() {
    [ -n "$OVERLAP_JOB" ] || return 0
    if repo_lock_busy "$1"; then
        printf 'このリポジトリ（%s）では既に agentrun が動いています。overlap では別のリポジトリか git worktree を --repo に指定してください。\n' "$1" >&2
        return 1
    fi
}

# Fills SRUN_ARGS for an interactive launch in a new or an existing allocation. With a run
# name, the job or step is named after it (squeue --steps and sacct show which session it is).
interactive_srun_args() {
    local mode="$1" name="${2:+agentrun-$2}"
    if [ -n "$OVERLAP_JOB" ]; then
        SRUN_ARGS=("--jobid=$OVERLAP_JOB" "--overlap" "--nodes=1" "--ntasks=1" "--cpus-per-task=$CPUS" "--pty")
        [ -z "$name" ] || SRUN_ARGS+=("--job-name=${name:0:120}")
        return 0
    fi
    SRUN_ARGS=("--nodes=1" "--ntasks=1" "--time=$TIME_LIMIT" "--mem=${MEM:-$(profile_mem "$mode")}" "--cpus-per-task=${CPUS:-$(profile_cpus "$mode")}" "--pty")
    [ -z "$name" ] || SRUN_ARGS+=("--job-name=${name:0:120}")
    [ -z "$PARTITION" ] || SRUN_ARGS+=("--partition=$PARTITION")
    SRUN_ARGS+=("--gres=gpu:$GPUS")
}

dry_run_sbatch() {
    printf 'launch_method: sbatch\n'
    printf 'sbatch_args:'
    slurm_partition_args "$PARTITION"
    printf ' --nodes=1 --ntasks=1 --time=%s --mem=%s --cpus-per-task=%s' "$TIME_LIMIT" "${MEM:-$(profile_mem "$1")}" "${CPUS:-$(profile_cpus "$1")}"
    printf ' --gres=gpu:%s' "$GPUS"
    printf '\n'
}

overlap_tool() {
    python3 "$ROOT_DIR/runtime/backends/slurm/overlap.py" "$@"
}

hold_tool() {
    python3 "$ROOT_DIR/runtime/backends/slurm/hold.py" "$@"
}

command_hold() {
    local action="${1:-status}"
    shift || true
    case "$action" in
        start|status|stop|resume) hold_tool "$action" "$@" ;;
        cancel)
            [ "$#" -eq 1 ] || { printf 'hold cancel には止める run を 1 つ指定してください（RUN_ID か run ディレクトリ）\n' >&2; return 2; }
            local run="$1"
            [ -d "$run" ] || run="$(session_tool resolve "$PWD/.agent-runs" "$1")" || return $?
            hold_tool cancel "$run" ;;
        -h|--help) usage ;;
        *) printf 'hold に知らないサブコマンドです: %s（start・status・stop・cancel・resume）\n' "$action" >&2; return 2 ;;
    esac
}

# --- the backend interface ------------------------------------------------------

backend_label() { printf 'Slurm（srun・sbatch で計算ノードに起動）\n'; }

# Options this backend refuses for MODE (before anything is prepared).
backend_check_options() {
    require_overlap_launch "$1"
}

# Where the session goes: a hold job, another job (--overlap) or a job of its own.
# KIND: interactive, batch or none. With "dry", the repository lock is not checked.
backend_prepare() {
    local mode="$1" kind="$2" dry="${3:-}"
    if [ "$kind" = interactive ]; then choose_holder interactive || return $?
    elif [ "$kind" = batch ]; then choose_holder batch || return $?; fi
    if [ -n "$OVERLAP_JOB" ]; then
        [ "$dry" = dry ] || require_overlap_repo "$(cd "$REPO" && pwd)" || return $?
        apply_overlap_job || return $?
    fi
    [ -z "$HOLD_JOB" ] || apply_hold_job || return $?
}

# The Resources line of the start prompt.
backend_resources() {
    local mem="$1" cpus="$2" gpus="$3" time_limit="$4" partition="$5"
    if [ -n "${OVERLAP_JOB:-}${HOLD_JOB:-}" ]; then
        printf 'shared with %s; other sessions in this allocation use the same CPUs, memory and GPUs\n' "${OVERLAP_SUMMARY:-Slurm job $OVERLAP_JOB}"
    else
        printf 'mem=%s, cpus=%s, time=%s, gpus=%s, partition=%s\n' "$mem" "$cpus" "$time_limit" "$gpus" "${partition:-<cluster default>}"
    fi
}

backend_gpu_flags() {
    [ "$1" -gt 0 ] && printf ' --nv'
    return 0
}

# Lines of apptainer_exec.sh that record the job and step the session runs as.
backend_job_lines() {
    local run_dir="$1"
    printf 'printf "%%s\\n" "${SLURM_JOB_ID:-}" > %q\n' "$run_dir/live/slurm_job_id.txt"
    # A session that is a step of a shared (hold or overlapped) job is stopped by its step ID.
    printf 'printf "%%s\\n" "${SLURM_STEP_ID:-}" > %q\n' "$run_dir/live/slurm_step_id.txt"
}

# Environment lines of apptainer_exec.sh, just before apptainer exec.
backend_container_env() {
    printf 'export APPTAINERENV_SLURM_JOB_ID="${SLURM_JOB_ID:-}"\n'
    printf 'export APPTAINERENV_SLURMD_NODENAME="${SLURMD_NODENAME:-}"\n'
    printf 'export APPTAINERENV_SLURM_CPUS_PER_TASK="${SLURM_CPUS_PER_TASK:-}"\n'
    printf 'export APPTAINERENV_SLURM_MEM_PER_NODE="${SLURM_MEM_PER_NODE:-}"\n'
    printf 'export APPTAINERENV_SLURM_GPUS="${SLURM_GPUS:-}"\n'
    printf 'export APPTAINERENV_SLURM_JOB_END_TIME="${SLURM_JOB_END_TIME:-}"\n'
    # The session is one step of a job other sessions share; closing it leaves the job running.
    [ -z "${OVERLAP_JOB:-}${HOLD_JOB:-}" ] || printf 'export APPTAINERENV_AGENTRUN_SHARED_JOB=1\n'
    return 0
}

# The head of submit.sbatch (the batch wrapper): #SBATCH lines.
backend_batch_header() {
    local run_dir="$1" mode="$2" agent="$3" partition="$4" time_limit="$5" mem="$6" cpus="$7" gpus="$8"
    printf '#!/usr/bin/env bash\n#SBATCH --job-name=agentrun-%s-%s\n' "$mode" "$agent"
    slurm_partition_args "$partition"
    printf '#SBATCH --time=%s\n#SBATCH --mem=%s\n#SBATCH --cpus-per-task=%s\n#SBATCH --nodes=1\n#SBATCH --ntasks=1\n' \
        "$time_limit" "$mem" "$cpus"
    printf '#SBATCH --gres=gpu:%s\n' "$gpus"
    slurm_log_directives "$run_dir"
}

backend_smoke_header() {
    local run_dir="$1" agent="$2" partition="$3" time_limit="$4" mem="$5"
    printf '#!/usr/bin/env bash\n#SBATCH --job-name=agentrun-smoke-%s\n' "$agent"
    slurm_partition_args "$partition"
    printf '#SBATCH --time=%s\n#SBATCH --mem=%s\n#SBATCH --cpus-per-task=1\n#SBATCH --nodes=1\n#SBATCH --ntasks=1\n' "$time_limit" "$mem"
    slurm_log_directives "$run_dir"
}

backend_smoke_note() { printf 'submit.sbatch must run on a Slurm compute node to complete this smoke test'; }

backend_smoke_submit() {
    sbatch --nodes=1 --ntasks=1 "$1/submit.sbatch"
}

# Start an interactive session for a prepared run (the launcher's lifecycle does the rest).
backend_run_interactive() {
    local run_dir="$1" repo_abs="$2" mode="$3"
    local -a SRUN_ARGS
    interactive_srun_args "$mode" "$(basename "$run_dir")"
    note_hold_member "$run_dir"
    # The script runs only as write_plan wrote it (EXEC_SHA256; runtime/agentrun/lib/run_checked.sh).
    run_interactive_session "$run_dir" "$repo_abs" "srun ${SRUN_ARGS[*]}" \
        python3 "$ROOT_DIR/runtime/backends/slurm/interactive-runner.py" "$run_dir" srun "${SRUN_ARGS[@]}" \
        bash "$ROOT_DIR/runtime/agentrun/lib/run_checked.sh" "$EXEC_SHA256" "$run_dir/apptainer_exec.sh"
}

# Start a prepared batch run; its conversation is archived when it ends.
# On a failure it sets SUBMIT_MAY_HAVE_STARTED=1 when the job may be queued all the same (sbatch
# succeeded and a later step failed, or nobody can tell): the launcher then keeps its credentials.
backend_submit() {
    local run_dir="$1" rc=0 errors
    errors="$(mktemp)" || errors=/dev/null
    # history.py prints its own messages; stderr is also kept to recognise a timed-out sbatch.
    # The hold job signs submit.sbatch only if it is still the text write_plan recorded.
    if [ -n "$HOLD_JOB" ]; then
        AGENTRUN_SUBMIT_SHA256="${SUBMIT_SHA256:-}" history_tool submit "$run_dir" --hold "$HOLD_JOB" 2>"$errors" || rc=$?
    else
        AGENTRUN_SUBMIT_SHA256="${SUBMIT_SHA256:-}" history_tool submit "$run_dir" 2>"$errors" || rc=$?
    fi
    [ "$errors" = /dev/null ] || { cat "$errors" >&2; }
    if [ "$rc" -ne 0 ] && slurm_submit_may_have_started "$run_dir" "$errors"; then
        SUBMIT_MAY_HAVE_STARTED=1
    fi
    [ "$errors" = /dev/null ] || rm -f "$errors"
    return "$rc"
}

# After history.py submit failed: does the run show signs of a job anyway? Only the launcher has
# written the run folder so far (no container has run), so what is there can be trusted.
slurm_submit_may_have_started() {
    local run_dir="$1" errors="$2" physical script listing
    # The hold queue writes live/hold_job.txt right after its queue entry.
    [ ! -s "$run_dir/live/hold_job.txt" ] || return 0
    # The collector's state file is written only once sbatch (or the hold queue) took the run.
    if python3 - "$ROOT_DIR/runtime/agentrun" "$run_dir" <<'PY' 2>/dev/null
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import history, sessions
run = Path(sys.argv[2]).resolve()
sys.exit(0 if history.control_path(run.parent, sessions.manifest(run)["run_id"]).exists() else 1)
PY
    then
        return 0
    fi
    # sbatch was stopped while it waited for the controller: the job may have been queued.
    grep -q 'timed out' "$errors" 2>/dev/null && return 0
    if [ -n "$HOLD_JOB" ]; then
        # Queued in the hold job's folder, though live/hold_job.txt could not be written after it?
        python3 - "$ROOT_DIR/runtime/backends/slurm" "$ROOT_DIR/runtime/agentrun" "$HOLD_JOB" "$run_dir" <<'PY' 2>/dev/null
import sys
from pathlib import Path
sys.path[:0] = sys.argv[1:3]
import hold
record = hold.holder(sys.argv[3])
if record is None:
    sys.exit(1)
run = Path(sys.argv[4]).resolve()
sys.exit(0 if any(item.exists() for item in hold.queue_items(Path(record["workdir"]), run)) else 1)
PY
        # 1: not in the queue; anything else (the check itself failed): cannot tell.
        [ "$?" -ne 1 ]
        return $?
    fi
    # history.py asks for squeue before it runs sbatch: without it, nothing was submitted.
    command -v squeue >/dev/null 2>&1 || return 1
    physical="$(cd "$run_dir" 2>/dev/null && pwd -P)" || physical="$run_dir"
    # A queue that cannot answer cannot say the job is not there.
    listing="$(squeue --noheader --user "$(id -u)" --states=all --format='%o' 2>/dev/null)" || return 0
    while IFS= read -r script; do
        script="${script%"${script##*[![:space:]]}"}"
        case "$script" in
            "$run_dir/submit.sbatch"|"$physical/submit.sbatch") return 0 ;;
        esac
    done <<< "$listing"
    return 1
}

backend_prepared_note() {
    printf '認証情報はまだ配置していません。--submit を付けて実行すると、sbatch の前に配置します\n'
}

# dry-run: how the session would start.
backend_dry_run_launch() {
    local mode="$1"
    if [ -n "$HOLD_JOB" ]; then
        printf 'launch_method: hold job %s (queued; the hold job starts it as a step with srun --overlap)\n' "$HOLD_JOB"
        printf 'hold_job: %s\n' "$OVERLAP_SUMMARY"
    elif [ "$mode" = "assist" ]; then
        if [ "$SUBMIT" -eq 1 ]; then
            dry_run_sbatch "$mode"
        elif [ -n "$OVERLAP_JOB" ]; then
            printf 'launch_method: srun --overlap (interactive, inside running Slurm job %s)\n' "$OVERLAP_JOB"
            interactive_srun_args "$mode"
            printf 'slurm_command: srun'
            printf ' %s' "${SRUN_ARGS[@]}"
            printf '\noverlap_job: %s\n' "$OVERLAP_SUMMARY"
        else
            printf 'launch_method: srun --pty (interactive)\n'
            printf 'slurm_command: srun'
            srun_partition_args "$PARTITION"
            printf ' --nodes=1 --ntasks=1 --time=%s --mem=%s --cpus-per-task=%s --pty' "$TIME_LIMIT" "${MEM:-$(profile_mem "$mode")}" "${CPUS:-$(profile_cpus "$mode")}"
            printf ' --gres=gpu:%s' "$GPUS"
            printf '\n'
        fi
    else
        dry_run_sbatch "$mode"
    fi
}

backend_node_scratch_note() { printf '(if directory exists on compute node)'; }

# resume: the resource lines of the summary, and how it resumes.
backend_resume_resources() {
    local mode="$1"
    if [ -n "$OVERLAP_JOB" ]; then
        printf '  overlap: %s\n' "$OVERLAP_SUMMARY" >&2
    else
        printf '  メモリ / CPU / 制限時間: %q / %q / %q\n  パーティション: %q / GPU: %q\n' \
            "${MEM:-$(profile_mem "$mode")}" "${CPUS:-$(profile_cpus "$mode")}" "$TIME_LIMIT" "${PARTITION:-（クラスタの既定）}" "$GPUS" >&2
    fi
}

backend_resume_note() {
    if [ -n "$OVERLAP_JOB" ]; then
        printf '  実行中の Slurm job %s に overlap して対話再開します。そのジョブが終わるとこの再開も終了します。\n' "$OVERLAP_JOB" >&2
    else
        printf '  新しい Slurm ジョブで対話再開します。/node-scratch は割当先ノードで再確認します。\n' >&2
    fi
}

# doctor: the commands this backend needs (sets DOCTOR_FAILED=1 when one is missing).
backend_doctor_tools() {
    local cmd
    for cmd in sinfo squeue srun sbatch jq python3; do
        if command -v "$cmd" >/dev/null 2>&1; then
            printf '[OK] command:%s - %s\n' "$cmd" "$(command -v "$cmd")"
        else
            printf '[FAIL] command:%s - 見つかりません\n' "$cmd"
            DOCTOR_FAILED=1
        fi
    done
    for cmd in apptainer uv; do
        if command -v "$cmd" >/dev/null 2>&1; then
            printf '[OK] command:%s - %s\n' "$cmd" "$(command -v "$cmd")"
        else
            printf '[WARN] command:%s - このホストにはありません（計算ノードかイメージの中にあれば問題ありません）\n' "$cmd"
        fi
    done
}

backend_doctor_gpu() {
    if command -v nvidia-smi >/dev/null 2>&1; then
        printf '[OK] gpu:nvidia-smi - %s\n' "$(command -v nvidia-smi)"
    else
        printf '[FAIL] gpu:nvidia-smi - 見つかりません\n'
        DOCTOR_FAILED=1
    fi
}

# agentrun hold ...
backend_hold() { command_hold "$@"; }

# agentrun stop RUN: the hold job's step (or queue entry) of one session.
backend_stop() { hold_tool cancel "$1"; }

# The wizard's steps that belong to this backend.
source "$ROOT_DIR/runtime/backends/slurm/wizard.sh"
