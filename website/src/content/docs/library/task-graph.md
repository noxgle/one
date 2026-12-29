---
title: "Task DAG orchestration"
---

A Task DAG is a durable plan of logical tasks with explicit task-to-task
dependencies, stored beside a session as `<session>.jsonl.tasks` (private
SQLite sidecar). It sits beside `RunContext`, not inside it: `RunContext` still
owns actual executions, the parent–child execution tree, budgets, deadlines and
subtree cancellation. Only `TaskAttempt` links the two (`run_node_id` +
`session_id`); a logical task dependency never becomes a parent–child edge.

## Model and invariants

- The graph is acyclic, `task_id` values are unique, and the validator rejects
  self-edges, duplicate edges, unknown references, cycles and size limits
  (`MAX_TASKS`, `MAX_DEPENDENCIES`, per-task attempts/artifacts).
- Persisted task statuses are `pending`, `running`, `completed`, `failed`,
  `cancelled`, `interrupted` and `waiting_for_parent_input`. `ready`, `blocked`,
  `blocked_by_failure`, `blocked_by_interrupted`, `blocked_by_condition`
  and `blocked_waiting_input` are derived views, never stored.
- Dependency conditions are a closed set — `success` (predecessor completed),
  `completed` (any terminal predecessor) and `failed` (predecessor terminated
  without success). No free-form expressions are evaluated; `failed` enables
  cleanup/compensation tasks that run only when the predecessor failed.
- Running and completed tasks are immutable during replan; their dependency
  edges and recorded attempts cannot be rewritten. A legal replan increments
  `revision` atomically and rejects partial writes.
- `TaskResult` (bounded, redacted summary/error, `ArtifactRef` list,
  `session_id`, `external_state`) is the only result contract crossing the task
  boundary. Full histories, prompts and raw tool payloads are not stored in
  graph tables.
- IDs are distinct: `job_id` (FONE), `run_id` and `run_node_id` (`RunContext`),
  `graph_id` (DAG), `task_id` (logical node), `attempt_id` (one try, the
  idempotency key for completion events) and `session_id` (`AgentSession`).

## Execution

\`task_graph_create(execute=true)\` persists the DAG and hands its run to the
per-session \`TaskGraphExecutionManager\`. The manager runs the graph with an isolated `RunContext` while sharing
session-level admission and provider cooldown registries with the Main Agent.
The tool returns once the run is scheduled; it does not wait for the slowest
child or for the graph to finish. The response includes \`graphId\`, \`scheduled\`, \`dispatched\`, \`readyCount\`
and \`executionState\`. A \`dispatched=false\` response means the tool did not
wait for dispatch confirmation, not that the graph was discarded. Use
\`task_graph_status(graphId)\` to inspect durable progress and final outcome.
\`execute=false\` still persists a plan without scheduling execution.

`GraphScheduler` is deterministic code (no model calls): ready tasks are
ordered by priority, creation order and `task_id`, subject to available
subagent capacity (`subagents.maxConcurrent` and
`runBudget.maxActiveSubagents`), deadline and budget.

This section is about child agents. Concurrency inside one batch of direct tool
calls is a different mechanism with its own bound; see
[tool execution](tool-execution.md).

### Concurrency limit contract and diagnostics

`subagents.maxConcurrent` is the **session-wide** limit for all subagent
children of the session: Task DAG runs and direct ``spawn_subagent`` calls share
one `SessionGraphAdmission` counter, so their combined active children never
exceed it. When the counter is full, a new Main Agent child (DAG task or direct
`spawn_subagent`) waits for a free slot instead of failing or consuming retry
budget. Nested spawns (a subagent spawning its own children while it already
holds a slot) are not counted a second time against this counter — waiting for
one would deadlock against the parent's own slot; `runBudget.maxActiveSubagents`
and `subagents.maxDepth` still bound the whole tree. A graph may
set an optional lower per-graph `maxConcurrent` (an argument on
`task_graph_create` / `task_graph_replan`, persisted on the graph); it can only
lower, never raise, the session limit.

When a requested `maxConcurrent` is above the session limit, the graph keeps the
requested value as its own ceiling while the run uses the smaller session limit,
and `task_graph_create` / `task_graph_replan` answer with an additive `capacity`
object: `requestedMaxConcurrent`, `effectiveMaxConcurrent`, a `note` saying the
ceiling was clamped, and `reloadContract`. Without that reply a caller could read
the persisted graph limit (for example `max_concurrent = 3` in the session sidecar)
as the number of children that actually ran.

`subagents.maxConcurrent` is read from the settings manager loaded when the
session starts. Writing it from another process (for example `one config`)
does **not** refresh a live session, and `runBudget.maxActiveSubagents` is
frozen into `RunContext.limits` when the run starts. Both therefore take effect
from the **next session or run**, never mid-session or mid-run; an executor
also freezes its own run limit at `run_graph()` start (a mid-run settings or
replan change applies from the next run). Lowering a limit never cancels
children already running — it only restricts new dispatches.

`GET /task graph` (`graph_summary` / `get_task_graph`) reports an additive
`capacity` object, built by `TaskDispatcher.capacity_diagnostics()`:

| Field | Meaning |
| --- | --- |
| `configuredMaxConcurrent` / `settingsMaxConcurrent` | `subagents.maxConcurrent` from the loaded settings (minimum 1) |
| `runMaxActiveSubagents` | frozen `RunLimits.max_active_subagents` (`0` = no additional run ceiling) |
| `effectiveMaxConcurrent` | `min(configured, run)` when the run limit is positive, otherwise `configured` |
| `graphMaxConcurrent` | optional lower per-graph limit (`null` = session limit only) |
| `effectiveGraphMaxConcurrent` | `min(effectiveMaxConcurrent, graphMaxConcurrent)` |
| `activeChildren` / `sessionActiveChildren` | currently active Task DAG children across the whole session |
| `graphActiveChildren` | active children of this graph |
| `configurationReloadedAt` | UTC time the settings layers were loaded (never updated by another process) |
| `settingsFileChangedAfterLoad` | `true` when `settings.json` changed on disk since load — restart the session to apply it |
| `reloadContract` | `next_session_or_run` |

With `settingsMaxConcurrent=4` and `runMaxActiveSubagents=2`, the reported
`effectiveMaxConcurrent` is `2`; the scheduler admits only new dispatches up to
that limit and never cancels a running child to enforce a smaller value. `TaskDispatcher` reuses
the existing subagent lifecycle (presets, models, tools, MCP policies, depth
and concurrency limits, watchdogs and cleanup) through the same shared
construction as `spawn_subagent`. `TaskGraphExecutor` reacts to each completed
attempt immediately, so a fast branch does not wait for an unrelated slow one.

Failure/cancellation blocks only dependent success-edges
(`blocked_by_failure`); interruption is reported separately as
`blocked_by_interrupted`, with the direct predecessor and root cause exposed
in `blockedByInterruptedTasks`. Independent branches continue. A dependency
with condition `completed` or `failed` may still become ready after an
interrupted predecessor because interruption is terminal and satisfies those
conditions. A `failed`-condition dependency whose predecessor succeeded is
`blocked_by_condition` (never runnable, but not a failed task). Retry is
explicit and limited by `maxAttempts`: each retry gets a new `attempt_id` and
preserves the previous trace. A task may set `retryBackoffSec` (0–3600); a
failed attempt eligible for retry records `retryNotBefore` and is not
redispatched until that time. Unknown external state (for example a timeout or
a crash) is never treated as success and never retried or resumed automatically.
After a restart, leftover `running` attempts become `interrupted` with
`external_state=unknown`.

### Provider rate limits

Provider errors containing HTTP 429, rate-limit wording or provider quota
evidence are classified as transient even when the adapter originally reports
them as a provider-unavailable error. The attempt receives a
\`retryAfterSec\`: an explicit provider delay is honoured, otherwise the shared
bounded default cooldown is recorded. Error diagnostics retain enough of the
provider status/message to recognize the rate limit and redact account-scoped
identifiers before they enter the Task DAG sidecar or status output.

### Retry disposition and attempt counters

Whether a failed attempt may consume the next try is decided by the runtime
classification `retry_disposition` (stored on every `TaskAttempt`), not by
inferring it from `external_state`:

| Disposition | Errors | Auto-retry | Counts toward `maxAttempts` |
| --- | --- | --- | --- |
| `retryable` | transient provider/API failure (`SubagentTransientError`), a clean `GoalNotSatisfied` (`external_state=known`), or an `IncompleteExecution` / timeout with **no started external effect** (runtime evidence) | up to `maxAttempts`, honouring `max(retryBackoffSec, retryAfterSec)` | yes |
| `permanent` | `SubagentProviderUnavailable`, `InvalidTaskGraph`, `TaskGraphUnavailable`, `RunAdmissionError` | no — the task fails fast with the remaining budget visible | yes |
| `unknown_external_state` | timeout / crash / cancellation / missing `finish` (`IncompleteExecution`) **after a mutating tool started** (or when effect evidence is missing) | no — requires reconciliation (`task_graph_resolve`) / `resume_task` refusal | yes |
| `not_applicable` | success, cancellation, or admission refusal (`subagents_disabled`, `RunCapacityExceeded`) | refusal keeps the task `pending`, no logical try | no |

A clean child `finish(goal_success=false)` now maps to `external_state=known`
(previously `unknown`), so `maxAttempts` retries and `resume_task` work. A
`RunContext` capacity exhaustion is `RunCapacityExceeded`: the attempt is
recorded as an interrupted admission refusal, the task stays `pending`, the
executor pauses briefly and tries again — it is never mistaken for a task
failure. `task_graph_status` and every task row/summary expose consistent
`attemptsUsed`, `attemptsRemaining`, `maxAttempts` and `retryDisposition`;
`graph_metrics` adds `retryDispositionCounts`, `refusedAttempts`,
`attemptBudgetExhaustedTasks` and the `blockedByInterrupted` count; diagnostics
expose bounded `blockedByInterruptedTasks` rows with predecessor and root
cause so the Main Agent can decide whether to resume or resolve the interrupted
ancestor.

A failed provider/child result with any captured `externalEffects` is
classified as `external_state=unknown`, even when the provider error class
would otherwise indicate a pre-execution failure. The attempt must be
explicitly reconciled with `task_graph_resolve` before it can be resumed;
provider failures before any effect is captured retain their existing
classification.

**Effect evidence (T116).** The runtime records effecting tools by the attempt
(`write`, `edit`, `apply_patch`, `bash` and MCP tools) in `externalEffects` per
`attemptId`: a `started` record before the call, updated to `completed` or
`failed` afterwards, so an interrupted call is distinguishable from a finished
one. Refused/denied calls are never recorded. A payload always carries an
explicit list: an empty list is positive evidence that no effecting tool
started, while a missing key is treated as unknown and is never retried. A
missing `finish()` after only non-effecting steps is therefore `retryable`,
while a started effect keeps `unknown_external_state`; a graph deadline keeps
each attempt's real effect state. Artifacts left by an incomplete
or failed attempt stay visible and bound to that attempt (`attemptsWithSideEffects`,
`failedAttemptsWithSideEffects`, `partialArtifactCount`, `sideEffectsHint` in
diagnostics and `sideEffects: true` in the status digest); they are never
reported as a confirmed success and never change `attemptsUsed`.

**A completed attempt can still have proved nothing.** The mirror case is
reported too, in two classes. A `completed` attempt that captured no artifact is
listed in `completedAttemptsWithoutArtifacts` (with `completedAttemptsWithoutArtifactsCount`
and a `completedAttemptsWithoutArtifactsHint`), independently of whether it ran
effecting tools: the entry states `artifactCount: 0` and a separate `effectCount`
plus a bounded sample of `effectTools`, and `noEffectingToolCall` says whether any
effecting call happened at all. The stricter class - no artifact and no effecting
tool call - stays `completedAttemptsWithoutCapturedEffects` / `...Count` / `...Hint`.
In the status digest a completed attempt states both numbers even when they are
zero (`artifactCount: 0`, `effectCount: 0`), states `readArtifactCount` separately
for recorded read views (#109: a read is evidence of what a node saw, never a
produced file or a side effect, so it never raises `artifactCount` or marks
`sideEffects`), and adds `noCapturedArtifacts: true`
when nothing was captured (`noCapturedEffects: true` additionally when nothing was
observable at all). In a live test a review node ran two `bash` calls, wrote no
file, and closed as success claiming a file it never wrote; the counts and the
lists are what made that visible. Such an attempt's `resultSummary` is the child's
own unverified prose. Confirm the expected files or changes exist before consuming
a fan-in result. A read-only node can legitimately finish with no artifacts, so
this is a signal to inspect: it never changes a task status, a retry disposition,
`attemptsUsed` or an outcome.

There is no per-node output contract: nothing in a task spec declares "this node
must produce this file", so the runtime cannot close an attempt whose claim did
not happen. What it does check is structural only — a child's structured `finish`
`report` is validated for counter/list consistency into `reportErrors`, and
`reportVerified` is a reserved field the runtime never computes (`null` means no
verification was performed, never "verification failed"). Numbers a child reports
are equally unverified: a task description that asks for a measurement has to name
the method and its limits (for example that a process peak RSS is not a per-call
measurement), because the runtime verifies files and effecting tool calls, not the
child's arithmetic.

**File ownership across concurrent nodes (#109).** Declared dependencies order
nodes, never files. Two nodes whose windows overlap can write the same path, and a
node with no dependency on the writer can read - and report about - a version a
sibling is still replacing; in a live 8-node graph that produced an audit full of
"critical bugs" in a file that no longer existed, which the fan-in node then
repeated. The runtime now records what each attempt actually saw: every file the
`read` tool opened is hashed *at read time* and stored as an artifact with
`kind: "read"`, next to the writes it captured as `kind: "file"`.
`one/core/task_graph_files.py` turns those manifests plus attempt windows into a
bounded ledger:

- `staleArtifactRead` - an attempt read path `P` (sha256, time `T`) and another
  attempt wrote `P` after `T`. `contentChanged` compares the two digests,
  `concurrent` says the attempt windows overlapped, `unlinkedWriter` says the writer
  was outside the reader's declared dependency closure, and the reason is
  `stale_artifact:<path>`.
- `concurrentFileWrite` - two attempts with overlapping windows both wrote `P`
  (reason `file_conflict:<path>`).
- `supersededArtifactWrite` - an attempt's recorded artifact was rewritten by a
  later attempt, so its manifest hash is no longer the current file.

Diagnostics report them as `fileConflicts` (bounded), `fileConflictCount`,
`fileConflictKindCounts`, `staleArtifactReadCount`, `tasksAwaitingStaleArtifactWarning`
and `fileConflictHint`. A `task_file_conflict` event is emitted as soon as an
attempt's own manifest proves one, and a not-yet-dispatched node gets the warnings
for its upstream closure in its prompt, with each upstream artifact pinned as
`pinned artifact: <path> kind=… size=… sha256=… mtime=…` instead of a bare path.
All of it is observational: nothing here serializes nodes, blocks a dispatch, or
changes a task status, retry disposition, `attemptsUsed` or an outcome - the DAG
still runs the graph you declared, and a stale review becomes visible instead of
propagating silently. Write-time conflicts between nodes that were *meant* to own
the same file still need a declared per-node file scope; the ledger makes the
damage detectable, not impossible.

**Rate limits and `Retry-After` (T106).** A rate-limit signal in a transient
provider failure (HTTP 429 / "rate limit" / "too many requests") records a
session-wide cooldown for that provider/model (`provider_rate_limit.py`). A
`Retry-After` value or "retry in Ns" is parsed into `retryAfterSec` on the
attempt and sets `retryNotBefore`; tasks for other providers are not blocked.
Permanent errors never create a cooldown.

**Model provenance (T120).** Every attempt records `requestedModel` (explicit
task or preset model, `null` for session inheritance), `effectiveModel`
(resolved `provider/model`) and `modelSource` (`task` | `preset` |
`session_default`). Omitting `model` on a task remains valid.

**Worktree isolation (T119).** With `worktree: true` on `task_graph_create`,
the graph gets its own detached git worktree created from the recorded HEAD
`baseCommit`; `baseCommit`, `worktreePath`, `worktreeId` and the (empty)
`startDirty` state are persisted and shown in status. The worktree path always
lives outside the main working tree and outside `.git`/the git common
directory. A dirty start tree aborts creation with the offending entries in
the error (nothing is stashed, reset, cleaned, or copied) and a failing
`git status` aborts too — missing evidence is never read as clean. The graph
and every task are validated before any worktree is created, so a rejected
plan leaves no orphan directory; if persistence fails, only the directory
created by that operation is removed. Children of that graph execute with the
worktree as their cwd; other graphs and the caller's main tree are untouched.
Non-git directories fail explicitly. Tasks in one graph share this worktree
(MVP), so parallel writes in the same directory remain a documented risk.

**Timestamps (T107).** Runtime attempt timestamps are authoritative and exposed
as ISO 8601 UTC (`startedAtUtc`, `endedAtUtc`, artifact `observedAtUtc`);
subagent instructions require UTC timestamps in reports and generated files.

### graph lifecycle and the resume contract

Graph runs are owned by a session-scoped execution manager
(`one/core/task_graph_execution_manager.py`): a run that already finished does
not prevent a later explicit resume, and the manager starts a fresh run for the
persisted graph through the normal run lifecycle (same `TaskGraphStore`,
`SubagentPolicy`, capacity limits and event channel — no second scheduler).
A resume response reports three separate stages:

| Field | Meaning |
| --- | --- |
| `accepted` | the request was validated and persisted (`pending`, idempotency key recorded) |
| `scheduled` | an execution run owns the graph (new run or one already running) |
| `dispatched` | a brand-new `TaskAttempt` was created for this task |

`accepted: true` never means that the task is running. With `SubagentPolicy`
OFF the resume is accepted but `scheduled`/`dispatched` are false and
`reason: subagents_disabled` is returned; the same applies after a restart when
a new run cannot be admitted, and when the policy cannot be read at all
(`reason: policy_read_error`, fail-closed). `dispatched` is correlated with the
resumed `task_id`: dispatching a different task, a run that ends without
dispatching, or the mere presence of a live executor never report `true`.

### Replan execution

`task_graph_replan` persists the new revision and then asks the session
execution manager to execute it. A running graph adopts the revision in place;
otherwise a run starts only when there is `ready` work and admission is open.
The response is additive:

| Field | Meaning |
| --- | --- |
| `readyCount` | tasks currently derivable as `ready` — schedulable, not started |
| `finished` | `GraphScheduler.is_finished(graph)` — no further work can run without a replan |
| `executionState` | `running`, `idle_with_ready_tasks`, `waiting_dependencies` or `finished` |
| `scheduled` | a run owns (or adopted) the graph |
| `dispatched` | a new `TaskAttempt` was created for the new work |
| `reason` | `execute_false`, `no_ready_tasks`, policy reason, etc. |

`task_graph_replan` accepts `execute`. When `execute` is omitted it inherits
the graph's mode: a graph created with `execute=false` is replanned without
dispatch (`scheduled=false`, `dispatched=false`, `reason: execute_false`);
`execute: true` allows dispatch. A graph already in execution mode keeps its
behavior on an omitted `execute`. `execute: false` persists the plan without
starting any work. The store refuses to write a snapshot older than the stored
revision, so an in-flight executor cannot erase a replan.

`updateTasks` can also rewire a pending task's predecessors. `dependsOn` names
the tasks a task waits for, so the given ids - the same single id or list of ids
accepted everywhere else - replace that task's own incoming dependency edges
(`taskId -> dependsOn`); the edges of tasks that depend on it are untouched and
no other task's predecessors change. The replacement runs the same validation as
the `dependencies` argument: unknown references, self-dependencies, cycles and a
pair already present in the request are rejected. An empty list clears the task's
predecessors. Only a task without attempt history can be rewired this way
(D-002); once attempts exist the change fails with `cannot change dependencies of
task <id> with attempt history`.

`updateTasks` carries one entry per task id. A second entry for the same task is
rejected with `duplicate update_tasks entry for task <id>`, the same way
`addTasks` rejects a `duplicate task_id` and a repeated pair is rejected as a
`duplicate dependency edge`: merging two entries silently would hide which
`dependsOn` set was meant.

### Graph worktree and model provenance

`worktree: true` creates an isolated per-graph git worktree (T119, see the
Execution section); `maxConcurrent` sets an optional lower graph limit (T121).
Neither is required; defaults preserve shared-cwd execution and the session
limit. Every attempt reports `requestedModel`, `effectiveModel` and
`modelSource`.

### Page indicators and status ergonomics

`graph_page()` / `task_graph_status` / `get_task_graph_page` return explicit
page indicators instead of relying on a bare `nextOffset`: `truncated`,
`hasMore`, `nextOffset`, `totalTasks`, `totalDependencies` and
`dependenciesTruncated`. The `task_graph_status` tool payload also carries
`truncated`, `hasMore`, `nextOffset` and `pageInstruction`; when more tasks
remain, the plain-text content starts with an instruction naming the exact
`offset` to request next, so an agent cannot silently act on a partial page.
Dependencies stay bounded by `MAX_GRAPH_DEPENDENCY_PAGE` with an explicit
truncation flag.

### Shared `finished` and block diagnostics

`graph_is_finished()` is the single definition of "no further work can run
without a replan", shared by `GraphScheduler.is_finished()`, `graph_metrics`,
RPC and TUI. It treats `blocked_by_failure`, `blocked_by_interrupted` and
`blocked_by_condition` (plus terminal statuses) as finished, so the metric and
the scheduler can never disagree.

`finished` is not success. `graph_outcome()` derives an additive `outcome`
alongside it from the same states: `success` (all tasks completed),
`partial` (some completed and at least one failed, interrupted or cancelled,
with no remaining derived block), `failed` (nothing completed and no remaining
derived block) or `blocked` (remaining work blocked by a failed, interrupted or
condition-unreachable predecessor).
A graph with blocks can be `finished: true` with `outcome: blocked` or
`partial`, never `success`; a graph with non-terminal `pending` work is
`finished: false`. A policy pause (`dispatchPaused` /
`task_dispatch_paused`) is not a terminal block. The same value is returned by
metrics, `task_graph_status`, RPC and the TUI.

### Explicit resolution of unknown external state

`task_graph_resolve` (Main Agent only; RPC `resolve_task`) records an auditable
decision for an attempt whose `external_state=unknown`: `confirmed_no_effects`,
`effects_verified`, `compensated` or `still_unknown`. It binds `graphId`,
`taskId`, `attemptId` and an optional `resolutionId`, stores author, evidence
and runtime timestamp in `task_resolutions`, and appears in status/RPC.
`confirmed_no_effects` marks the state known and allows a later explicit
resume; `compensated` requires non-empty evidence and then allows a later
explicit resume; `effects_verified` requires non-empty evidence and **closes**
the task as a verified success (never re-executed; resume is refused); and
`still_unknown` leaves the task blocked. Resolution never dispatches an attempt
and never consumes `maxAttempts`. A subagent is refused.

### Resume and event history

`task_graph_resume` (Main Agent only) is the shared resume path used by the
tool, TUI and RPC `resume_task`: `resumeId` is idempotent (the same key never
starts a second attempt), `task_resumed` is emitted when the request is
accepted, and `task_dispatch_attempt_started` (with `graphId`, `taskId`,
`attemptId`, `resumeId`) is emitted only when a brand-new attempt actually
starts. Acceptance (`task_resumed`) and a real start are therefore separate
facts in the event history.

`graph_diagnostics()` reports both block classes separately, preserving the
semantic difference: `blockedByFailure`/`blockedByCondition` remain counts and
`blockedByFailureTasks`/`blockedByConditionTasks` are detail lists with
`taskId`, `derived`, `reason`, `predecessorTaskId`, `rootCauseTaskId` (the task
that actually failed/terminated at the end of a blocked chain) and
`condition`. Neither kind is presented as a failed task; the legacy `blocked`
list is kept for existing consumers (failed class only).

The model-visible text of `task_graph_status` is a bounded JSON document that
keeps page metadata, a compact row per task (attempts collapse to a count plus
a `lastAttempt` digest), the key counters, and up to eight rows from each
`blockedByFailureTasks` / `blockedByConditionTasks` diagnostics list, plus up to
eight `fileConflicts` rows with their hashes shortened to a prefix. Those rows
include the concrete predecessor and `rootCauseTaskId`, so the Main Agent does
not need to reconstruct a blocked chain from the dependency page. If the size
cap is reached, detail is shed in a fixed order (states → dependencies → blocked
task and file-conflict rows → metrics → capacity → task-row payload/tail); when the two
blocked-task lists are shed, `blockedTaskDetailsOmittedForSize: true` is set
while the counters are retained when possible. `truncated`/`hasMore` always
mean "more pages"; when the text itself had to be shortened the separate
`textTruncated` marker is set. The `task_graph_replan` text content carries the
same execution contract as its structured fields (`scheduled`, `dispatched`,
`readyCount`, `finished`, `executionState`, `reason`).

An oversized `task_graph_create` / `task_graph_replan` reply is shortened **before**
serialization, never by slicing the serialized text: a slice produced text that
`json.loads()` rejected and could end inside a contract value. Long values are
shortened first, then the largest optional keys are dropped and named in
`fieldsOmitted`; `ok`, `graphId`, `revision`, `outcome`, `finished`, `capacity` and
`error`/`errorType` are kept, with shortened text if they are what does not fit.

### Lead time versus ready wait

`graph_metrics().taskLeadTimeSeconds` measures the interval from task creation
(plan time) to the first attempt start. It is **not** the time spent in
`derived=ready`, and retries do not add to it. The previous key
`readyWaitSeconds` is kept as a deprecated additive alias with the identical
value; it will be removed in a future breaking release.

### Explicit resume

`resume_task` (RPC, and `POST /v1/runs/{run_id}/tasks/{task_id}/resume` in FONE)
returns a safely terminated task (`failed`/`interrupted` with known external
state) to `pending`: the next dispatch creates a new `attempt_id`, the old
trace is preserved and `maxAttempts` is extended by one up to the cap when the
budget was exhausted. A task with `external_state="unknown"` is refused with
`reason: external_state_unknown`; the same `resumeId` is idempotent for the same
task and rejected for a different task (persisted `resume_requests` ledger).

Events `task_ready`, `task_started`, `task_progress`, `task_completed`,
`task_failed`, `task_blocked`, `task_interrupted` and `task_file_conflict` are
additive and carry `graphId`, `revision`, `taskId`, `attemptId` and bounded
summaries (`task_file_conflict` adds `conflictKind`, `ref`, `reason`,
`contentChanged`, `concurrent` and `unlinkedWriter`). `agent_start`
and `agent_end` now also include `runId` so FONE can map `job_id` to
`one_run_id` explicitly rather than inferring it from `session_id`.

## Agent tools and RPC

Only the top-level Main Agent may create or replan a graph. The tools are
`task_graph_create` (validated plan, optionally executed), `task_graph_status`
(read-only) and `task_graph_replan` (controlled changes to pending parts).
Subagents do not see the mutation tools and execution checks reject them too.

### Task specification contract

`task_graph_create` and `task_graph_replan` run the same static preflight
(`validate_task_spec`) before anything is written to the `TaskGraphStore`, so a
bad plan never leaves a persisted revision that can only fail at dispatch:

- `description` is required and must be non-empty — it becomes the child prompt,
  so it has to name the goal and the target paths. A title alone is rejected.
- `tools` must be non-empty when present and every name must be active in the
  parent session and permitted by the parent capability policy; `preset` must
  exist and not request sandboxes; `mcpServers` must be known servers inside the
  parent MCP ceiling; `model` must be a valid `provider/model` pair.
- Only *static* errors fail preflight. Provider availability, runtime
  concurrency and transient API failures remain dispatch-time checks in
  `resolve_spawn`, and the runtime re-checks the tool set at dispatch, so a
  change between create and execution is still enforced.
- A preflight error names the entry the caller actually sent: `tasks[i]` on
  `task_graph_create`, `addTasks[i]` / `updateTasks[i]` on `task_graph_replan`,
  never a position in the merged graph that no request ever had.

`dependsOn` has a single contract everywhere: a task id or a list of ids, both
in `tasks[].dependsOn` and in `dependencies[].dependsOn`. A list is normalized
by one shared helper (`dependency_edges`) into one `TaskDependency` per id for
create, replan, RPC and TUI consumers; a malformed value produces an explicit
message instead of an ID-validation error caused by casting a list to a string.
`updateTasks.dependsOn` adds one form of its own: an empty list, which clears
that task's predecessors.

One edge per `(taskId, dependsOn)` pair: a duplicate pair inside one
`dependencies` request is rejected (`duplicate dependency edge: b -> a`) in
create and replan alike. Re-declaring an already persisted pair with the same
condition is idempotent; declaring that pair with a different condition is
rejected with an explicit error and never rewrites the stored edge. To change a
condition, first clear that task's predecessor set with
`updateTasks: [{id, dependsOn: []}]`, then add the intended edge(s) with the
desired condition in a separate `dependencies` replan. The second replan must
include every predecessor the task should retain; both revisions remain subject
to D-002 attempt-history protection.
Unknown top-level arguments to `task_graph_create` / `task_graph_replan` are
rejected with the allowed field list instead of being ignored (a no-op replan
no longer bumps the revision). Removing a task that already has attempt history
is refused with an explicit reason. The bounded `task_graph_status` text also
carries a small `capacity` subset (`effectiveMaxConcurrent`, per-graph limit,
active children, reload contract) and the key `metrics` counters, dropped only
when the size cap requires it. A timeout attempt with no started external
effect is `retryable` up to `maxAttempts`; the timeout payload now includes the
runtime `externalEffects` and artifacts evidence.

RPC commands added in ONE:

| Command | Purpose |
|---|---|
| `run_history_page` | bounded page of a specific persisted historical `runId` |
| `get_task_graph` | graph metadata (`revision`, counts, derived states, diagnostics) |
| `get_task_graph_page` | bounded task/attempt/dependency page; `revision` detects stale pages |
| `cancel_task` | cancel a logical task/active attempt through the existing lifecycle |
| `resume_task` | explicit, idempotent resume of a safely-interrupted/failed task (refuses unknown external state) |

The TUI `/graph [graphId]` view is a separate modal from the run tree: it shows
task status/derived state, preset/model, attempt number, incoming/outgoing
dependency counts and result/error summaries, and labels task→task edges as
distinct from the run tree's parent→child hierarchy. It consumes only detached
DTO snapshots and pins `revision` across pages. Its summary also reports
`waiting for parent input: N` when an attempt is in
`waiting_for_parent_input`, and `dispatch paused: …` while subagent admission
is OFF. Policy changes, dispatch pauses/resumes, and parent-input mediation
events appear in the transcript as `[Policy]`, `[Graph]` and `[Mediation]`
lines; `/parent-inputs` lists pending requests without creating a separate
conversation channel per child.

## FONE

FONE does not store or compute its own DAG. It exposes the existing graph via
REST (`GET /v1/jobs/{job_id}/execution-tree`, `GET /v1/runs/{run_id}/execution-tree`,
`GET /v1/jobs/{job_id}/task-graph`, `GET /v1/runs/{run_id}/task-graph`,
`POST /v1/runs/{run_id}/tasks/{task_id}/cancel`,
`POST /v1/runs/{run_id}/tasks/{task_id}/resume`) and delegates to ONE RPC.
Historical reads use `run_history_page`, not `run_tree_page`. Graph commands are
optional capabilities in the handshake: an older ONE still starts and serves
standard endpoints, while graph endpoints return a controlled
`feature_unavailable` (HTTP 503). FONE SQLite stores only nullable
`jobs.one_run_id`/`jobs.graph_id` references and existing `job_events`; live
updates use the pushed `task_*` events during an active prompt rather than
polling through the busy worker lock. `GET /v1/jobs/{job_id}/events` is an
optional SSE stream over persisted/live `job_events` (with `after_seq` /
`Last-Event-ID` resume and an event-type filter); it reads the event push path
only and never acquires the worker lock.

SSE delivery guarantees are explicit rather than implied:

- the subscriber queue is registered **before** history is read and every frame
  carries a durable job sequence (`id:`), so an event recorded during the
  initial replay is delivered exactly once (no gap, no duplicate);
- the transcript is bounded. After the byte limit is hit, events are still
  delivered live but are no longer persisted, so a reconnect can replay only
  the persisted prefix;
- the first frame is `event: stream_meta`, produced by the stream itself
  *after* the subscription, with `historyTruncated`, `persistedEvents`,
  `persistedThroughSeq`/`latestProducedSeq`, `earliestSeq`/`latestSeq`,
  `replayUnavailable` and `persistenceGap` (a failed `append_events` is
  signalled explicitly instead of disappearing); the metadata is re-emitted
  after a persistence failure so the client can resume after the gap.
  `Last-Event-ID` is therefore a "replay within the persisted range" cursor, not
  a guarantee of complete history; for reliable tracking use a separate durable
  event log (variant B, still backlog).

**Retention decision (D-007):** variant A above (bounded persisted prefix plus
live delivery, with explicit `stream_meta` replay facts) is the current and
supported contract. Variant B — a separate durable event log with unbounded
replay — is deferred as an option to reconsider after MVP experience; it is not
a blocker for the Task DAG or for FONE integration (TODO T123).

Dynamic splitting and agent profiles are designed in
[ADR-006](adr-006-dynamic-splitting-profiles.md); implementation is deferred
until MVP experience is collected (D-013, TODO T065/T123).
