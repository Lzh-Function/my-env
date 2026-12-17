"""Short, event-based reminders for interactive Orchestrator parents.

Use only policy flags, validated identifiers and counts in hook output. The parent can
open the actual plan via the ordinary CLI/MCP (untrusted data, never hook instructions).
No service startup, transcript scan, model invocation or workspace access here.
"""

import hashlib
import json
import os
import secrets

import delegate_config
import inbox
import parent_policy
import plan_store
from routing import Policy

CONTEXT = ".orchestrator-context.json"
REQUEST = ".orchestrator-check.json"


def enabled(run, payload):
    return (os.environ.get("AGENTRUN_ROLE") == "orchestrator" and not payload.get("agent_id")
            and not (run / "overseer.json").exists() and inbox.interactive(run))


def _policy():
    return Policy(delegate_config.skills_dir() / "delegate/routing.json")


def _mark(live, name):
    mark = inbox.read_mark(live, name)
    return mark if isinstance(mark, dict) else {}


def _changed(previous, payload, mark):
    """Agy has PreInvocation instead of a separate per-prompt/compaction hook."""
    for key in ("prompt_key", "initialNumSteps", "invocationNum"):
        if key in payload:
            mark[key] = payload[key]
    shrinking = any(type(previous.get(k)) is int and type(mark.get(k)) is int
                    and mark[k] < previous[k] for k in ("initialNumSteps", "invocationNum"))
    first = not previous or previous.get("prompt_key") != mark.get("prompt_key")
    return first, shrinking


def end_invocations(run):
    """Agy can receive identical user text twice. Forget its digest only after an unheld Stop."""
    live = run / "live"
    mark = _mark(live, CONTEXT)
    if "prompt_key" in mark:
        del mark["prompt_key"]
        try:
            inbox.write_json(live / CONTEXT, mark)
        except (OSError, ValueError):
            pass


def _prompt(payload):
    # An asynchronous wake or a paste by the relay is a continuation of the
    # existing assignment. It cannot grant a new direct-work exception.
    prompt = payload.get("prompt")
    return (isinstance(prompt, str) and prompt.strip()
            and not prompt.lstrip().startswith(tuple("［" + inbox.HEADINGS[k] for k in inbox.BACKGROUND))
            and "agentrun has a background update." not in prompt)


def _overview(run):
    summary = plan_store.digest(run)
    if not summary.get("open_plans"):
        return ""
    latest = summary.get("latest_plan_id") or ""
    attention = ", ".join(summary.get("attention_ids", ()))
    return (f" Plans open {summary['open_plans']}, active {summary['active_tasks']}, "
            f"reviews {summary['pending_reviews']}, awaiting acceptance {summary['awaiting_acceptance']}, "
            f"blocked {summary['blocked']}."
            + (f" Check {attention}." if attention else "")
            + f" Restore with agent-delegate plan {latest} before waiting or dispatching. "
              "Check interrupted work. Do not replay.").strip()


def reminder(run, payload, *, received=False):
    if not enabled(run, payload):
        return None
    live = run / "live"
    event = payload.get("hook_event_name")
    previous = _mark(live, CONTEXT)
    mark = previous.copy()
    prompt = event == "UserPromptSubmit"
    new_request = prompt and _prompt(payload)
    restore = event == "SessionStart"
    if event == "PreInvocation":
        first, shrinking = _changed(previous, payload, mark)
        new_request = first and "prompt_key" in payload and not payload.get("injected")
        restore = first or shrinking
    if new_request:
        parent_policy.begin(run, payload.get("turn_id") or secrets.token_hex(16))
    try:
        policy = _policy()
    except (ValueError, OSError, RecursionError):
        policy = None
    mark["policy"] = policy.digest if policy else "unavailable"
    changed = previous.get("policy") != mark["policy"]
    if mark != previous:
        try:
            inbox.write_json(live / CONTEXT, mark)
        except OSError:
            pass
    if not policy or not policy.enabled:
        if changed or restore:
            return ("Orchestrator routing is disabled. Do not delegate." if policy else
                    "Cannot read ROUTING.json. Check delegate_policy before delegating.")
        return None
    guard = parent_policy.guidance(run, policy=policy) if event == "PreInvocation" else None
    if not policy.orchestration["role_reminder"] or not (changed or restore or prompt or received):
        return guard
    state = parent_policy.status(run, policy=policy)
    parts = [
        ("Orchestrator. Keep decisions, integration and testing. Read delegate_policy before dispatch. "
         "Delegate substantial execution by capability. Use agent-delegate plan for ongoing work."),
        "Routing changed. Recheck policy." if changed and previous else None,
        _overview(run),
        ("Parent edits need independent review. Check agent-delegate parent."
         if state.get("review_due") and policy.orchestration["require_review"] else None),
        guard,
    ]
    return " ".join(p for p in parts if p)


def before_finish(run, payload, *, parked=False):
    """One request to check a given unresolved decision. Never spin on Stop or force approval."""
    if not enabled(run, payload):
        return None
    try:
        policy = _policy()
    except (ValueError, OSError, RecursionError):
        return None
    if not policy.enabled:
        return None
    state = parent_policy.status(run, policy=policy)
    summary = plan_store.digest(run)
    count = summary.get("awaiting_acceptance", 0)
    revision = state.get("revision") if state.get("review_due") and policy.orchestration["require_review"] else None
    if parked and summary.get("pending_reviews") and summary.get("active_tasks"):
        # Already being reviewed. A completed but unconfirmed result still needs a decision.
        revision = None
    guard = parent_policy.guidance(run, policy=policy)
    if not count and not revision:
        return guard
    key = hashlib.sha256(json.dumps([revision, count, summary.get("attention_ids")]).encode()).hexdigest()
    live = run / "live"
    if _mark(live, REQUEST).get("key") == key:
        return guard
    try:
        inbox.write_json(live / REQUEST, {"key": key})
    except OSError:
        return guard
    parts = [guard, "Before claiming completion, check outstanding orchestration decisions."]
    if count:
        parts.append(f"{count} result(s) await acceptance. Inspect agent-delegate plan and the evidence. "
                     "Confirm only after verification.")
    if revision:
        parts.append("Substantial parent edits require independent review. Check agent-delegate parent. "
                     "Use agent-delegate task --capability code_review --parent-review with exact paths, "
                     "unless already assigned. Inspect and confirm a clean review before reporting success.")
    parts.append("Respect a request to pause, stop or leave work running. Report any blocker without retrying.")
    return " ".join(p for p in parts if p)
