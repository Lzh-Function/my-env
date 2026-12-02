#!/usr/bin/env bash
# Runs a script the launcher wrote into a run folder (apptainer_exec.sh, submit.sbatch) only as it
# was written. The run folder is /runs in the container, where the agent can write, and bash reads
# a script file as it goes: lines added to it while the container runs would run on the host after
# it. So the script is read into memory once, its SHA-256 compared with the one recorded when the
# launcher wrote it, and that text is fed to bash through a pipe as one block that ends with exit:
# bash parses the whole block before it runs any of it and never reads past it.
#
# Usage: bash run_checked.sh SHA256 SCRIPT [ARGS...]   (exit 126 when the script was changed)
# (SCRIPT after the digest: the command line still ends with the script, as it did before.)
# Executed, not sourced: the launcher passes it to srun and submit.sbatch, the hold job to srun.
set -uo pipefail

if [ "$#" -lt 2 ]; then
    printf '使い方: run_checked.sh SHA256 SCRIPT [ARGS...]\n' >&2
    exit 2
fi
_agentrun_expected="$1" _agentrun_script="$2"
shift 2

if [ -L "$_agentrun_script" ] || [ ! -f "$_agentrun_script" ]; then
    printf 'agentrun: %s が通常のファイルではないので、実行しません。\n' "$_agentrun_script" >&2
    exit 126
fi
# The trailing dot keeps the script's final newlines through the command substitution.
if ! _agentrun_text="$(cat -- "$_agentrun_script" && printf .)"; then
    printf 'agentrun: %s を読めないので、実行しません。\n' "$_agentrun_script" >&2
    exit 126
fi
_agentrun_text="${_agentrun_text%.}"
_agentrun_actual="$(printf '%s' "$_agentrun_text" | sha256sum)"
_agentrun_actual="${_agentrun_actual%% *}"
if [ "$_agentrun_actual" != "$_agentrun_expected" ]; then
    printf 'agentrun: %s は、準備したあとで書き換えられています（SHA-256 が記録と一致しません）。安全のため実行しません。\n' \
        "$_agentrun_script" >&2
    exit 126
fi
unset _agentrun_actual _agentrun_expected
exec bash <(printf '{\n%s\nexit $?\n}\n' "$_agentrun_text") "$@"
