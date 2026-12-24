"""Short, event-based reminders for interactive Orchestrator parents.

Use only policy flags, validated identifiers and counts in hook output. The parent can
open the actual plan via the ordinary CLI/MCP (untrusted data, never hook instructions).
No service startup, transcript scan, model invocation or workspace access here.
"""

import os
import secrets

import delegate_config
import inbox
import parent_policy
import plan_store
from routing import NAME, Policy
from shared_lease import verification_available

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
            and not prompt.lstrip().startswith(inbox.BACKGROUND_PREFIXES)
            and "agentrun has a background update." not in prompt)


def _overview(run):
    summary = plan_store.digest(run)
    if not summary.get("open_plans"):
        return ""
    current = summary["current_plan_id"]
    if not current:
        return ("No current plan. Use agent-delegate plan to find relevant work. "
                "Use agent-delegate plan ID --focus to resume it. Do not replay or clear the backlog.")
    if os.path.lexists(run / "orchestration/quarantine"):
        return f"Current plan {current}. Workspace ownership uncertain. Check status before proceeding."
    research = summary["independent_count"]
    busy = summary["awaiting_acceptance"] > research and not verification_available(run)
    approvals = summary["acceptance_ids"]
    attention = [k for k in summary["attention_ids"] if not busy or (approvals and k not in approvals)]
    if busy and research:
        attention.extend(summary["independent_ids"])
    pending = ("workspace file checks deferred until the writer finishes"
               if busy else f"awaiting acceptance {summary['awaiting_acceptance']}")
    if research:
        pending += f". {research} research result(s) can be checked without a workspace lease"
    return (f"Current plan {current} has {summary['active_tasks']} active, reviews {summary['pending_reviews']}, "
            f"blocked {summary['blocked']}, {pending}."
            + (f" Check {', '.join(attention)}." if attention else "")
            + f" Restore with agent-delegate plan {current}. Do not replay."
            + (" Other plans are separate. No backlog cleanup required." if summary["open_plans"] > 1 else ""))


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
         "Delegate substantive implementation with short tests. Inspect parent_runs. "
         "Keep long jobs in parent procwatch. Use agent-delegate plan for ongoing work."),
        ("Use reference_paths for local files or mounted data." if changed or restore else None),
        ("For public web research use capability=literature. Keep sensitive data out of briefs and queries."
         if policy.literature_available and (changed or restore) else None),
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
    current = summary.get("current_plan_id")
    count = summary.get("awaiting_acceptance", 0) if current else 0
    revision = state.get("revision") if state.get("review_due") and policy.orchestration["require_review"] else None
    if parked and summary.get("pending_reviews") and summary.get("active_tasks"):
        # Already being reviewed. A completed but unconfirmed result still needs a decision.
        revision = None
    guard = parent_policy.guidance(run, policy=policy)
    if not (count or revision) or os.path.lexists(run / "orchestration/quarantine"):
        return guard
    research = summary["independent_count"] if count else 0
    count -= research
    if (count or revision) and not verification_available(run):
        count, revision = 0, None
    live = run / "live"
    previous = _mark(live, REQUEST)
    # An unrelated transition or a shrinking backlog is not a new decision. Track
    # the highest verified transition shown per plan and type of evidence.
    stored = previous.get("acceptance")
    seen = {}
    if isinstance(stored, dict):
        for key, value in stored.items():
            if type(value) is int:  # previous versions tracked file-backed work only
                value = [value, -1]
            if (NAME.fullmatch(key) and isinstance(value, list) and len(value) == 2
                    and all(type(v) is int and -1 <= v < 2**63 for v in value)):
                seen[key] = value
    files_seen, research_seen = seen.get(current, [-1, -1])
    if count and files_seen >= summary["workspace_seq"]:
        count = 0
    if research and research_seen >= summary["independent_seq"]:
        research = 0
    if previous.get("review") == revision:
        revision = None
    if not (count or research or revision):
        return guard
    if count or research:
        seen.pop(current, None)
        seen[current] = [summary["workspace_seq"] if count else files_seen,
                         summary["independent_seq"] if research else research_seen]
    try:
        inbox.write_json(live / REQUEST, {"acceptance": dict(list(seen.items())[-16:]),
                                          "review": revision or previous.get("review")})
    except OSError:
        return guard
    parts = [guard, "Before claiming completion, check outstanding orchestration decisions."]
    if research:
        ids = ", ".join(summary["independent_ids"])
        parts.append(f"{research} research result(s) await acceptance in plan {current}. "
                     f"Verify {ids} against the cited sources or mounted observations in task-result. "
                     "Confirm only after verification. No workspace lease needed.")
    if count:
        ids = ", ".join(summary["workspace_ids"])
        parts.append(f"{count} result(s) await acceptance in plan {current}. "
                     + (f"Verify {ids}. " if ids else "")
                     + f"Inspect agent-delegate plan {current} and the files. Confirm only after verification. "
                       "If workspace_busy, defer until the writer finishes.")
    if revision:
        parts.append("Substantial parent edits require independent review. Check agent-delegate parent. "
                     "Use agent-delegate task --capability code_review --parent-review with exact paths, "
                     "unless already assigned. Inspect and confirm a clean review before reporting success.")
    parts.append("Respect a request to pause, stop or leave work running. Report any blocker without retrying.")
    return " ".join(p for p in parts if p)
