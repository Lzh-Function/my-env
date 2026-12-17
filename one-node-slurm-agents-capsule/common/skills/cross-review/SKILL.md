---
name: cross-review
description: Request an independent Codex, Claude Code or Antigravity audit of research or code through the capsule review runtime, choose reviewer models, answer reviewer questions, and address findings. Use when cross-agent review is requested or part of an agreed research workflow.
---

# Cross Review

Use the capsule's `cross-review` MCP tools, or `agent-review` CLI when MCP is unavailable. Both use the same state. Do not launch provider CLIs or nested `agentrun` jobs yourself. If your client loads tool schemas on demand, load all `mcp__cross-review__*` tools at once before the first call.

To have another agent do work (edit files, run commands) rather than audit it, use the `delegate` skill (`agent-delegate`). A delegation started with `review` starts a one-shot review of each new patch itself (its `review_id`): wait for it and read its findings, but do not `review_recheck` it (a recheck reviews the same old patch again and keeps that reviewer busy, so the delegation's next patch cannot be reviewed); send fixes with `agent-delegate reply`, and the next patch is reviewed automatically.

## Quick start

| Step | MCP | CLI |
| --- | --- | --- |
| 1. Write a brief file | `/runs/artifacts/review-brief.md` | same |
| 2. Pick a model | `review_models(reviewers=["codex"])` | `agent-review models --reviewers codex` |
| 3. Start | `review_start(request_id="start-1", brief="/runs/artifacts/review-brief.md", reviewers=["codex"], models={"codex": "<id>"})` | `agent-review run --request-id start-1 --brief /runs/artifacts/review-brief.md --reviewers codex --model codex=<id>` |
| 4. Wait | Yield for notifications. Fallback only, `delegate_wait_any(timeout=300)` | If the listener is unavailable, `agent-delegate wait-any --timeout 300`. Batch runs use `agent-review wait REVIEW_ID --timeout 540` (use a longer shell timeout) |
| 5. Answer a question | `review_reply(review_id, request_id="reply-1", answers=[{"question_id": "q1", "answer": "..."}])` | `agent-review reply REVIEW_ID --request-id reply-1 --message '{"answers":[...]}' --wait` |
| 6. After fixing findings | `review_recheck(review_id, request_id="recheck-1", response={"responses": [...]})` | `agent-review recheck REVIEW_ID --request-id recheck-1 --response-json '{"responses":[...]}' --wait` |
| 7. Report | provider, model, review ID, verdict, applicability, open findings | same |

`agent-review wait` prints a short summary with a `next` hint; `status` and `events` print the full state. Interactive parents receive a `［相互監査の通知 …］` inbox update for an unseen question, result, failure or timeout. Show the receipt in the conversation and inspect `review_status` for that ID. Avoid timer-based status polling.

## Reviewers

Without `reviewers`, Claude Code work is reviewed by Codex, Codex work by Claude Code, and Antigravity work by Codex. Pass `reviewers` (CLI: `--reviewers codex,antigravity`) to choose any providers other than yourself: `codex`, `claude`, `antigravity`. With several reviewers, `review_start` returns `reviews[]`; track each review's ID, thread, questions and cursor independently, and answer and recheck each reviewer separately. One reviewer's approval does not substitute for another's, and an authentication failure or cancellation of one does not stop the other. Each reviewer provider runs at most one active conversation.

## Reviewer model

Available models change with CLI updates. Do not rely on memorized model names: before a request, call `review_models` (CLI: `agent-review models --reviewers NAME`) for the current list. It returns each reviewer's models with `id`, description and supported `efforts`, plus values the user set at launch (`configured`). The first call may take a few minutes because it installs the reviewer CLI; the list is cached for 10 minutes.

Choose in this order:

1. If the user named a model or effort in the conversation, use it and pass `model_source: "user"`.
2. If `configured.model` or `configured.effort` is set, the user chose it at launch. Omit that field; an agent override is rejected.
3. Otherwise read the descriptions and choose a model and effort that fit the size and difficulty of the target (omit `model_source` or pass `"agent"`). Tell the user the reason in one sentence.

```text
review_start(..., reviewers=["codex"], models={"codex": "<id>"}, efforts={"codex": "<effort>"})
agent-review run ... --reviewers codex --model codex=<id> --effort codex=<effort>
```

- Pass only an effort listed in that model's `efforts`.
- Antigravity ids already include the effort. Pass only the id and omit effort.
- Antigravity also lists other vendors' families (`claude-*`, `gpt-*` and so on). Unless the user asks otherwise, choose a family different from your own so the review stays independent.
- `review_recheck` keeps the previous round's selection; pass `model` or `effort` only to change it.
- An unlisted model or unsupported effort fails with `error_kind: invalid_model` before the reviewer runs. Choose again from `recovery.available_models` or `review_models`, then retry the same round with `review_retry(review_id, request_id, model=..., effort=...)`.
- Results record the selection and its source in `model_selection` and the model actually used in `model_used`. Include the reviewer model in the final report.

Write a brief under `/runs/artifacts/` stating the purpose, claims, acceptance criteria, scope, existing checks, evidence paths and known limitations. For research, consult [research.md](references/research.md). The runtime captures tracked files, untracked files not ignored by `.gitignore`, and the diff against the worker-start commit; explicitly include ignored files and `/runs` artifacts that matter. If the workspace is not a Git repository (or has no commit), only the brief and the `include` files are captured, with no diff: list every file to review in `include`. Never create a Git repository or commit just to start a review. Do not include private files, caches or whole datasets.

Pass the brief's **file path**, such as `/runs/artifacts/review-brief.md`, to `review_start.brief` or `--brief`; do not pass its text. The runtime prioritizes explicit evidence and changed source, and records automatically omitted oversized/context files in `manifest.json`. Inspect omissions; narrow the scope with `exclude` and provide smaller text artifacts when necessary. An omitted required input prevents complete approval. Input mistakes (an oversized or symlinked `include`, a missing path, a base that is not a commit) are rejected immediately by `review_start`/`run`; fix the request and send it once. Files over 64 MiB cannot be included; give their text sources (LaTeX, CSV) instead. Figures and PDFs are captured: Claude Code reviewers open images and PDFs with their file reader; Codex reviewers open PNG, JPEG, GIF and WebP images and read PDFs one page at a time as text or a rendered image; Antigravity reviewers can read only what its file tool supports. A reviewer that cannot open a needed binary reports incomplete coverage; then supply a PNG export or the text source (LaTeX, CSV). Tracked symlinks, submodules, nested repositories and files whose names are not UTF-8 are skipped and listed in `excluded`. Private and credential files (for example `.env*`, `*.env`, `.netrc`, `.git-credentials`, `.npmrc`, `.pypirc`, `id_rsa`/`id_ed25519`, `*.pem`, `*.key`, `*.p12`, `credentials.json`, `secrets.yaml`, and anything under `secrets/`, `.secrets/`, `.kube/` or `.docker/`) are never captured or included, even when Git does not ignore them. Malformed reviewer replies are sent back to the reviewer automatically, so a failure you receive is final for that round.

After starting a review, tell the user in one sentence that they can follow the dialogue live from another host terminal by running `agentrun reviews --follow` in the directory where they launched this run (`--reviewer NAME` narrows it to one reviewer).

In an interactive parent session, do independent work or end the turn for a notification. Only if the listener is unavailable or Stop requests it, use `agent-delegate wait-any --timeout 300` as a standalone foreground call with a tool timeout above 300 seconds when waiting on a review. It also wakes on other jobs. Inspect reviewer questions and findings with `review_status` or `agent-review status REVIEW_ID` before replying or acting.

Start with `review_start`, retaining the review ID and event cursor. Use a fresh `request_id` (letters, digits, `_` or `-`) for every new operation. If a call is rejected with an error, nothing was recorded: read the error (it names the field or ID at fault and what to do), fix the call and send it again; the same `request_id` may be reused. Reuse an ID with identical content only to retry an operation whose result you did not receive. If the error says a request was recorded but did not finish, check `review_status` and send it again with a new `request_id`. Use `review_events` with your cursor to read new events on demand. Avoid periodic status checks. Batch runs can use `agent-review wait`. Do not finish the task while a requested review is still running.

When `waiting_reply` arrives, call `review_reply` with one answer per question ID (`reply_to`, the question's `message_id`, may be left out). Only `answers` is required, as `message={"answers": [...]}` or as `answers=[...]`:

```json
{"answers":[{"question_id":"q1","answer":"Explanation or unavailable"}]}
```

Optional fields: an answer's `evidence` (snapshot paths such as `source/train.py`; the file's original path or its path in the repository, such as `train.py`, also works), `include` (additional original files, not folders, to capture, at most 32 MiB in total over all replies of a round; they can be cited as evidence in the same reply by the path you included them under) and `questions` (your own questions to the reviewer). Omitted lists are empty. Explanations are claims; provide inspectable evidence. Keep the reviewed files unchanged during this dialogue. If the snapshot must change, cancel this round before modifying it and start a new round to review the changed snapshot.

If a review fails with `error_kind` `authentication` or `missing_authentication`, stop and ask the user to log in on the host (`agentrun auth login --agent NAME`, for Antigravity sign in to `agy` then `/exit`); this also updates the running session. Afterwards continue the same round with `review_retry(review_id, request_id)`; do not start a new review. `review_retry` also resumes a round after `rate_limit`, `timeout`, `provider_failed` and `input_reader_unavailable`; such a failed round carries `recovery` with the reason and the retry command. Other failures (for example an input error found while capturing) need a corrected request instead. Never run login commands or read credential files inside the capsule.

For environment/access problems, use `evidence: []` and explain the limitation in text rather than inventing a file reference. Codex reviewers receive the snapshot-only `capsule-input` MCP reader; a failed inner shell sandbox does not prevent those file reads and never permits unrestricted commands. Report `input_reader_unavailable` separately from a review verdict.

After a result, inspect its applicability and every finding. Fix valid problems and document evidence-based disagreement or deferral. Do not automatically apply a reviewer's patch. Call `review_recheck` after fixing or rebutting findings, with one response for each finding in this round's result (not findings closed in earlier rounds); with no findings, leave `response` out. If the round failed or was cancelled before producing a result, its open findings are those of the latest round that has one: respond to those (leaving `response` out reuses the responses you sent when starting the failed round):

```json
{"responses":[{"finding_id":"f1","action":"disputed","reason":"Explanation","evidence":["source/evaluation.py"]}]}
```

`evidence` is optional. The error for a missing or extra response lists the expected finding IDs.

Actions are `fixed`, `disputed`, or `deferred`. Recheck captures current files and continues the reviewer's conversation with the previous findings, dialogue and your response. The runtime preserves finding IDs and requires a disposition for each finding of the round being rechecked. Your own `fixed` response does not resolve a finding.

Each reviewer keeps one conversation for the whole run: every round and every new `review_start` resumes it, so the reviewer remembers earlier work. Keep one thread per reviewer and task. For the next target in the same task, call `review_recheck` on the latest round with a new `brief` (and `include`/`base` as needed) instead of a new `review_start`; respond to that round's findings as usual.

Recheck returns a new `review_id` and cursor in the same `review_thread_id`. Replace the current ID and cursor with those returned values before checking events, replying, or reporting the next round. The previous ID continues to return the previous round's final result.

Review rounds and question/answer exchanges are unlimited. Continue the dialogue, fixes and rechecks until the agents agree on the current version or the user stops the review. Recheck every later edit before reporting final approval; an approval for an older snapshot does not cover newer changes. The runtime has no thread deadline or reply-wait deadline, and does not cache the Slurm job end time because the allocation can be extended. Parent-session exit and explicit cancellation still stop the service. Report unavailable evidence or execution failures, and do not present them as approval.

Report the reviewer provider and model, review ID, target ID, verdict, applicability, unresolved findings and limitations. A successful process is not approval; stale, incomplete or failed reviews cannot establish completion. Supplied test logs do not count as independently reproduced tests.

For CLI use, run `agent-review --help` and its subcommand help. `models`, `run`, `reply`, `recheck`, `retry`, `status`, `events`, and `cancel` correspond to the MCP operations; `wait` waits for several reviews at once. `run --one-shot --wait` explicitly opts out of dialogue; never silently switch to it after a continuation failure.
