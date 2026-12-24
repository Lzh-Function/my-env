#!/usr/bin/env bash
# Opt-in Linux smoke. Only the temporary home, workspace and run storage are writable.
set -euo pipefail
provider='^(codex|claude|antigravity)$'
if [[ ${1:-} != --live ]] || ! [[ ($# == 2 && $2 =~ ^(matrix|compare|parallel)$) ||
        ($# == 4 && $2 =~ ^(matrix|research)$ && $3 =~ $provider && $4 =~ $provider) ]]; then
    echo "Usage: $0 --live matrix [PARENT CHILD] | --live research PARENT CHILD | --live compare | --live parallel (uses logins and real model quota)" >&2
    exit 2
fi
cd "$(dirname "$0")/.."
codex_bin=$(dirname "$(readlink -f "$(command -v codex)")")
claude=$(command -v claude)
agy=$(command -v agy)
# Only mount the unpacked standalone Codex distribution, never a user's bin directory.
codex_package=$(dirname "$codex_bin")
if [[ ! -x $codex_bin/codex-exec-server || ! -f $codex_package/codex-package.json ]]; then
    echo "Standalone Codex package required" >&2
    exit 2
fi
umask 077
tmp=$(mktemp -d /tmp/agentrun-smoke.XXXXXXXX)
trap 'rm -rf -- "$tmp"' EXIT
venv="$tmp/venv"
uv venv --quiet --python /usr/bin/python3 "$venv"
uv pip install --quiet --python "$venv/bin/python" mcp==1.26.0
run_case() {
    local base
    base=$(mktemp -d "$tmp/case.XXXXXXXX")
    mkdir -p "$base"/{runs/live,runs/artifacts,workspace,store}
    # Stage only logins through the runtime adapter. The provider homes are disposable.
    PYTHONPATH=runtime/agentrun python3 - "$base" "$2" "${4:-}" <<'PY'
import json
import sys
from pathlib import Path
import agent_cli

base = Path(sys.argv[1])
home = base / "home"
providers = sorted(set(sys.argv[2:])) if sys.argv[3] else agent_cli.PROVIDERS
for provider in providers:
    if not agent_cli.prepare_home(home, base / "sessions", provider, Path.home()):
        sys.exit("Missing login for " + provider)
# Native histories stay within the disposable home.
for path in home.rglob("*"):
    if path.is_symlink():
        path.unlink()
policy = json.loads(Path("common/skills/delegate/routing.json").read_text())
policy["enabled"] = True
(base / "policy.json").write_text(json.dumps(policy))
PY
    mkdir -p "$base/home/.gemini/config" "$base/home/.gemini/antigravity-cli" "$base/home/.claude"
    cp agents/antigravity/hooks.json "$base/home/.gemini/config/"
    cp agents/antigravity/settings.json "$base/home/.gemini/antigravity-cli/"
    cp agents/claude/settings.json "$base/home/.claude/"
    local mounts=()
    for file in ssl/certs passwd group nsswitch.conf resolv.conf hosts services localtime; do
        mounts+=(--ro-bind "/etc/$file" "/etc/$file")
    done
    bwrap --die-with-parent --unshare-pid --unshare-ipc --unshare-uts --hostname p4-fixture \
        --ro-bind /usr /usr --symlink usr/bin /bin --symlink usr/lib /lib --symlink usr/lib64 /lib64 \
        "${mounts[@]}" --dev /dev --proc /proc --tmpfs /tmp --dir /scratch --dir /cache \
        --bind "$base/home" /home/sandbox --bind "$base/runs" /runs --bind "$base/workspace" /workspace \
        --bind "$base/store" /reviewer-sessions --ro-bind runtime/agentrun /opt/agentrun \
        --ro-bind common/hooks /home/sandbox/ai-agent-config/common/hooks \
        --ro-bind common/hooks /home/sandbox/.claude/hooks \
        --ro-bind common/skills /home/sandbox/ai-agent-config/common/skills \
        --ro-bind "$base/policy.json" /home/sandbox/ai-agent-config/common/skills/delegate/routing.json \
        --ro-bind agents/codex/requirements.toml /etc/codex/requirements.toml \
        --ro-bind "$codex_package" /opt/codex --ro-bind "$claude" /opt/bin/claude --ro-bind "$agy" /opt/bin/agy \
        --ro-bind "$venv" /opt/venv --ro-bind tests/native_orchestration.py /opt/fixture.py --chdir /workspace \
        --clearenv --setenv HOME /home/sandbox --setenv LANG C.UTF-8 --setenv PYTHONDONTWRITEBYTECODE 1 \
        --setenv PATH /opt/agentrun:/opt/codex/bin:/opt/bin:/opt/venv/bin:/usr/bin:/bin \
        --setenv AGENTRUN_DIR /runs --setenv AGENTRUN_ROLE "$1" --setenv AGENTRUN_AGENT "$2" \
        /opt/venv/bin/python -u /opt/fixture.py "${@:3}"
    rm -rf -- "$base"
}
if [[ $# == 4 ]]; then
    run_case orchestrator "$3" "$2" "$4"
elif [[ $2 == matrix ]]; then
    for parent in codex claude antigravity; do
        run_case orchestrator "$parent" matrix
    done
elif [[ $2 == parallel ]]; then
    run_case orchestrator codex parallel
else
    run_case worker codex compare
    run_case orchestrator codex compare
fi
