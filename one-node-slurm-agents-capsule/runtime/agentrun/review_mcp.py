"""Thin MCP transport; the run supervisor owns all state and provider processes."""

import importlib.util
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import Field

loader = SourceFileLoader(
    "review_client", str(Path(__file__).with_name("agent-review"))
)
spec = importlib.util.spec_from_loader(loader.name, loader)
client = importlib.util.module_from_spec(spec)
loader.exec_module(client)
mcp = FastMCP("cross-review", log_level="WARNING")


@mcp.tool()
def review_start(
    request_id: str,
    brief: Annotated[
        str,
        Field(
            description="Path to an existing UTF-8 brief file, NOT its text. Write it under /runs/artifacts, e.g. /runs/artifacts/review-brief.md."
        ),
    ],
    kind: str = "research",
    base: str | None = None,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    one_shot: bool = False,
    reviewers: Annotated[list[str] | None, Field(
        description="Other providers to ask: codex, claude, antigravity. Omitted means the default other provider (Codex for Claude and Antigravity, Claude for Codex).")] = None,
    models: Annotated[dict[str, str] | None, Field(
        description="Reviewer model per provider, e.g. {\"codex\": \"<id from review_models>\"}.")] = None,
    efforts: Annotated[dict[str, str] | None, Field(
        description="Reasoning effort per provider; must be listed for the chosen model. Omit for Antigravity.")] = None,
    model_source: Annotated[str | None, Field(
        description="'user' only when the user explicitly named the model/effort; otherwise 'agent'.")] = None,
) -> dict:
    """Start reviews with other providers (codex, claude, antigravity). reviewers selects one or more; multiple targets return reviews[]. Call review_models first and choose models/efforts unless the user specified them or the response shows a configured value. brief is a FILE PATH; include names evidence paths, exclude names repository glob patterns. Poll and answer each review independently."""
    params = {
        "request_id": request_id,
        "brief": brief,
        "kind": kind,
        "include": include or [],
        "exclude": exclude or [],
        "one_shot": one_shot,
    }
    if base:
        params["base"] = base
    for key, value in (("reviewers", reviewers), ("models", models), ("efforts", efforts),
                       ("model_source", model_source)):
        if value is not None:
            params[key] = value
    return client.call("run", params)


@mcp.tool()
def review_models(reviewers: list[str] | None = None, refresh: bool = False) -> dict:
    """List models each reviewer CLI currently offers (id, name, description, supported efforts) and any user-configured model. Lists change with CLI updates; never rely on memorized names. The first call may take minutes while the reviewer CLI is installed."""
    params = {"refresh": refresh}
    if reviewers is not None:
        params["reviewers"] = reviewers
    return client.call("models", params, timeout=900)


@mcp.tool()
def review_reply(
    review_id: str,
    request_id: str,
    message: Annotated[dict | list | str | None, Field(
        description='{"answers":[{"question_id":"q1","answer":"..."}]}; the answers list alone also works.')] = None,
    reply_to: Annotated[str | None, Field(
        description="The waiting question's message_id; may be left out (a review waits on one question).")] = None,
    answers: Annotated[list | str | None, Field(description="The answers, instead of message.")] = None,
    include: list[str] | None = None,
    questions: list | None = None,
    message_id: str | None = None,
) -> dict:
    """Answer the pending questions. Minimal: message={"answers":[{"question_id":"q1","answer":"..."}]} (or answers=[...]). Optional: each answer's "evidence" (files from the snapshot; an original path or a path in the repository also works), "include" (extra original files to capture; files, not folders) and "questions" (your own questions). Answer every question ID exactly once. A rejected call changed nothing: fix it and call again."""
    params = {"review_id": review_id, "request_id": request_id}
    for key, value in (("message", message), ("reply_to", reply_to), ("answers", answers),
                       ("include", include), ("questions", questions), ("message_id", message_id)):
        if value is not None:
            params[key] = value
    return client.call("reply", params)


@mcp.tool()
def review_recheck(
    review_id: str,
    request_id: str,
    response: Annotated[dict | list | str | None, Field(
        description='{"responses":[{"finding_id":"f1","action":"fixed|disputed|deferred","reason":"..."}]}; '
                    "the list alone also works; leave it out when the round had no findings.")] = None,
    brief: Annotated[str | None, Field(
        description="Optional new brief FILE PATH, e.g. for the next task reviewed in the same conversation.")] = None,
    base: str | None = None,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    model: str | None = None,
    effort: str | None = None,
    model_source: str | None = None,
    responses: Annotated[list | str | None, Field(description="The responses list, instead of response.")] = None,
) -> dict:
    """Start the next round after fixes/rebuttal, or ask the same reviewer about new work with a new brief/include. Respond once to each finding in this round's result (not earlier rounds'): {"responses":[{"finding_id":"f1","action":"fixed|disputed|deferred","reason":"..."}]}; "evidence" is optional. model/effort default to the previous round's choice. A rejected call changed nothing: fix it and call again."""
    params = {"review_id": review_id, "request_id": request_id}
    for key, value in (("response", response), ("responses", responses), ("brief", brief), ("base", base),
                       ("include", include), ("exclude", exclude), ("model", model), ("effort", effort),
                       ("model_source", model_source)):
        if value is not None:
            params[key] = value
    return client.call("recheck", params)


@mcp.tool()
def review_retry(review_id: str, request_id: str, model: str | None = None, effort: str | None = None,
                 model_source: str | None = None) -> dict:
    """Retry the same round after a failure that names recovery (invalid_model, authentication, rate_limit, timeout, provider errors); pass a model from review_models after invalid_model. Use a fresh request_id; the snapshot and pending reply are retained, so no new review_start is needed."""
    params = {"review_id": review_id, "request_id": request_id}
    for key, value in (("model", model), ("effort", effort), ("model_source", model_source)):
        if value is not None:
            params[key] = value
    return client.call("retry", params)


@mcp.tool()
def review_status(review_id: str) -> dict:
    """Read state, verdict and applicability without starting a model turn; remaining counts are null (unlimited)."""
    return client.call("status", {"review_id": review_id})


@mcp.tool()
def review_events(review_id: str, after: int = 0, wait_seconds: float = 20) -> dict:
    """Read messages after a cursor; bounded wait yields control so the worker can reply."""
    return client.call(
        "events", {"review_id": review_id, "after": after, "wait_seconds": wait_seconds}
    )


@mcp.tool()
def review_cancel(review_id: str, request_id: str) -> dict:
    """Cancel a running or waiting review; preserve its partial transcript."""
    return client.call("cancel", {"review_id": review_id, "request_id": request_id})


@mcp.tool()
def review_extend(
    review_id: str, request_id: str, max_rounds: int | None = None,
    reason: str = "", user_requested: bool = False
) -> dict:
    """Legacy compatibility operation: review rounds are unlimited and require no extension."""
    return client.call(
        "extend",
        {
            "review_id": review_id,
            "request_id": request_id,
            "max_rounds": max_rounds,
            "reason": reason,
            "user_requested": user_requested,
        },
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")
