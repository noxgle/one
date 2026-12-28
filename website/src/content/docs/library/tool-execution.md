---
title: "Tool execution: batching, parallelism, and Task DAG"
---

ONE has three different mechanisms that are easy to confuse, because all three
can make work happen "at the same time". They operate at different levels and
none of them replaces another.

| Mechanism | What runs concurrently | Who decides | Bound |
| --- | --- | --- | --- |
| Native tool batching | Nothing by itself: several tool calls in one model response, validated and replayed as one batch | The model | One batch per assistant turn |
| Bounded parallel tool execution | Direct tool calls inside one batch, when every call is declared `parallel_safe` | Explicit tool metadata plus `tools.maxParallelCalls` | `tools.maxParallelCalls` |
| Task DAG and subagents | Whole child agent sessions, each with its own model loop and tools | `spawn_subagent`, `task_graph_create` | `subagents.maxConcurrent`, optional per-graph `maxConcurrent` |

## Native tool batching

A provider response can contain several native tool calls. ONE validates the
whole batch before executing any of it:

- malformed calls and duplicate call ids reject the batch rather than a single
  call;
- control-flow tools (`finish`, `ask_user`, `request_parent_input`) must be the
  only call in a batch, so a turn cannot end or pause beside other work;
- DeepSeek DSML emitted as plain text is normalized into the same native batch,
  so validation, dispatch, and provider replay share one path.

The batch keeps its protocol shape regardless of how the calls are executed: one
assistant message that carries the calls, exactly one `toolResult` per accepted
call, the original `toolCallId` correlation, and a replay in the order the
provider asked for the calls. A text-only response with a single tool call is
unchanged.

## Bounded parallel execution of a safe batch

Batched calls used to run one after another, so two independent reads paid the
sum of both latencies. Now a batch may overlap its calls, but only when it is
safe as a whole.

### Execution policy is declared, never inferred

Every built-in tool declares an execution policy in `one/tools/index.py`:

- `parallel_safe` — the audited read-only allowlist: `read`, `read_image`,
  `grep`, `find`, `ls`, `evidence_read`.
- `serial` — the default. Everything that mutates files or external state
  (`bash`, `write`, `edit`, `apply_patch`), everything whose side effects are
  not fully characterized (`web_connect`), and orchestration tools
  (`spawn_subagent`, `plan`, the `task_graph_*` tools).
- `control` — `finish`, `ask_user`, `request_parent_input`.

MCP tools, extension tools, and any name without a declaration are `serial`. A
tool name is never treated as evidence that a tool is side-effect free, and a
preset does not change a policy: presets limit which tools exist, not whether a
tool may overlap with another call.

### A batch is all parallel or all sequential

A batch is dispatched concurrently only when **every** call in it is
`parallel_safe`. One `bash`, one `write`, one MCP call, or one undeclared tool
makes the whole batch sequential, in the original call order. That keeps the
ordering of mixed batches exactly what it was before, instead of letting a
mutation overtake a read.

### Two more gates: the event consumer and extension hooks

A declaration on the tool is not the whole decision. A batch also stays
sequential when:

- **The event consumer cannot render interleaved starts.** Concurrency changes
  the event stream: every `tool_call_start` of a batch can arrive before any
  `tool_call_end`. The TUI transcript journal keys its open tool blocks by
  `toolCallId`, so it correlates that stream. The direct transcript (the default,
  `tui.transcriptJournal: false`) keeps one active tool block and would finalize
  the wrong one, so its runtime host declares the session incapable of concurrent
  batches through `AgentSession.set_tool_batch_concurrency_supported` and the
  batch runs sequentially. Headless, print, JSON, and RPC modes, and a TUI with
  `tui.transcriptJournal: true`, keep the configured concurrency.
- **Extension hooks wrap execution.** `tool.execute.before` can rewrite arguments
  or deny a call and `tool.execute.after` observes the result. That code runs with
  the agent's permissions and may hold shared state, while only the tool function
  is audited for concurrency, so installing either hook keeps every batch serial.
  A runtime that cannot answer whether a hook exists is treated as having one.

Both gates fail closed: an unknown state means sequential dispatch.

### `tools.maxParallelCalls`

```json
{
  "tools": {
    "maxParallelCalls": 4
  }
}
```

The value is a semaphore bound, not a request for that many calls: `4` means at
most four calls of one batch are in flight. `1` reproduces the sequential
dispatch. A missing or unusable value falls back to the default `4`; a settings
object that does not expose the setting at all stays sequential rather than
guessing a fan-out. The limit never composes with another limit: it does not
raise `subagents.maxConcurrent`, and it does not change how many tool calls a
model may emit.

### What stays guaranteed

- **One result per accepted call.** A failed call produces its own normal error
  result and does not discard the successful results of its independent
  siblings.
- **Call order, not completion order.** Calls finish whenever they finish, but
  the `toolResult` messages are committed in the order the provider issued them,
  so provider replay pairs (`function_call` / `function_call_output` on the
  Responses API, `tool_call_id` on chat-completions) keep the original pairing.
- **Boundaries keep working.** Abort, timeout, tool approval, tool policy, and
  budget checks still run per call inside the normal tool lifecycle. A batch
  re-checks abort and budget at the moment each call would start, so a call that
  was queued behind the semaphore never runs after a boundary: it is recorded as
  a cancelled result so the batch still has one result per call. Calls that were
  already in flight when the boundary arrived are drained; unfinished tasks are
  cancelled and joined before the batch is committed, so no background tool
  outlives its batch.
- **Observable events.** `tool_call_start` events arrive in call order. In a
  concurrent batch they no longer strictly alternate with `tool_call_end`
  events: a batch of three safe reads emits three starts before the first end.
  Anything that assumed strict pairing must set `maxParallelCalls: 1`, and the
  default TUI transcript enforces it through the capability gate above.
- **One correlation id per call.** Ids are truncated to their first 128 characters
  wherever a result is matched back to a call. A native batch whose distinct ids
  collide after that truncation is rejected - `tool_call_parse_failed` with reason
  `colliding_native_tool_call_ids` - rather than dispatched with two calls sharing
  one correlation id. The same rule keeps the control-tool restriction and the
  declared control set (`CONTROL_TOOL_NAMES`) in one place.

### What is deliberately out of scope

Arbitrary shell commands, concurrent writes, and tool combinations whose
interaction has not been audited are not parallelized. The model cannot opt a
tool in, cannot raise the bound, and does not need a new call format; it just
emits several calls, as before.

## Task DAG and subagent concurrency

`spawn_subagent` and `task_graph_create` run child agents, not tool calls. Their
concurrency is bounded by `subagents.maxConcurrent` (session-wide) and an
optional lower per-graph `maxConcurrent`, and each attempt has its own session,
budget, watchdog, and cancellation subtree. Those children dispatch their own
tool batches, so a child may itself overlap two of its reads under
`maxParallelCalls`. See [Task DAG orchestration](../library/task-graph.md).

## Where this is implemented and tested

- Policy metadata and the allowlist: `one/tools/index.py`.
- Dispatch, the result-order window, and the boundary handling:
  `AgentSession._batch_may_run_concurrently`,
  `AgentSession._run_parallel_tool_batch`, and
  `AgentSession._append_tool_result_message` in `one/core/agent_session.py`.
- Settings: `SettingsManager.get_tool_max_parallel_calls`.
- Renderer capability: `TuiRuntimeHost._apply_tool_batch_concurrency_capability`
  in `one/core/tui_runtime_host.py`, asserted in
  `tests/test_tui_runtime_boundary.py`.
- Tests: `tests/test_parallel_tool_execution.py` (overlap, bounds, replay order,
  partial failure, abort and budget boundaries, control tools, the DSML path,
  the renderer capability gate, and extension hooks) and
  `tests/test_agent_tool_parsing.py` (malformed, conflicting, and
  post-normalization colliding call ids).
  The overlap assertions use real threads with a shared barrier rather than
  timing: a barrier can only be crossed if the calls really overlap.
- Generated inventories: [Built-in tools reference](../reference/tools.md) lists
  the declared policy per tool, and [Settings reference](../reference/settings.md)
  lists the default.
