---
title: Automation and RPC
---

For a single autonomous task, use `one run "summarize README.md" --json`.
Its JSON result has `summary`, `goalSuccess`, and `finished`, plus a `finish` object containing the normalized finish-tool result (including `report` when supplied); exit status 0
requires goal success, 1 indicates failure or unfinished work, and 2 indicates
usage or validation failure. `@task.txt` reads task text from a file and
`--param name=value` substitutes `{{name}}` in that file. See
[CLI reference](../reference/cli.md) and [runs](../library/runs.md).

RPC is a long-lived JSON-lines protocol, not JSON-RPC. For a state query, send
one object per stdin line and read one object per stdout line:

```sh
printf '%s\n' '{"id":"s1","type":"get_state"}' | one --mode rpc
```

On stdin EOF the current implementation raises `EOFError` and may print a
traceback; a production client should maintain the stream for the session and
handle process termination. The response has `type: "response"`, `id: "s1"`, `command: "get_state"`,
`success`, and on success `data`. For an actual model task, send these two lines
on stdin (with a configured provider):

```json
{"id":"p1","type":"prompt","message":"summarize README.md"}
{"id":"w1","type":"wait_for_idle"}
```

Prompt acceptance is asynchronous; events can interleave with responses. The
wait response arrives after accepted work completes. Correlate responses by `id`
and prompt events by `requestId` where present; do not assume every event has
an ID. Keep reading stdout while writing commands. For command-specific fields,
error cases and events consult `one/modes/rpc_mode.py` and
`tests/test_rpc_mode.py`; this guide does not claim a complete protocol schema.

## Protocol handshake

`get_protocol_info` reports the framing and the command set. It takes no fields
and is answered with `data`:

```json
{"id":"h1","type":"response","command":"get_protocol_info","success":true,
 "data":{"protocolVersion":1,"minProtocolVersion":1,"maxProtocolVersion":1,
         "oneVersion":"0.1.195","capabilities":["abort","prompt","wait_for_idle","..."]}}
```

- `protocolVersion` is the **framing** version: JSON-lines commands on stdin,
  one `type:"response"` per command correlated by `id`, uncorrelated session
  events with `requestId` where present, and a `success:false` frame for an
  unknown command. It is an integer and is independent of the application
  release. `minProtocolVersion`/`maxProtocolVersion` is the range this build
  speaks (both `1` today).
- `oneVersion` is `one/config.py:VERSION`, the application release. Never
  compare it with `protocolVersion`: it changes on every release, including
  releases that do not touch the protocol.
- `capabilities` is the sorted list of command names this build recognizes,
  including `get_protocol_info` itself. It is a capability list, not a promise
  about tool availability (`get_tools` reports tools) or about a preset's
  policy ceiling.

Compatibility policy (agreed for this handshake):

- Additive changes — new commands, new optional fields, new event fields — do
  not raise `protocolVersion`. Clients must ignore unknown fields and must treat
  an unknown `command` response as "this build does not have it".
- `protocolVersion` increases only for a breaking change of the framing, of
  required fields, or of the command set.
- Removing a command, or changing what an existing command means, requires a
  documented deprecation first: at least 6 months and at least 2 stable
  releases after the announcement, whichever ends later, then a version bump.
- Ask the handshake only when you need it. A build that predates it answers
  with the ordinary `Unknown command: get_protocol_info` error frame, so
  detecting the handshake needs no out-of-band version negotiation.

## Warning events

RPC forwards session events raw, so a warning line carries the same fields the
TUI sees: `type: "warning"`, a machine `warning` code, a human `message`
sentence, and — where present — a short machine `reason` label (Issue #130).
Render `message`; treat `warning` and `reason` as machine fields. Because this
transport forwards the raw event, the `message` text is not sanitized or
length-bounded here the way the TUI facade bounds it: sanitize and truncate it
in your own client before you print it. The contract and its facade projection
are described in
[architecture](../library/architecture.md).

## Human interaction in RPC

`ask_user` availability follows `agent.autonomous`, not tool approval. Two
independent channels exist; do not conflate them.

### Questions

- Server events: a line with `type: "ask_user"`, an `id`, `question`,
  `schemaVersion` and, for a form, `questions[]`. Each question carries its
  model-authored `id`, exactly three `options` (`{"id","label"}`),
  `recommended_option` and `recommendation_reason`. The runtime adds the fourth
  `custom` choice. `schemaVersion: 1` marks the adapted two-option form.
- `get_pending_questions` returns the same form (plus `schemaVersion`), so a
  reconnecting client can recover without replaying events.
- `answer_question` accepts the legacy `{"questionId":"…","answer":"text"}` for
  an open question, or a structured
  `{"questionId":"…","answers":[{"questionId":"…","selected_option":"migration"},
  {"questionId":"…","selected_option":"custom","answer_text":"Global then project"}],
  "additional_text":"…"}`. Sending plain text for a multi-question form is
  rejected with an error instead of dropping answers. Add
  `"cancelled":true,"reason":"…"` to release a form with the recommendations.
  The whole form is one answer, and `answer_question` never resolves approval.

### Tool approval

- Server event: `{"type":"tool_approval_request","approvalId":"…","tool":"…","origin":"main","displayArgs":"…","epoch":N}`.
  A `tui_approval_request` is also emitted for legacy TUI consumers.
- `get_pending_approvals` returns the currently active request (if any).
- Resolve with `{"type":"approval_resolve","approvalId":"…","approved":false,"reason":"why","epoch":N}`.
  A stale ID or epoch is rejected. `answer_question` never resolves an approval.
- Axis control: `get_tool_approval` (now includes `agentAutonomous`),
  `get_agent_autonomy`, `set_tool_approval`, and `set_agent_autonomy`, each with
  a boolean `enabled`. Setting one axis never changes the other.

### Subagent policy and parent-input mediation

- `get_subagent_policy` returns the effective admission snapshot:
  `effectiveEnabled`, `processCapabilityEnabled`, `settingsEnabled`,
  `runEnabled`, `hardDisabled`, `pausedReason`, `dispatchPaused`, and
  `source` (`enabled`, `settings`, `run`, or `process_capability`).
- `set_subagent_policy` accepts `enabled` (boolean) and optional `scope`
  (`global` default, or `run` for a per-run override). `--no-subagents` is a
  hard ceiling reported as `hardDisabled: true`; the snapshot remains OFF.
- `get_pending_parent_inputs` lists correlated `requestId` / `taskId` /
  `attemptId` / `graphId` requests. `answer_parent_input` accepts
  `requestId`, optional `answer`, `cancelled`, and `resolution`
  (`answered` | `recommended` | `blocked`); duplicate answers are idempotent.
  It never approves a tool and never opens an `ask_user` UI question.
- Subagents are forced autonomous: direct `ask_user` calls fail with
  `AskUserUnavailableInSubagent`; they use `request_parent_input`. Only the
  Main Agent can ask the human, and only when `agent.autonomous` is off.
- Approval requests retain `origin` plus optional `sessionId`, `taskId`,
  `attemptId`, `graphId`, `runNodeId`, and `subagent` fields. Answering a
  question never resolves an approval.
- `parent_input_requested`, `parent_input_resolved`, and
  `parent_input_cancelled` are additive session events. While waiting, the
  DAG attempt is `waiting_for_parent_input` and is not failed; an OFF policy
  reports `task_dispatch_paused` / `dispatchPaused: subagents_disabled` while
  ready tasks stay pending.

The TUI status snapshot carries the same policy under `subagentsPolicy` and
reports `pendingParentInputs` plus `pendingParentInputsWaitSeconds` (age of the
oldest pending request, `null` when nothing is pending). RPC `get_state` exposes
`subagentPolicy` and `pendingParentInputs`; use `get_pending_parent_inputs` for
the full correlated request list (including `createdAt` / `sourceRunNodeId`).

### Task DAG and run tree

- `get_task_graph` (`graphId?`) returns graph metadata, derived states and
  `metrics`/diagnostics (no task rows). `get_task_graph_page` accepts `graphId?`,
  `offset`, `limit` (1–50) and `revision`; a mismatched `revision` returns
  `stale: true` with an empty page instead of mixing revisions.
- `cancel_task` (`graphId`, `taskId`) cancels a live attempt or a persisted
  unfinished logical task; it never cancels unrelated tasks.
- `resume_task` (`graphId`, `taskId`, optional `resumeId`) explicitly resumes a
  failed/interrupted task with known external state; unknown external state is
  refused (`reason: external_state_unknown`), and the same `resumeId` is
  idempotent for the same task and rejected for a different one. The response
  separates `accepted` (request persisted), `scheduled` (a graph run owns the
  graph) and `dispatched` (a new `TaskAttempt` was created); `accepted: true`
  never claims that the task is running. Idempotency and the resumed snapshot
  are committed atomically, and the run is owned by a session-scoped execution
  manager, so a resume works after the original run ended or after a restart.
- `resolve_task` (`graphId`, `taskId`, `attemptId`, `decision`,
  optional `evidence` / `resolutionId`) records an auditable resolution of an
  `external_state=unknown` attempt (`confirmed_no_effects`, `effects_verified`,
  `compensated`, `still_unknown`) without dispatching a new attempt or
  consuming `maxAttempts`; `still_unknown` leaves the task blocked.
- `task_graph_replan` also reports `scheduled`, `dispatched`, `readyCount` and
  `executionState` (`running` | `idle_with_ready_tasks` |
  `waiting_dependencies` | `finished`); an omitted `execute` inherits the
  graph's mode (a graph created with `execute: false` stays unexecuted;
  `execute: false` persists without starting work). `readyCount` never means
  that a task already runs. `maxConcurrent` sets an optional lower per-graph
  limit; `get_task_graph` exposes `capacity` (`sessionMaxConcurrent` /
  `effectiveMaxConcurrent`, `graphMaxConcurrent`,
  `effectiveGraphMaxConcurrent`, `activeChildren`) and each graph exposes
  `finished` plus additive `outcome` (`success` | `partial` | `failed` |
  `blocked`).
- Dependency conditions are the closed set `success` | `completed` | `failed`
  (no expressions); retry backoff is per-task `retryBackoffSec`, surfaced as
  `retryNotBefore`; `blockedByCondition` and `retryBackoffActive` appear in graph
  metrics.
- `run_tree_page` reads the current/last run; `run_history_page` reads a specific
  historical `runId` (`available: false` when unknown). The two are not
  interchangeable.
- Graph progress events `task_ready`, `task_started`, `task_progress`,
  `task_completed`, `task_failed`, `task_blocked`, `task_interrupted`,
  `task_file_conflict` and the
  admission events `task_dispatch_paused` / `task_dispatch_resumed` carry
  `graphId`, `revision`, `taskId`, `attemptId` and bounded summaries; explicit
  resumes emit `task_resumed` on acceptance and `task_dispatch_attempt_started`
  (with `graphId`, `taskId`, `attemptId`, `resumeId`) only when the new attempt
  really starts. `agent_start`
  and `agent_end` carry `runId` so a client maps a job to a run explicitly.
- Graph commands are additive capabilities listed by `get_protocol_info`;
  a build without them answers `Unknown command` like any other command. See
  [Task DAG orchestration](../library/task-graph.md).

Approval requires a client that can answer; if none is attached the request
fails closed. Keep stdout protocol-only in every case.
