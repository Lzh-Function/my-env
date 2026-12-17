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

The shipped [policy](../common/skills/delegate/routing.json) is live in orchestrator sessions. Selecting the role on the CLI or in the wizard opts in. The top-level `enabled` switch lets the operator suspend dispatch. Worker sessions keep their existing `DELEGATION.md` policy. The [operator guide](manual/orchestration.md) describes the current defaults.

The parent classifies each task by size. The runtime resolves a profile and its optional `by_size` entry at admission. A rule can supply a default size, including large for an automatic review. Codex and Claude use a reasoning effort and agy uses an effort-specific model ID. A queued job keeps its selection until explicitly replanned. The CLI catalog is checked before launch.

The parent classifies the work semantically, splits mixed requests, and chooses a capability. The resolver maps capability to a provider/model; it does not classify natural-language requests using brittle keywords. A cheap read-only explanation, trivial edit, or decision requiring the user's intent can stay with the parent. Substantial implementation, debugging, review, and document production follow policy without another confirmation solely to delegate. A direct-execution override requires an explicit reason in the task record. Use the same orchestrate skill on all three providers.

## 4. Workspace contract

| Operation | isolated (legacy) | in_place (legacy) | shared (new) |
| --- | --- | --- | --- |
| Worktree checkout | yes | no | no |
| Whole-repo baseline object snapshot | yes | yes | no |
| Whole-tree fingerprint | yes | yes | no |
| Periodic full patch generation | existing | existing | no |
| Apply patch | yes | no | no |
| Concurrent writers | separate copies | existing single writer refusal | disjoint scoped editors or one exclusive writer |
| Automatic rollback | not guaranteed | not guaranteed | not supported |

Shared work directly edits /workspace. It uses the existing .venv, datasets and build artifacts without copying them or assuming they are disposable. No git add/commit/reset/rebase/clean performed by the delegate. Preserve user modifications and ignored files. Project rules are loaded directly from safe, bounded instruction paths, not by taking a tree snapshot. No replacement of the legacy in_place semantics.

### 4.1 Scheduler and lease

A direct writer, including a foreground parent shell command, holds the workspace exclusively while using live files. Investigations, reviews and scoped text editors take a short lease to capture inputs. They release it before model lookup and inference. Each provider receives a fresh conversation, temporary input directory and private home. The parent can run tests, inspect logs or work on other files during inference. The scheduler still reserves task capacity and declared paths against conflicting child edits. A queued overlapping edit keeps its place. Independent scoped editors and readers can run together.

Before publishing proposed edits, the service verifies provider exit, takes a publication lease and checks the original bytes, permissions, project rules, prerequisite files and approvals. Active parent commands and reads exclude publication. Disjoint proposals can publish together. A conflict preserves the proposal and never triggers automatic replay. If cleanup is uncertain the service quarantines the workspace, including across service restart.

Keep lease acquisition in the service, not in natural-language instructions. Queue requests that conflict, with bounded fairness; do not hold global service lock across provider calls or a long wait. Acquire all required resources in a fixed order (workspace, provider capacity, review capacity) or reserve atomically; release on completion/cancel and verified process exit. Parent tool hooks must coordinate writes and shell commands; treat opaque commands conservatively and release on post-tool/verified end. Do not block the parent from ordinary conversation or reading status. Avoid holding a parent lease while waiting for a delegated task. Protect against queued task starvation and self-deadlock.

A process can bypass hooks. Same-UID guards are cooperative, not a security boundary. If multiple runs or containers mount the same repo, an in-memory per-run mutex is insufficient. Use an agreed shared filesystem coordination path keyed by stable workspace identity, with an atomic locking primitive proven on the actual FS/mount. Account for path aliases and run termination; do not steal a lease based solely on elapsed time. If cross-run coordination cannot be guaranteed, explicitly constrain shared orchestration to one run per workspace and detect/refuse competing managed runs wherever supported. External editors and unmanaged processes remain outside the guarantee. No silent fallback to unsafe concurrent editing.

### 4.2 Evidence, cancellation and resume

Use bounded evidence only: record start HEAD, git status for relevant paths, targeted metadata and content hashes where practical; optionally capture a size-capped preimage of explicitly selected files. End records include changed paths, scope exceptions, commands/tests and a report. Do not run whole-repo diffs on a timer, create per-task Git objects, stage files, or copy large ignored data. If exact task delta is unavailable, label it unknown/approximate; never attribute the whole dirty tree to the worker. Scope lists are cooperative and post-checks are not complete protection. Do not silently erase changes on failure.

An external mutation, failed guard, interrupted write, or ambiguous evidence transitions to uncertain/review_required. The parent checks the actual workspace before proceeding. A cancel request terminates the task process tree, then releases the lease after confirmation. If release cannot be confirmed, fail closed. Recovered state is not proof a task completed. Resume reconciles durable state with process/lease ownership, retains changes, and never auto-replays a potentially non-idempotent edit. Explicit retry re-evaluates the current tree and previous partial work. For tasks requiring exact preimages or rollback, opt into isolated or bounded evidence by policy. Never substitute isolated behind the user's back.

## 5. Agent-facing façade

Primary MCP calls

```text
delegate_plan(plan_id?, goal?, decisions?, acceptance?, next_steps?, close?, abandon?, reopen?, all?, offset?, if_revision?)
delegate_parent(reason?, exclusions?)
delegate_list(path?, recursive?, offset?, limit?)
delegate_search(query, path?, offset?, limit?)
delegate_read(path, offset?, sha256?)
delegate_read_artifact(path, offset?, tail?, sha256?)
delegate_process(name, tail?)
delegate_task(task, capability, paths?, acceptance?, plan_id?, depends_on?, required?, size?, language?,
              request_id?, override?, reason?, policy_digest?, parallel?, effort?, parent_review?, exclusions?)
  -> {task_id, status, resolved_profile, next_action}
delegate_task_status(task_id?, plan_id?, wait_seconds?)
delegate_wait_any(timeout?)
delegate_task_wait(task_ids, timeout?)
delegate_task_result(task_id)
delegate_task_control(task_id, operation, message?, request_id?, ...)
```

Read-only tasks accept explicitly selected subdirectories. The service expands eligible paths once, with a hard budget of 256 files and 16 MiB. It records the exact inputs and skipped entry counts. Explicitly supplying a directory on replan selects it again. Writers and their mandatory reviews retain exact file scopes of up to 64 files and 2 MiB. Searches are paged and literal. Process inspection reads only this run's matching procwatch records and default logs, without following configured paths or changing procwatch's own seen flag. A successful terminal read records the exact process generation separately to retire its reminder.

With a healthy watcher and listener, `await_notice` lets the parent finish the turn. Stop rechecks liveness, pending results and unconfirmed decisions. A run-local watcher reconciles delivery and receipt IDs. There is no five-minute call to the parent model during passive waiting. A verified listener can still fail later. If every route disappears, notifications remain available to a future hook and the operator can check `agentrun send --status`.

Only on degraded delivery, interactive parents can use `delegate_wait_any` or a standalone `agent-delegate wait-any --timeout 300` across orchestration tasks, legacy delegations, cross-reviews, procwatch and the inbox. This wait reads run-local state without the service socket or a workspace lease. It returns on a change needing attention or after 1–540 seconds. A Stop hook checks unfinished work and unread results even when a notice was claimed. The capsule separately reconciles missing process notices and prompts once for results still unread after delivery. Neither path accepts a result or restarts a job. See [session messages](SESSION_MESSAGES_DESIGN.md).

The default invocation is task + capability. The runtime resolves route, mode, provider, model, effort, reviewer and defaults, creates stable IDs, and records the policy revision. Reuse existing request_id machinery; if the client omits an id, create one server-side and return it. Do not promise deduplication across lost responses without a stable client request key; include one for retryable transport calls. A repeated request key with a different payload is rejected. Maintain legacy delegate_start and CLI flags; do not break existing callers.

Small structured results include a status, error kind when appropriate, next_action, and a concise report path. Do not feed full logs into the parent context by default. No repetitive polling: interactive completion/needs_input/failure notifications via inbox; batch uses bounded wait. Rate limits may be deferred according to retry_after and a configured retry budget; auth failures need user action; invalid input should state the field and allowed values; normal busy is queued. Never silently change providers, disable guard, or degrade mandatory review. Do not return successful completion merely because a child CLI exited zero.

The parent can revise a waiting task with `task_control replan` before releasing the last prerequisite. A revision retains the task ID, dependents, required status and acceptance criteria. Cycles and cross-plan edges are refused. For reviewed findings the parent can assign a different implementer or add evidence-gathering steps while preserving the original files, baseline and audit budget. Each revision is recorded, and the plan can be inspected through the same CLI and MCP transports.

## 6. Review and integration

A review is an explicit capability. The reviewer must have an independent native session from the implementer (and the active parent session), including when all use the same provider. It must not inherit the implementer's reasoning as evidence. A new task audit receives a fresh conversation; repair rounds can retain the reviewer thread. Same-model review still has correlated errors and is not equivalent to diverse-model review. Parent verification and reproducible tests remain required.

Legacy cross-review maintains its own conversation and patch contract. Orchestrator audits use the bounded before/after inputs captured under a short read lease. Unchanged files need only the current copy. Codex uses the rooted capsule-input MCP server even on hosts with a working nested sandbox. Claude and agy use restricted native reads. The runtime validates input identity after the provider returns when the workspace is free, then checks it again at confirmation. If a parent tool is active, the completed report is preserved and the first check is deferred. Changes invalidate acceptance. Replan a stale read or unpublished proposal, and recheck an integrated implementation within its remaining review budget. Read-only prerequisite chains are validated back to the last integrated writer. Keep reviewer findings within the declared scope.

For a request with coding and Japanese documentation: parent clarifies intent and chooses interface; engineer implements/tests; reviewer checks stable results; writer receives verified interface and prepares documentation; parent checks integrated results. Dependencies are on completed/verified tasks, not simply CLI exit. A downstream task may not consume a stale or uncertain prerequisite without explicit decision.

### Direct parent edits

The optional `orchestration` block adjusts role reminders, small-edit exceptions, independent review and the degree of enforcement. The default balanced setting lets the first substantial change complete, then asks the parent to delegate further substantial work or supply a request-scoped reason. Reads, tests, small corrections and session logging stay available. The strict setting checks the projected scope before the first significant edit. Advisory mode only prompts. These checks are cooperative. The runtime observes recognizable tool metadata and never scans the repository to infer changes from arbitrary code.

The parent work record in `orchestration/parent-work.json` preserves an outstanding review across user requests and same-session restarts. Direct exceptions expire. A `parent_review` task is an independent read-only audit of current files with no invented baseline. The parent checks tests and confirms the result. Approval requires a clean structured verdict, exact file coverage and unchanged evidence. The parent record clears only after all current tracked files are covered by fresh approved groups or documented exclusions. A later edit changes the revision and invalidates prior coverage. Approval is separate from delivery, result retrieval and a user request to pause.

## 7. State and hooks

A durable plan stores parent-authored goals, short decisions, acceptance criteria and next steps in `orchestration/plans.json`. Task state and dependencies come from the coordinator. Archived plans never trigger execution. On resume the first plan or policy call reconciles interrupted work. The small hook index contains only validated IDs, counts and times. No note, command or result body becomes a hook instruction.

The role reminder uses [Claude Code SessionStart](https://code.claude.com/docs/en/hooks#sessionstart) and [Codex SessionStart](https://learn.chatgpt.com/docs/hooks#sessionstart) for startup, resume and compaction. For [Antigravity PreInvocation](https://antigravity.google/docs/hooks/), the adapter compares a digest of the user input and the invocation and step counts. A decreasing count is a heuristic. Further reminders occur on user requests, routing changes and result notifications. A repeated invocation alone does not append another role reminder.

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

Distributed scheduling, arbitrary generated workflow code, hostile-code isolation, guaranteed attribution of every write and automatic rollback remain outside this scope. Direct edits remain exclusive. Scoped parallel edits use structured proposals on bounded file inputs.

See the [orchestration manual](manual/orchestration.md) for the current CLI, configuration and limits. Worker is the default role. Opting into the orchestrator role enables automatic dispatch with the shipped [ROUTING.json](../../ROUTING.json). Live provider behavior and cross-run locking on the target cluster still need validation.
