---
title: Configuration precedence and security
---

Settings merge recursively: built-in defaults, global `settings.json`, then
project `.one/settings.json`. A non-object replaces the previous value; some
settings have additional normalization or restrictions. CLI options and runtime
choices may override settings for specific operations; there is no universal
rule that every CLI option maps to a setting. See the [settings inventory](../reference/settings.md).

The global state directory defaults to `~/.config/one`, or `$XDG_CONFIG_HOME/one`;
`ONE_CODING_AGENT_DIR` overrides both. Legacy state may be migrated; see
`one/config.py`. Authentication precedence is runtime input, stored `auth.json`,
then the provider environment variable. Do not commit secrets or paste them into
prompts. Sessions, reports and checkpoint contents can also be sensitive; local
permissions do not make them encrypted backups.

Extensions and MCP servers run with your permissions. For an untrusted repository
start with `one --no-extensions --no-mcp`; project configuration is not a trust
boundary. `readonly` enforces ONE-mediated restrictions, not OS isolation or
network blocking. See [presets](../library/presets.md),
[checkpoints](../library/checkpoints.md), and the [environment reference](../reference/environment.md).

### Tool approval and agent autonomy

These are two separate settings, not one cooperation switch:

- `tools.approval` gates the tools in `tools.approvalTools` behind Approve/Reject.
- `agent.autonomous` decides whether the model may ask questions with `ask_user`.

Subagent admission is a third independent axis: `subagents.enabled`
(`SubagentPolicy`) controls whether new children may start. `--no-subagents`
is a hard ceiling for the process; a run-scoped toggle or model decision cannot
raise it. Subagents are forced autonomous at runtime and cannot call
`ask_user` directly; they use the internal `request_parent_input` channel to
their parent chain, and only the Main Agent can escalate to the human through
`ask_user` when its own autonomy allows it. `tools.approval` stays inherited
and independent of both autonomy and parent-input mediation. Turning subagent
admission OFF leaves running children alive, pauses DAG dispatch and keeps
ready tasks pending without failing or retrying them. Approval requests carry
their source session/task/attempt identifiers. See
[Cooperation and safety](../handbook/cooperation-and-safety.md).

The defaults are `tools.approval: false` and `agent.autonomous: true`. Old
configurations are interpreted on read: when `agent.autonomous` is absent and
`tools.approval` is true, autonomy is treated as false to preserve the historical
cooperation behaviour; the file is not rewritten unless you save settings again.
Explicit `agent.autonomous` always wins. The legacy CLI flag
`--cooperation` maps to `--confirm-tools --no-autonomous`. See
[Cooperation and safety](../handbook/cooperation-and-safety.md).
