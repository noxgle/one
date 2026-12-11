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
