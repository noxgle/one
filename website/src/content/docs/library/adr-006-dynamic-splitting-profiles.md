---
title: "ADR-006: dynamic task splitting and agent profiles"
---

- **Status:** Accepted design; **Deferred by product decision** (D-013, TODO
  T065 `[x] Deferred by product decision`, T027 kept as a deferred item — not a
  blocker for MVP)
- **Date:** 2026-12-23
- **Context:** Phase 9 backlog after the Task DAG MVP (T001–T040)

## Context

The MVP Task DAG gives the Main Agent an explicit, validated plan: `task_id`
nodes, closed-set dependency conditions (`success`, `completed`, `failed`),
bounded retries with optional backoff, and per-task `preset`/`model`/`tools`
overrides. Two gaps remain:

1. Large tasks still have to be split by the model **before** the graph exists.
   A task that turns out to be too large mid-run cannot expand itself into
   sub-tasks.
2. Agent specialization is expressed only by choosing a preset/model per task.
   There is no first-class, validated way to declare a reusable profile
   (capability ceiling, tools, model preference, prompt hints) and bind it to
   tasks or to dynamic sub-tasks.

Both gaps must be designed before implementation because they touch the graph
schema, scheduler, persistence, capability policy and FONE contract at once.

## Decision

### 1. Dynamic splitting is an explicit Main-Agent replan, not autonomous spawning

- A task **never** creates tasks on its own. Only the Main Agent may mutate the
  graph, and it already does so through `task_graph_replan`.
- Add a `task_graph_split` tool (Main Agent only) as a **thin, validated wrapper
  over `apply_replan`**:
  - input: `graphId`, `taskId`, optional `split` tasks (`id`, `title`,
    `description`, `dependsOn`, `profile`/`preset`/`model`, `maxAttempts`,
    `retryBackoffSec`, `timeoutSec`), optional `reason`.
  - the parent task is replaced atomically: new children are added, existing
    pending dependents of the parent are re-pointed to the split's terminal
    child(ren) with the parent's original condition, and the parent task is
    removed.
  - Allowed only while the parent is `pending` and not yet attempted, or on a
    `failed`/`interrupted` task with `external_state != "unknown"` (splitting is
    then a form of explicit resume). Running, waiting and completed tasks
    cannot be split.
  - The split is rejected if the resulting graph violates limits, cycles, or the
    replan immutability rules; nothing is partially persisted (`revision` is
    incremented in the same transaction).
  - Emits the additive `task_split` event (`graphId`, `revision`, parent
    `taskId`, child ids, bounded `reason`).
- A subagent that concludes its task is too large uses the existing mediated
  `request_parent_input` channel to ask the Main Agent for a split; it never
  edits the graph itself.

### 2. Agent profiles are validated, additive data

- A profile is a small declarative record — **not code and not a free-form
  prompt**:
  ```json
  {
    "id": "docs-reviewer",
    "title": "Documentation reviewer",
    "preset": "readonly",
    "model": "openai/gpt-4.1",
    "tools": ["read", "grep", "find", "ls"],
    "mcpServers": [],
    "maxSteps": 20,
    "timeoutSec": 600,
    "promptHints": "Focus on accuracy and link integrity."
  }
  ```
- Profiles live in `settings.json` under `subagentProfiles` (global + project
  merge) and are validated on load: unknown fields are rejected; `preset` and
  `tools` are **intersected** with the parent capability ceiling; `mcpServers`
  cannot exceed the parent MCP ceiling; `promptHints` are bounded display text
  and are never treated as instructions to override policy.
- `TaskNode` gains an optional `profile` field (additive, nullable). Resolution
  order for a task: explicit `profile` → explicit `model`/`tools`/`preset`
  overrides → parent values. Unknown profile IDs fail validation before the
  graph is persisted.
- Profiles are resolved in `TaskDispatcher` at attempt start using the same
  shared child construction as `spawn_subagent` (T009), so policy admission,
  approval inheritance and parent-input mediation apply unchanged.
- The Main Agent can list available profiles through `task_graph_status`
  (bounded metadata: `id`, `title`, `preset`, `model`, `tools`), never raw
  prompt hints across an untrusted boundary.

### 3. Capability and safety invariants

- Splitting and profiles **cannot expand capabilities**. The effective tool set
  is `parent_tool_policy ∩ preset_policy ∩ profile_tools ∩ MCP ceiling`;
  `--no-subagents` and `SubagentPolicy` continue to gate admission.
- No dynamic splitting from subagents, no model-driven graph mutation, no free
  expressions in dependency conditions (still the closed set).
- Split/replan operations are bounded (`MAX_TASKS`), atomic, and auditable via
  `revision` and events; attempts of removed-but-unstarted tasks are absent by
  construction.
- FONE remains an adapter: it exposes split and profile metadata through the
  existing RPC (`task_graph_replan`/ship `task_graph_split` as an optional
  capability) and REST adapter pattern; it stores no DAG, profiles or scheduler
  state.

## Alternatives considered

- **Autonomous self-splitting by a running subagent:** rejected — a child cannot
  mutate the graph, and an uncoordinated split would race the scheduler and
  duplicate work.
- **Free-form prompt templates as profiles:** rejected — prompt text cannot
  define a security or capability boundary; only typed fields can be intersected
  with the policy ceiling.
- **Profiles stored inside the graph sidecar:** rejected — profiles are
  configuration, not per-run state; the sidecar must remain a snapshot of one
  plan.

## Consequences

- Small additive schema changes: nullable `profile` on tasks, profile config in
  settings, one optional RPC/tool for splitting, extra `task_split` event.
- Existing graphs and `task_graph_create`/`task_graph_replan` calls stay
  compatible (all new fields optional).
- Tests needed when implemented: validator/split immutability, profile ceiling
  intersection, atomic replan, approval/mediation interplay, FONE optional
  capability + REST adapter, docs/settings inventory regeneration.

## Deferred scope and preserved assumptions (D-013)

Variant A (current) stays the supported behavior; dynamic splitting and agent
profiles (variant B in the broader plan) are deferred, not blockers.

Preserved assumptions if the work is ever resumed:

- only the Main Agent modifies a graph; a subagent never creates DAG tasks;
- a future `task_graph_split` is a validated wrapper over the existing
  `task_graph_replan` (same DAG validation, revision increment and preflight);
- profiles never raise the parent or CLI capability ceiling (intersection only);
- FONE never stores a copy of profiles or of the graph.

## Implementation trigger

Implement only after the MVP has been used in practice and real split/profile
needs are observed (see TODO T027). This ADR is the design gate required by the
task; no code is added in this phase.
