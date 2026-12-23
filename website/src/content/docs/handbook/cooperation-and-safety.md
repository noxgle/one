---
title: "Cooperation and safety"
---

> ## ⚠️ Workspace trust warning
>
> Starting `one` in a repository can execute arbitrary Python from
> `.one/extensions/*.py` and shell commands from MCP configuration in
> `.one/settings.json`. **Use it only in repositories you trust.** To inspect an
> untrusted repository, start with:
>
> ```bash
> one --no-extensions --no-mcp
> ```
>
> Extensions and MCP servers are not sandboxed; they run with `one`’s
> permissions. Tool approval is an approval gate, not a sandbox or security
> boundary.

## Two independent controls

ONE exposes two orthogonal controls. Changing one never changes the other:

| Control | Setting | Controls |
| --- | --- | --- |
| Tool approval | `tools.approval` | Approve/Reject before tools listed in `tools.approvalTools` |
| Agent autonomy | `agent.autonomous` | Whether the model may ask questions with `ask_user` |

Defaults: `tools.approval = false`, `agent.autonomous = true`. That keeps the
established behaviour for users who never opted into cooperation.

### Four combinations

| Tool approval | Agent autonomy | Behaviour |
| --- | --- | --- |
| on | off | The agent may ask questions; gated tool calls need approval. |
| on | on | The agent works alone; gated tool calls still need approval. |
| off | off | The agent may ask questions; no approval gate. |
| off | on | The agent works alone; no questions and no approval gate. |

The common case is **approval on, autonomy on**: the agent investigates and
decides, but every gated change still waits for a human.

### What each control does not do

- Tool approval does not sandbox tools, extensions, MCP servers, or commands.
- Autonomy does not grant extra permissions. When authorization is missing, the
  agent must stop and report the blocker instead of guessing.
- Answering an `ask_user` question never approves a later tool call.

## Configuration and migration

```json
{
  "tools": { "approval": false },
  "agent": { "autonomous": true }
}
```

Existing configurations migrate on read, without rewriting the file:

- explicit `agent.autonomous` always wins;
- without that key, `tools.approval = true` implies `agent.autonomous = false`
  (the historical cooperation behaviour);
- otherwise autonomy defaults to on.

The normalized values are written on the next explicit settings save only.

## CLI flags

```bash
--confirm-tools / --no-confirm-tools   # tool approval for this run
--autonomous / --no-autonomous         # questions allowed or disabled for this run
--cooperation                          # legacy alias: --confirm-tools --no-autonomous
```

Per-run flags never persist. `--cooperation` keeps its historical meaning.
Explicit flags win per axis; a direct contradiction (for example
`--cooperation --no-confirm-tools`) is a usage error (exit 2).
`--no-autonomous` is rejected in `text`, `json`, and `--print` (no answer
channel), and in `one run` unless `--answer-file` is supplied.

## TUI

- `Ctrl+Z` toggles tool approval only.
- `Ctrl+Y` toggles agent autonomy only.
- `/approval [on|off]`, `/autonomous [on|off]`, and their status forms manage
  each axis.
- `/cooperation [on|off]` remains the legacy pair: approval on + autonomy off.
- Use the visible Approve/Reject controls (or `Alt+A`/`Alt+R`) for approvals.
  Normal prompt input remains available while an approval is pending.

## Interactive CLI (`one` without `--mode`)

- `Ctrl+A` toggles tool approval.
- `/approval` and `/autonomous` manage each axis; `/cooperation` is the pair alias.

## Subagent policy and parent-input mediation

Three independent control axes apply when subagents are used:

- `subagents.enabled` / `SubagentPolicy` — admission of new subagent runs for
  both the Task DAG scheduler and direct `spawn_subagent`. `--no-subagents` is
  a hard process ceiling that no run override or model decision can raise.
  Effective admission is `process_capability_enabled AND settings_enabled AND
  run_enabled`, where `settings_enabled` is the existing `subagents.enabled`
  session setting (there is no separate durable global policy layer). The
  snapshot reports which source paused dispatch (`process_capability`,
  `settings`, or `run`).
- `agent.autonomous` — whether a Main Agent may ask the human through
  `ask_user`. Children never call `ask_user`: they are forced autonomous at
  runtime, even if a provider emits a direct call or an old tool list contains
  it. The Main Agent is the only human-facing surface.
- `tools.approval` — independent tool gating inherited at child creation. It
  is not bypassed by autonomy, parent-input mediation, Task DAG dispatch, or
  an answer to `ask_user`. Approval requests keep their origin
  (`sessionId`, `taskId`, `attemptId`, `graphId`, `runNodeId`) so a parent,
  task, or subagent identity is never collapsed into "main".

Turning subagent policy OFF never cancels already-running children. It stops
new attempts, leaves ready DAG tasks pending/ready, emits
`task_dispatch_paused` (`dispatch_paused: subagents_disabled`), and does not
retry or fail tasks because of the toggle. Turning it back ON re-evaluates
readiness and resumes dispatch without duplicating an attempt. Cancellation
remains an explicit `cancel_run` / `cancel_run_subtree` / `cancel_task` action.

A subagent that lacks essential context or a task decision calls
`request_parent_input` instead of `ask_user`. The request is persisted in the
session JSONL as a `parent_input` entry, correlated by `requestId`, `taskId`,
and `attemptId`, and mediated up the parent chain; each ancestor gets a chance
before the Main Agent. Only when the Main Agent's own autonomy allows it does
it consolidate a human decision through `ask_user`. An autonomous Main Agent
adopts only an explicit safe recommendation from the request (resolution
`recommended`) or finalizes an explicit blocker (`resolution: blocked`); it
never guesses and never auto-approves a tool call.

While a blocking request waits, the DAG attempt is
`waiting_for_parent_input` (derived `blocked_waiting_input`) rather than
`failed`; the child watchdog treats an explicit parent-input wait as
coordination, not idleness. After an answer, the same attempt continues with
its original `attempt_id`; no new DAG dependency or attempt is created.
`parent_input_requested`, `parent_input_resolved`, and
`parent_input_cancelled` are additive RPC/TUI events. Requests survive
session restart as pending records. A non-blocking request is recorded and
mediated without pausing the attempt.

In the TUI all three kinds of subagent traffic stay in the single transcript
surface and are visually distinct: a context question is shown as
`[Mediation] context question from task … · attempt … · graph … · run node …
· agent …` (with its reason and recommendation when supplied), a tool approval
uses the Approve/Reject overlay headed `PENDING TOOL APPROVAL` with `Agent:` and
`Source:` lines, and a child result stays a normal tool result. `/parent-inputs`
lists open requests, and the sidebar shows the pending count plus the age of the
oldest request (`pendingParentInputsWaitSeconds`). Policy changes, dispatch
pauses, and resumes appear as `[Policy]` and `[Graph]` status lines, and the
`/graph` summary adds `waiting for parent input: N` and `dispatch paused: …`
when present.

The RPC surface exposes `get_subagent_policy`, `set_subagent_policy` (global
or run scope), `get_pending_parent_inputs`, `answer_parent_input`, and the
existing approval protocol now carrying source attribution. Answering parent
input never approves a tool; `answer_question` remains a human answer to
`ask_user`, not an approval.

## Modes without an approval channel

`--mode text`, `--mode json`, and `--print` have no interactive approval
channel. If approval is enabled, gated calls fail closed with an actionable
reason instead of running silently. `--mode json` keeps stdout valid JSON.

RPC has a separate, correlated approval protocol (see the RPC reference), so the
client decides; `ask_user` availability follows `agent.autonomous`, not approval.

`one run` uses terminal stdin for approval when the gate is enabled. At EOF the
operation is rejected. Questions need `--answer-file`; without it the agent
proceeds autonomously. `--json` keeps the result document on stdout and sends
approval prompts to stderr.

## Asking questions

`ask_user` is available only when `agent.autonomous = false` and the active mode
has a real answer channel. Three argument forms are supported.

A single open question, answered with free text:

```json
{ "question": "Which directory should I use?" }
```

A decision form with **three concrete options per question**, one recommended
option (by id) and a short reason. Use `1-8` questions; prefer at most five:

```json
{
  "questions": [
    {
      "id": "compatibility",
      "question": "How should compatibility be kept?",
      "options": [
        { "id": "full", "label": "Keep full compatibility" },
        { "id": "migration", "label": "Keep compatibility through a migration window" },
        { "id": "remove", "label": "Remove the old configuration in this version" }
      ],
      "recommended_option": "migration",
      "recommendation_reason": "A migration window avoids a sudden behaviour change."
    }
  ]
}
```

The older `recommendation: "yes" | "no"` shortcut is still accepted and is
adapted to two options (`Yes`/`No`) at runtime, so existing prompts and clients
keep working. Do not mix the two shapes in one call.

The runtime adds a fourth **Custom answer** choice with its own text field for
each question, plus one optional shared `additional_text`. Question ids and
option ids are model-authored and validated for uniqueness; invalid forms are
rejected instead of silently repaired. Answer the whole form once:

```json
{
  "answers": [
    { "questionId": "compatibility", "selected_option": "migration" },
    { "questionId": "scope", "selected_option": "custom", "answer_text": "Global, then project." }
  ],
  "additional_text": "Migrate existing files."
}
```

The tool result preserves `selected_option`, `selected_label`, `answer_text`
and the original `recommended_option`, so the model can tell an accepted
recommendation from another choice or a custom answer. Cancelling a form (the
TUI **Cancel** button, or `"cancelled": true` in RPC/`--answer-file`) releases
it with the recommendations and an explicit `cancelled` flag. Enabling agent
autonomy while a question is pending also releases it.

The legacy single-question form still works and returns free text.

## Tool changes and recovery

`apply_patch` validates collisions and symlink paths and uses staging/rollback,
but it cannot guarantee recovery from power loss, hostile concurrent filesystem
changes, or rollback I/O failure. Review changes and retained backups when an
error is reported.
