# Shared orchestration evaluation

[Issue #4](https://github.com/Lzh-Function/my-env/issues/4) · [PR #6](https://github.com/Lzh-Function/my-env/pull/6) · [Setup and recovery](manual/orchestration.md)

On 2026-12-14 the local WSL2 machine ran Claude Code 2.1.346, Codex CLI 0.177.4 and agy 1.5.30. The CLI catalogs accepted the following selections. Account entitlements can differ. The runtime checks the catalog again before dispatch.

| Use | CLI | Model selection | Effort |
| --- | --- | --- | --- |
| Implementation and review | Codex | `gpt-6.3-astra` | `medium` |
| Japanese documentation | agy | `gemini-4-neon-medium` | Included in the ID |
| Claude matrix cases | Claude Code | `sonnet`, resolved to `claude-sonnet-5-5` | `medium` |

The table describes the original P4 measurements at `99368ed`. The first two rows are editable in [ROUTING.json](../../ROUTING.json). The Claude selection is specific to the smoke test. The tests used disposable repositories with synthetic contents. The current defaults enable delegation when the user chooses the orchestrator role and use high effort for automatic reviews.

## Parallel editing and replanning

The follow-up native test used a Codex parent probe and a driver that submitted two independent edits to separate Codex sessions. The driver requested standard and large work. The coordinator selected medium and high respectively. The two implementation turns overlapped for 13.64 seconds. Both independent reviews used high effort. The driver revised a pending investigation to depend on both implementations, preserving its ID and receiving revision 1. The small investigation used low effort. All three tasks completed after checking both functions, the unrelated dirty file and the Git index.

The driver controls the task graph in this test. The natural-language test below lets the parent choose the graph. It accepts separate tasks for implementation and tests if the scopes are disjoint and each task receives its own independent audit. The Japanese guide must still go to agy.

With the updated skill and the same Japanese request, the parent independently chose scoped edits for `code.py`, `test_double.py` and `GUIDE.md`. The first run exposed a fixture assumption that code and tests always formed a single task. After the fixture was updated to check coverage and review per task, a fresh run completed both Codex implementations, two separate Codex reviews and the agy guide with zero provider errors. Both modes passed the output, example coverage, dirty file and Git index checks. Worker took 25.24 s and orchestrator took 120.67 s. These are single-run observations. The timings in the next section describe the original P4 comparison.

## Native CLI matrix

Each real parent CLI ran the probe through its tool hooks. The driver then submitted the same one-file change through the coordinator for each provider. Each cell required a guarded write, a read-only review by the same provider in a different conversation, a preserved untracked file and successful confirmation. The driver selected the routes for these nine cases. The next section tests whether the parent chooses them itself.

Elapsed seconds from task creation to verification in the first local run, rounded to the nearest second, excluding the parent probe and confirmation.

| Parent | Codex writes and reviews | Claude writes and reviews | agy writes and reviews |
| --- | ---: | ---: | ---: |
| Codex | 33 | 19 | 51 |
| Claude | 36 | 17 | 59 |
| agy | 37 | 18 | 55 |

All 9 pairs completed on the first run with 18 successful provider turns and zero retries. In a second run 8 pairs completed. The agy parent with a Claude child stopped at `changes_requested` (`unresolved_findings`). The original finding was not retained. A fresh run of that pair with the same task passed in 15.83 seconds with full review coverage and zero findings. This was a separate run. The driver never confirms a rejected change. It now reports the verdict, coverage and counts without logging the review text.

The tests use noninteractive CLI input with interactive session metadata. This exercises the native hooks and provider transports. Human typing and terminal rendering are outside this measurement.

## One natural-language request

The same Codex parent received the same Japanese request in two clean fixtures. Fix `double(n)`, add tests for zero, negative and positive integers, review the fix, verify the tests and write a Japanese guide with an example for `double(-3)`. The prompt did not request delegation. The worker used direct edits. The orchestrator used the common skill and the delegation MCP server.

| Outcome | Worker | Orchestrator |
| --- | ---: | ---: |
| Requested roles performed by delegates | 0/3 | 3/3 |
| Delegated roles matching the preferred route | — | 3/3 |
| Failed provider attempts / extra attempts | 0 / 0 | 0 / 0 |
| Parent elapsed time | 30.17 s | 145.99 s |
| Parent input tokens, including cache hits | 70,721 | 266,690 |
| Cached input tokens | 66,304 | 237,952 |
| Parent output tokens | 684 | 1,445 |
| Correct result, tests, Japanese example and original notes | Pass | Pass |

The orchestrator sent the code and tests to Codex, received an independent Codex review, confirmed integration and assigned the guide to agy. Each run passed the external integer checks and the generated tests. The guide contained the expected negative example and the unrelated dirty file survived. The parent usage fields come from Codex's completed turn. Delegate tokens are separate. For this small change the extra review and handoffs cost time and parent context. One sample per mode cannot establish a general quality or speed advantage.

An earlier trial exhausted both review rounds because a static reviewer requested test output it could not see. The reviewer now checks code and test coverage, and the parent must verify execution before confirming. If the assignment explicitly requires a test log, it still belongs in the review scope. The same request then completed without a repair.

## Workspace overhead

[The offline benchmark](../tests/benchmark_orchestration.py) runs the real delegation service with a fixed synthetic writer. Each fresh Git repository has an unrelated 8 MiB untracked file, an ignored 8 MiB virtual environment fixture and a pre-existing edit. The three modes rotate order over three trials each. The benchmark times one write through integration with independent review disabled for all three. It checks the resulting files, original notes and both large files.

| Median | Time to writer adapter | Time through integration | Bytes in work/ | Bytes in objects/ |
| --- | ---: | ---: | ---: | ---: |
| isolated | 437 ms | 821 ms | 8,390,171 | 8,391,553 |
| in_place | 414 ms | 764 ms | 0 | 8,391,905 |
| shared | 250 ms | 570 ms | 0 | 0 |

Sizes are logical file lengths remaining in the two delegation directories. The service still writes status, logs and bounded evidence. These figures measure neither total device writes nor SSD lifetime. The compound regression also fails on calls to full snapshot, checkout, fingerprint, diff or review capture.

## Parent operations during delegation

On 2026-12-16 the local Docker matrix exercised all nine parent and reader combinations with real Slurm and Apptainer and fixture providers. For each parent, the Codex fixture paused after receiving a chapter selected by directory. The parent ran a foreground command that listed the directory and edited an unrelated file, searched chapter text, and inspected a failed procwatch record and its log. The investigation then finished and the parent confirmed it.

The local stdio test holds a real MCP wait open while the same connection handles discovery and log requests. Separate tests cover concurrent scoped proposals, input changes, approval withdrawal, deferred checks, interrupted provider cleanup and recovery. A compatibility check used an isolated service from `e128260` with the updated CLI. The old investigation finished without restarting that service.

The offline benchmark again found zero bytes in `work/` and `objects/` for shared execution across three trials. Captured tasks still write the selected inputs to a temporary directory. The tests check that the directory is removed and that identical review preimages are stored once. These checks use synthetic data and do not measure live model quality or site-specific HPC behavior.

## Event delivery and parent recovery

On 2026-12-17, real Claude Code and Codex terminals ran against local HTTP fixtures in tmux. A procwatch process ran longer than five minutes with its primary notification disabled. Without any new keyboard input, neither terminal made an extra model request during the first 301 seconds. The local watcher recovered the exit event in both cases. These are single observations on the test machine.

| Parent | Process exit code | First delivery after exit | Route |
| --- | ---: | ---: | --- |
| Claude Code | 1 | 6.39 s | Native hook |
| Codex | 7 | 6.35 s | Terminal relay |

The test with simulated terminal screens and real processes covered all three parents, including agy. It observed zero additional turns at 305 seconds and one initial delivery per job after exit. The Claude listener termination test exercised the fallback to the terminal. The tests did not inspect a Remote Control client. A hook handoff, a line in the parent's reply, result retrieval and explicit confirmation are recorded separately. Closed CLIs, unsent drafts and permission prompts can still delay delivery.

The local Slurm and Apptainer matrix used fixture providers. Each parent checked the plan while a reader was active, confirmed three readers, made a substantial direct edit and requested an independent review. Fetching the review left the obligation open until explicit confirmation. Other offline cases cover role reminders, stale approvals, overlapping reviews, interrupted commands, plan recovery and the degraded foreground wait. In three new shared-workspace benchmark runs the median size in both delegation directories measured above remained zero.

### Live provider checks on 2026-12-17

Each parent ran the hook probe once. The driver selected the child and submitted a one-file integer fix in a disposable repository, with no automatic retries. Successful pairs passed the code, index and unrelated-file checks, used separate child conversations for work and review, confirmed the result and closed the plan.

| Parent | Child | Seconds to final task state | Result |
| --- | --- | ---: | --- |
| Claude Code | Codex | 44.44 | Verified, full review coverage and zero findings |
| Codex | agy | 79.98 | Verified, full review coverage and zero findings |
| agy | Claude Code | 1.53 | Work attempt ended in `unknown`. No review or confirmation |

The last run originally reported `refusal`. A separate offline test with the real Claude Code binary reproduced that classification on an HTTP 400 response containing zero-valued `subagent_stats.refused` counters. The runtime now ignores that telemetry, and the driver reports the failed phase and numeric API status if present. The original temporary output was already removed, so the cause of the live failure remains undetermined. With external networking disabled, simulated agy calls through the actual hooks and a real Claude Code child passed the edit, review and confirmation flow against a local endpoint. A synthetic error left the task unconfirmed and queued a notice. This does not count as a successful live rerun.

### agy parent and Claude Code child after login renewal

A later run of that single pair reported an expired Claude OAuth session. The live matrix now checks the staged Claude login before the parent probe whenever the selected pair uses Claude. A single-pair run stages only the two selected logins. A failed or interrupted writer still requires inspection of the workspace before any further edits.

After login renewal, three separate disposable runs used the agy parent probe and a Claude Code child (`claude-sonnet-5-5`). The driver submitted each task and kept the same acceptance checks throughout.

| Review instructions | Seconds | Outcome |
| --- | ---: | --- |
| Original | 15.85 | Approval with a different path set. Left unconfirmed. |
| Request the exact workspace-relative keys from the manifest | 20.72 | Full coverage with three findings despite an approval. Left unconfirmed. |
| Also separate supporting evidence from unresolved findings | 26.44 | Verified, full coverage, zero findings and zero questions. Confirmed and closed. |

The successful run used different conversations for the edit and review. It preserved the untracked file and the index and passed the integer checks. When an otherwise clean approval has a different path set, the coordinator now recommends a fresh review of the existing edit via `recheck` if the review budget permits. It never accepts such an approval.

### Here-documents and parent leases

An offline test ran the parallel parent and procwatch hooks using the three CLI payload formats. With the hooks from `c9a359a`, a literal TeX column separator in a here-document triggered a procwatch denial after the parent reserved the workspace. A subsequent `pwd` was blocked. With `172bfa4`, both hooks denied that table before reservation, but a Bash command resembling a patch could still leave a reservation behind.

In each isolated mount namespace, the test replaced the files in the mounted directories while retaining the session and the abandoned reservation from `c9a359a`. The same parent's Stop event cleared the reservation. Both `pwd` and writing the TeX table then succeeded. This checks new hook invocations and leaves already-running service code outside the test. The Slurm matrix exercises the registered extension with each fixture CLI, checks the table bytes, omits Post on denial and verifies that another active command keeps its reservation.

## Supplemental evidence and image reviews

On 2026-12-18, offline tests used fixture providers with all nine combinations of Claude Code, Codex and agy as parent and reviewer. Each parent could attach a CSV and two PNGs to a pending review on the original task. The local Slurm and Apptainer cluster also exercised all three parents with nine images, two groups and an explicit final confirmation. These tests check file delivery, scope and workflow decisions. They do not measure a model's visual judgment.

A separate upgrade check created a pending review with the service from `e128260`. Its reviewer received only `README.md` after a reply with extra paths. The updated service reopened the same ledger and accepted one CSV and 45 synthetic PNGs (32,720,739 bytes in total). Six fresh reviewer sessions covered all 45 images exactly once, with the CSV in every group. The task completed in one review round with only the original edit.

The regression tests hold the last group open and check that the parent can read unrelated files while confirmation and dependent work remain pending. They also interrupt the second group and simulate a timeout on group 17 of 17. A deliberate retry resumes the unfinished group. Replacing evidence or changing an accepted prerequisite invalidates earlier approvals. The [operating guide](manual/orchestration.md#監査に生成物を追加する) covers attachment limits and recovery.

## Plan selection and Stop hooks

On 2026-12-18 the service at `5f8e91b` produced two stale investigations in a synthetic older plan. The parent had read both reports before changing the inputs and attempting confirmation. Both IDs were still in the Stop hook's wait list. Loading that ledger in the updated service left zero wait entries, no new notifications during five checks and no additional provider calls. The task with remaining budget retained its explicit replan option. Both reports remained readable after archival and neither task was accepted.

The live checks used Claude Code 2.1.346, Codex CLI 0.177.4 and agy 1.5.30. Each real parent ran a shell hook probe. The test driver assigned an edit to the selected CLI and checked its independent review session, plan switching, deferral during a write lease, verification after release and receipt handling. No further Stop request occurred after confirmation. Timings cover task execution and review, excluding the parent probe.

| Parent | Implementation and independent review | Seconds | Result |
| --- | --- | ---: | --- |
| Claude Code | Codex | 41.27 | Approved, full coverage, zero findings |
| Codex | agy | 60.69 | Approved, full coverage, zero findings |
| agy | Claude Code | 21.51 | Approved, full coverage, zero findings |

The three parent adapters also ran offline with a blocked writer, a released workspace, a partly resolved list of results and a later review on the same ID. These checks cover the hooks and service. They do not establish what a person saw in a Remote Control client.

## Public research and mounted data

The offline research matrix exercises all nine parent and specialist combinations. Each parent
initializes its native hook, confirms a citation, hands it to a mounted-data reader, then checks
a scoped proposal and its independent review. The test substitutes the provider response and
remote index. It uses the real task service, input tool server and data receipts. The Docker
fixture also launches Slurm and Apptainer with a read-only `/data` mount and checks the archived
counts. A separate local test samples the end of an 8 GiB sparse file without copying it.

The opt-in `research` smoke below uses an isolated repository, a real parent hook and one real
specialist. The test harness submits the public assignment, retrieves the result, checks the
arXiv abstract URL, title and first author against the tool receipt, and confirms the task. The
printed counts distinguish successful index lookups from direct fetches. The test also checks
notification delivery, workspace integrity and plan closure. The CLI output and temporary
login copies are removed on exit. A deployment still needs outbound HTTPS from the compute
node. A proxy-only site may need to use locally approved evidence instead.

### Live checks on 2026-12-24

Each pair looked up [Attention Is All You Need](https://arxiv.org/abs/1706.03762).
Each child completed in one attempt with one successful search and one direct fetch.
The recorded time covers the delegated task, starting after the parent hook probe.

| Parent CLI | Child CLI | Seconds | Source and citation | Notification and acceptance |
| --- | --- | ---: | --- | --- |
| Claude Code | Codex | 27.94 | Passed | Passed |
| Codex | agy | 43.54 | Passed | Passed |
| agy | Claude Code | 20.59 | Passed | Passed |

The parent hook and specialist used live models. The harness handled task submission and
acceptance, so this measures transport and evidence delivery. Autonomous task selection and
network reachability on a particular Slurm site still depend on the deployment. The mounted
data tests used generated files and fixture providers.

## Reproduction

Run from `one-node-slurm-agents-capsule`. These checks use fixture providers. The last command starts an isolated Docker Compose cluster with real Slurm and Apptainer and requires the [Docker test prerequisites](../tests/slurm/docker/README.md).

```sh
uv run --no-project --with mcp==1.26.0 --with pyyaml==6.0.3 python tests/run_parallel.py -j 8
python3 tests/benchmark_orchestration.py
SLURM_TEST_PARTS=cluster tests/slurm/docker/run.sh ClusterTests.test_orchestrator_matrix ClusterTests.test_cancel_live_job_and_reject_concurrent_run
```

**The following commands contact model providers and consume quota.** Use a trusted checkout with approved logins for all three providers. The Linux launcher requires bubblewrap with user namespaces, Git, uv, a recent system Python, standalone Codex, Claude Code and agy on PATH. It stages logins with the runtime's home adapter in a private temporary directory, mounts the runtime and skills read-only and creates a synthetic workspace. Network access is available. The launcher removes the temporary homes on exit. It prints timings, counts and verdicts. Keep native logs and credentials out of the repository.

```sh
tests/native-orchestration.sh --live matrix
tests/native-orchestration.sh --live matrix antigravity claude  # one parent/child pair
tests/native-orchestration.sh --live research claude codex      # one public literature search
tests/native-orchestration.sh --live parallel
tests/native-orchestration.sh --live compare
```

## Operations and remaining checks

A local observer can read `/runs/orchestration/events.jsonl` in sequence order. Each transition identifies the run, original parent run, plan, task, phase, capability, provider, access mode, attempt count, status, timestamp and error kind. Prompts, reports and file contents stay out of the event stream. Treat identifiers as local data. No dashboard or external collector is required.

On the Docker cluster all nine read-only routes completed through the provider fixtures, Slurm and Apptainer. A second launch for the same repository was rejected while the first job ran. Cancelling the first job released the lock. The 1,174 regression tests passed across the host and Docker, including one test that required Apptainer.

The native runs use a separate Linux namespace on WSL2. Keep one managed run per repository. Before deployment on the target HPC system, verify live CLI access inside the site's Apptainer image, the scheduler's remaining-time check and exclusion across the site's shared filesystem from different hosts. Allow more than five minutes of remaining allocation time when starting work.
