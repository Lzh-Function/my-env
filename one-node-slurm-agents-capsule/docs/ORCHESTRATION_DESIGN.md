# Provider-symmetric, delegate-first orchestration

**[PR #6](https://github.com/Lzh-Function/my-env/pull/6) continues #5. See the [P4 evaluation](ORCHESTRATION_EVALUATION.md) for measured results and remaining cluster checks.**

Tracking: [Issue #4](https://github.com/Lzh-Function/my-env/issues/4).

## 1. Design goals

The interactive parent can be any of Claude Code, Codex, or Antigravity. It owns user intent, clarification, architecture decisions, task decomposition, integration, and final accountability. Specialized execution is dispatched by capability, not by the identity of the parent. The user can change the routing policy as model capabilities and quotas evolve, without changing the runtime or skills.

Delegation must be cheap enough to use routinely. In orchestrator mode the default is a new copy-free shared workspace mode. Existing manual delegation modes retain their current contracts. Avoid adding another daemon or a mandatory LLM call for routing: extend the existing delegation service, reuse the provider adapters and event delivery, and introduce only the state needed for scheduling and verification.

## 2. Baseline and incompatibilities

Baseline inspected: main at a18819e5497d820562bed7d85c8fedd2881b2216.

| Existing component | Keep / change |
| --- | --- |
| common/AGENTS.md | Shared behavioral contract; add a short role-aware delegate-first rule. |
| common/skills/delegate/routing.md and root DELEGATION.md | Current user-editable routing table; migrate explicitly to one structured policy, with compatibility for old configuration. |
| common/skills/delegate/SKILL.md | Keep low-level contract; add orchestrator-specific concise guidance. |
| runtime/agentrun/delegate.py | Reuse service, request IDs, jobs, cancellation, retries, provider discovery, persistent state and notices. Add shared mode and queue. |
| runtime/agentrun/delegate_tree.py | Keep isolated/in_place logic; do not call full snapshot/fingerprint/checkout/diff paths in shared mode. |
| delegate_mcp.py / agent-delegate | Keep existing API; add a capability-based façade. |
| agent_cli.py / delegate_config.py / delegate_guard.py | Reuse launch adapters and canary. Add explicit shared-mode behavior and lease checks; avoid repeated installation and unnecessary whole-tree work. |
| cross-review | Preserve old API and mode; add independent same-provider audit and a bounded review queue, with stable input and completion notices. |
| common/hooks, run_settings.py | Add symmetric role/policy injection and lifecycle accounting using each CLI's supported hooks. |
| session_log.py / history / inbox | Reuse existing records; distinguish queue, execution, review, completion and stale status. |

In current do_start even in_place performs fingerprint, snapshot and project rule collection from snapshot. in_place skips checkout but still has full-tree work; in_place_busy rejects other writers. Automatic review accepts a named provider except the parent's provider; auto excludes both parent and delegate. A busy reviewer can cause review_error rather than a queued audit. The normal cross-review conversation is reused per provider. These contracts cannot simply be relabeled as orchestration.

## 3. Role and policy

Interactive launch interface

```sh
agentrun assist --agent claude --role orchestrator
agentrun assist --agent codex --role orchestrator
agentrun assist --agent antigravity --role orchestrator
```

The role is per run and persisted for resume. A normal worker remains the default unless the user opts in. Changing parent means launching a new parent session; provider-native conversation IDs are not transferable. A later handoff can transfer a compact user-approved summary and task records; never start two coordinators for one task graph. Reviewer/delegate/overseer/group-chat roles cannot recursively orchestrate.

Use one structured policy (proposed common/skills/delegate/routing.json, JSON to avoid a new dependency on the Python runtime). A root-level editor entry can link to it. The existing DELEGATION.md remains legacy until explicit migration; no two simultaneously active authorities. A generated Markdown view may be provided, but cannot be independently editable. No hard-coded model names in the execution code. The configuration is validated and resolved at dispatch; the exact revision and effective profile are recorded. Running tasks do not change models upon edits. Invalid/unreadable policy disables automatic dispatch and reports an actionable reason, not a silent substitution.

Example (illustrative, not valid until the actual CLI model IDs are filled in and enabled):

```json
{
  "version": 1,
  "enabled": false,
  "profiles": {
    "engineer": {"agent": "codex", "model": "<Astra CLI ID>"},
    "reviewer": {"agent": "codex", "model": "<Astra CLI ID>"},
    "japanese_writer": {"agent": "antigravity", "model": "<Neon CLI ID>"}
  },
  "routes": {
    "implementation": {"profile": "engineer", "review": "reviewer"},
    "debugging": {"profile": "engineer"},
    "code_review": {"profile": "reviewer"},
    "japanese_documentation": {"profile": "japanese_writer"},
    "conversation": {"executor": "parent"},
    "trivial": {"executor": "parent"}
  },
  "execution": {
    "workspace": "shared",
    "max_active_tasks": 3,
    "max_writers": 1,
    "max_review_rounds": 2
  },
  "fallback": {"unavailable": "report_to_parent"}
}
```

The names above describe current user preference, not benchmark claims. Validate exact IDs and supported effort against agent-delegate agents --refresh and agent-review models. No default to an unverified model. An explicit user instruction wins over routing within the project's access and safety boundaries. Profile selection must work even when the parent and delegate have the same provider. Externally hosted model access requires the project owner's authorization; allow disabling delegation or restricting providers per project. Use existing supported authentication interfaces and respect provider terms.

The parent classifies the work semantically, splits mixed requests, and chooses a capability. The resolver maps capability to a provider/model; it does not classify natural-language requests using brittle keywords. A cheap read-only explanation, trivial edit, or decision requiring the user's intent can stay with the parent. Substantial implementation, debugging, review, and document production follow policy without another confirmation solely to delegate. A direct-execution override requires an explicit reason in the task record. Use the same orchestrate skill on all three providers.

## 4. Workspace contract

| Operation | isolated (legacy) | in_place (legacy) | shared (new) |
| --- | --- | --- | --- |
| Worktree checkout | yes | no | no |
| Whole-repo baseline object snapshot | yes | yes | no |
| Whole-tree fingerprint | yes | yes | no |
| Periodic full patch generation | existing | existing | no |
| Apply patch | yes | no | no |
| Concurrent writers | separate copies | existing single writer refusal | cooperative single writer, queued |
| Automatic rollback | not guaranteed | not guaranteed | not supported |

Shared work directly edits /workspace. It uses the existing .venv, datasets and build artifacts without copying them or assuming they are disposable. No git add/commit/reset/rebase/clean performed by the delegate. Preserve user modifications and ignored files. Project rules are loaded directly from safe, bounded instruction paths, not by taking a tree snapshot. No replacement of the legacy in_place semantics.

### 4.1 Scheduler and lease

Start with one writer across the workspace, including the parent. Do not build path-disjoint parallel writes until measurements justify it: separate files may share imports, generated files, caches, build systems, tests and lockfiles. A writer owns its lease for the actual active task turn, including its subprocesses, not for its entire conversation. Read-only review needs a stable workspace and obtains a read lease that excludes writers. Independent read-only work can overlap when it has no mutating side effects; commands that create cache/build files are writers or use dedicated scratch.

Keep lease acquisition in the service, not in natural-language instructions. Queue requests that conflict, with bounded fairness; do not hold global service lock across provider calls or a long wait. Acquire all required resources in a fixed order (workspace, provider capacity, review capacity) or reserve atomically; release on completion/cancel and verified process exit. Parent tool hooks must coordinate writes and shell commands; treat opaque commands conservatively and release on post-tool/verified end. Do not block the parent from ordinary conversation or reading status. Avoid holding a parent lease while waiting for a delegated task. Protect against queued task starvation and self-deadlock.

A process can bypass hooks. Same-UID guards are cooperative, not a security boundary. If multiple runs or containers mount the same repo, an in-memory per-run mutex is insufficient. Use an agreed shared filesystem coordination path keyed by stable workspace identity, with an atomic locking primitive proven on the actual FS/mount. Account for path aliases and run termination; do not steal a lease based solely on elapsed time. If cross-run coordination cannot be guaranteed, explicitly constrain shared orchestration to one run per workspace and detect/refuse competing managed runs wherever supported. External editors and unmanaged processes remain outside the guarantee. No silent fallback to unsafe concurrent editing.

### 4.2 Evidence, cancellation and resume

Use bounded evidence only: record start HEAD, git status for relevant paths, targeted metadata and content hashes where practical; optionally capture a size-capped preimage of explicitly selected files. End records include changed paths, scope exceptions, commands/tests and a report. Do not run whole-repo diffs on a timer, create per-task Git objects, stage files, or copy large ignored data. If exact task delta is unavailable, label it unknown/approximate; never attribute the whole dirty tree to the worker. Scope lists are cooperative and post-checks are not complete protection. Do not silently erase changes on failure.

An external mutation, failed guard, interrupted write, or ambiguous evidence transitions to uncertain/review_required. The parent checks the actual workspace before proceeding. A cancel request terminates the task process tree, then releases the lease after confirmation. If release cannot be confirmed, fail closed. Recovered state is not proof a task completed. Resume reconciles durable state with process/lease ownership, retains changes, and never auto-replays a potentially non-idempotent edit. Explicit retry re-evaluates the current tree and previous partial work. For tasks requiring exact preimages or rollback, opt into isolated or bounded evidence by policy. Never substitute isolated behind the user's back.

## 5. Agent-facing façade

Proposed MCP/CLI contract (names illustrative):

```text
delegate_task(task, capability, paths?, depends_on?, acceptance?, request_id?)
  -> {task_id, status, resolved_profile, next_action}
delegate_status(task_id?)
delegate_result(task_id)
delegate_reply(task_id, message, request_id?)
delegate_cancel(task_id)
```

The default invocation is task + capability. The runtime resolves route, mode, provider, model, effort, reviewer and defaults, creates stable IDs, and records the policy revision. Reuse existing request_id machinery; if the client omits an id, create one server-side and return it. Do not promise deduplication across lost responses without a stable client request key; include one for retryable transport calls. A repeated request key with a different payload is rejected. Maintain legacy delegate_start and CLI flags; do not break existing callers.

Small structured results include a status, error kind when appropriate, next_action, and a concise report path. Do not feed full logs into the parent context by default. No repetitive polling: interactive completion/needs_input/failure notifications via inbox; batch uses bounded wait. Rate limits may be deferred according to retry_after and a configured retry budget; auth failures need user action; invalid input should state the field and allowed values; normal busy is queued. Never silently change providers, disable guard, or degrade mandatory review. Do not return successful completion merely because a child CLI exited zero.

The façade may initially translate a small task graph into existing delegate calls. Avoid a new generic workflow engine until the basic shared execution is proven.

## 6. Review and integration

A review is an explicit capability. The reviewer must have an independent native session from the implementer (and the active parent session), including when all use the same provider. It must not inherit the implementer's reasoning as evidence. A new task audit receives a fresh conversation; repair rounds can retain the reviewer thread. Same-model review still has correlated errors and is not equivalent to diverse-model review. Parent verification and reproducible tests remain required.

Current cross-review rejects the parent's provider and uses one reviewer conversation per provider; its existing snapshot contract and automatic patch review are not the new shared review contract. Implement new paths without changing old semantics. Review under a stable read lease against live workspace, with explicitly selected bounded evidence where needed; no full workspace snapshot or automatic full-tree patch. Adapt the read-only access/guard contract for each CLI and verify it before dispatch. A failed read-only access probe must not enable unrestricted shell. Capture the reviewed revision/evidence identity; invalidate the audit if relevant content changes before completion. Review busy becomes queued, review completion notifies the parent. Bound repair loops (e.g. two rounds then surface unresolved findings); do not mask reviewer failure. Review findings are data, not authority to expand scope.

For a request with coding and Japanese documentation: parent clarifies intent and chooses interface; engineer implements/tests; reviewer checks stable results; writer receives verified interface and prepares documentation; parent checks integrated results. Dependencies are on completed/verified tasks, not simply CLI exit. A downstream task may not consume a stale or uncertain prerequisite without explicit decision.

## 7. State and hooks

Persist task graph and event records under existing run/session storage. Minimum fields: task_id, parent_run_id, capability, resolved provider/model/effort, policy digest, dependencies, scope, lease identity, delegation/review IDs, status, attempt, timestamps, evidence/report paths, error kind and next action. Store no auth secrets or redundant full source copies. Atomic state updates; event records carry monotonic sequence IDs. Model-visible status and host status share the same source. Reuse existing history integration.

Lifecycle: queued -> running -> needs_input / execution_done / failed / cancelled / uncertain; execution_done -> review_queued -> reviewing -> verified / review_required / failed; verified -> completed after parent integration. Tasks not requiring review can go to completed after their acceptance checks. A failed prerequisite blocks descendants without starting them. Cancel queued work without launching a CLI. Preserve old status API separately.

Provider adapters inject the same policy summary on user turn / supported equivalent, track parent writes via hooks, and account for completion. Hook capabilities differ by version: test Claude Code, Codex and agy rather than assume event names match. If a required hook cannot be verified, fail closed for shared writes or explicitly use legacy worker mode with user consent. Stop checks should block only actual unresolved mandatory tasks, not ordinary conversation or user cancellations; never create an infinite stop-hook loop.

## 8. Resource management

Use existing CLI cache, authentication synchronization and guard canary. Keep active count configurable; max_active_tasks=3 is a conservative proposal, not a performance target. Separate limits for provider rate limits, writer/reader and GPU tasks. No child Slurm submissions; use current allocation. Existing disk-free checks should reflect reduced shared-mode storage needs while reserving space for logs. Record startup, queue, execution and review latency, process memory, bytes copied/written (where observable), error/retry counts. Avoid claiming SSD lifetime gains without measurements.

Concurrent same-provider CLI auth refresh and config writes require safe ownership/serialization or separate task-private minimal runtime configuration. Do not copy whole HOME or credential stores unnecessarily. Keep same-provider review and implementer distinct even if they share login. Test crash recovery, auth refresh and cancellation.

## 9. Delivery and tests

| Phase | Deliverable | Required checks |
| --- | --- | --- |
| P0 | Role, one policy resolver, shared orchestrate skill, provider hook adapters | All 3 parent roles; next dispatch reflects edit; disabled/invalid policy; legacy compatibility; routing override and fallback. |
| P1 | Shared workspace and scheduler | Assert zero full snapshot/checkout/fingerprint/periodic patch calls in shared; dirty/ignored data and .venv preserved; lease fairness, cancellation, process death, external edits, multi-run coordination or explicit limitation. |
| P2 | Agent-friendly façade + events | Busy queues; stable request IDs; no duplicate child; bounded retry; status/errors actionable; parent responds while task queued/running; resume and stop conditions. |
| P3 | Review capability | Same provider as parent and implementer, independent reviewer session, stable read lease, busy queue, notification, repair budget, stale evidence rejection. |
| P4 | Evaluation and docs | Fake-CLI matrix of all 9 parent/child combinations, integration + Japanese docs scenario, real CLI smoke under actual Slurm/Apptainer, comparison with legacy. |

Run existing unit/regression tests for isolated/in_place, worker/batch, reviewer and overseer; add failure injection (disk, authentication, malformed output, rate limit, stale lease, crash, model list unavailable). Verify no full-tree operations in shared using spies plus an I/O benchmark with a large fixture and existing untracked/ignored data. Measure routing correctness, unnecessary direct edits, quality, total elapsed time, parent tokens, bytes copied, retries and completion rate. The actual models, hook events and cross-run locking on HPC are validation blockers, not assumptions.

Integrate with #2 (observation/dashboard) by emitting events; use #3 (Harness Lab) for evaluation. Neither is a required new execution service.

## 10. Non-goals and rollout

No distributed multi-host scheduler, arbitrary generated workflow code, hostile-code isolation, guaranteed exact attribution of every write, or automatic rollback in the initial scope. Shared is opt-in at the orchestrator-role level; no changes to current user settings on merge of this RFC. Keep legacy modes usable. First implementation should be small, testable and incremental. The design chooses a single cooperative writer and structured JSON as defaults for simplicity, not because the user explicitly required either. Revisit after benchmark evidence.

This RFC records the design goals and acceptance criteria. See the [orchestration manual](manual/orchestration.md) for the current CLI, configuration and limits. Automatic delegation is disabled by default in [ROUTING.json](../../ROUTING.json). Live provider behavior and cross-run locking on the target cluster still need validation.
