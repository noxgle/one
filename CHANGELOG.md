# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html)
pre-1.0 (breaking changes may occur in 0.x releases).

## Unreleased

- **Every CI job now declares a `timeout-minutes` ceiling (#121).** No job in
  `.github/workflows/ci.yml`, `docs.yml` or `fone.yml` set one, so a hung run ran to
  GitHub's 6 h default and was reported as `cancelled`: no test summary, no per-step
  diagnostics, `gh api … --jq '.steps[]'` returned nothing, and the pull request still
  showed `MERGEABLE` with `mergeStateStatus: UNSTABLE`, inviting a merge decided by the
  jobs that happened to pass. On the commit the issue was filed from, `test-base`, three
  `test-changed` matrix entries and the FONE jobs were still green-or-cancelled while two
  real test failures stayed invisible until they were found by hand. Ceilings: `lint` 10,
  `test-base` and `test-changed` 45, `test-full-matrix` 60, `build` 25, `docker` 30,
  `docs.yml` 30, FONE `changes` 10 / `fone-unit` 30 / `fone-rpc-contract` 30 /
  `fone-image` 45; the previously ungarded `release.yml` `verify-build-publish` (which runs
  the complete suite before publishing) gets 60 and `fone-release.yml` `publish` gets 30,
  so no job is left without a ceiling after a tag exists. The values sit far above the
  measured runtimes (full suite 686–717 s, FONE unit suite 29–38 s), so they fire on a hung
  job, not on a slow-but-correct one. `test-changed` also exports
  `PYTEST_ADDOPTS: --durations=30`, so the selected set reports its slowest tests instead of
  leaving duration evidence to the nightly matrix. A hung single test still consumes its
  whole job budget: `pytest-timeout` is a separate dependency decision and is not added
  here. Guarded by `tests/test_test_changed.py`, which asserts that every job of every
  workflow declares a ceiling, that the `test-base`/`test-changed` ceilings exceed the
  selector's own `--timeout` budget (so the selector, not GitHub, reports the timeout), and
  that `test-changed` carries the duration flag.
- **Golden snapshots no longer drag the full suite with them (#156).**
  `tests/snapshots/**` stayed in `scripts/test_changed.py:FULL_TRIGGERS` after #151 removed
  the `one/config.py` half of #140, so every regenerated snapshot ran the complete root
  suite in the change-selected CI jobs — and because the three TUI goldens render the
  version string, that meant **every user-visible release** paid it. Documented case: job
  `164025751259` on PR #147, whose whole diff was three snapshot files plus version pins,
  printed `fallback: FULL SUITE (tests/snapshots/tui/base.txt: test, CI, packaging, or
  project configuration)` and then `5021 passed … in 686.24s`. Snapshots are outputs of
  specific test modules, not shared infrastructure, so they now map onto them:
  `tests/snapshots/tui/**` → `tests/test_tui_snapshots.py`, `tests/test_tui_streaming.py`,
  `tests/test_tui_transcript.py`, `tests/test_tui_rendering.py`; `tests/snapshots/rpc/**` →
  `tests/test_rpc_snapshots.py`, `tests/test_rpc_mode.py`. A snapshot file no rule covers
  still falls back, now with an honest reason (`unmapped snapshot artifact with no reader
  entry; using the full suite`) instead of the generic configuration one: `tests/snapshots/tui_full_turn.json` is
  deliberately left unmapped because no test module reads it any more (its full-turn test
  was removed in `7a56182`), and `tests/test_test_changed.py::test_committed_snapshots_are_mapped_or_deliberately_unmapped`
  fails if a committed golden is neither mapped nor listed there. The full suite is still the
  pre-merge gate in `test-base`; only the change-selected matrix jobs stop paying for
  unchanged areas. `tests/test_test_changed.py` is the fixed focused list here, so it is run
  explicitly rather than relying on a suite mapping.
- **Every golden now names the test that asserts it (#156, review follow-up).** A directory rule can
  prove which family of tests a snapshot belongs to, not that any test compares a given file:
  `tests/snapshots/tui/new.txt` satisfied `tests/snapshots/tui/**`, selected the right modules, and was
  validated by nobody. `GOLDEN_READERS` maps each committed golden to the module that asserts it, the
  selector unions those readers with the family rule so a mapping can never narrow coverage, and
  `golden_reader_gaps()` reads that module's own source to confirm it references the golden. Four silent
  gaps are now reported: a committed golden with no reader entry, a reader that never names it, a reader
  that does not exist, and a manifest entry left behind by a deleted golden. A golden that deliberately
  has no reader must be declared in `UNREFERENCED_SNAPSHOTS` (`tui_full_turn.json` today), and the test's
  exception list is derived from that declaration so the manifest and the guard cannot drift apart.
- **The selector's wall-clock budget now follows the selection (#156).** `--timeout` had a
  single `900` default applied to whatever it ran, while a full-suite fallback measured 686 s
  on a CI Python 3.13 runner: under four minutes of margin, so a slower runner turned a green
  change into `exit 124` instead of a test failure. The default is now
  `FULL_SUITE_TIMEOUT_SECONDS` (1800 s) when the selection *is* the full suite and
  `DEFAULT_TIMEOUT_SECONDS` (900 s) for a mapped selection, printed as a `time budget:` line
  before any command runs; an explicit `--timeout` still wins and is never widened for the
  caller, and `--timeout 0` is still rejected.

## [0.1.195] - 2026-12-31

- **Settings writes validate the setting, not the typed key (#137).**
  `SettingsManager.set_config_value()` previously guarded only three exact dotted
  leaf keys (`context.policy`, `generation.maxOutputTokens`,
  `webConnect.userAgent`), so a parent write bypassed every rule: `one config
  webConnect '{"userAgent":"bad\r\ninject","maxRedirects":-5}'`, `one config
  generation '{"maxOutputTokens":0}'` and `one config context '{"policy":"nonsense"}'`
  all exited 0 and persisted a file that `get_web_connect_settings()` and the other
  getters then rejected, leaving `web_connect` dead until `settings.json` was edited
  by hand. Validation is now a property of the setting: dotted-path segments are
  validated first (a malformed key never reaches validation or persistence), the leaf
  value is normalized through its own validator (`webConnect.userAgent`
  `"  MyAgent/1.0  "` → `"MyAgent/1.0"` is what gets persisted), and every validated
  setting the write can affect is re-checked against the merged settings the runtime
  getters read, so a parent write hits the same rules as its leaf keys. Rejected
  writes restore the previous `_global`/`_initial` state and `_save_global()` never
  runs, so nothing is persisted and nothing is mutated in memory (the rollback style
  already used by `set_tool_approval`). Validated on write: `context.policy`,
  `generation.maxOutputTokens`, `generation.defaultTopP`/`defaultTopK`
  (`one/core/sampling.py:optional_top_p`/`optional_top_k`), the whole `webConnect`
  group through the new module-level `validate_web_connect_settings()` (now the single
  rule source shared by `get_web_connect_settings()`, the write guard and the Doctor;
  `one/tools/web_connect.py:validate_web_connect_user_agent()` stays the User-Agent
  rule), `askUser.timeoutSec` (>= 0), `providers.timeoutSec` (>= 10), `runBudget`
  through `RunLimits.from_config` and `presets` through `validate_preset_overrides`.
  Open-ended groups (`providerProfiles`, `mcpServers`, `thinkingBudgets`, `compaction`
  sub-maps, `tools.*`, `tui.*`) stay unvalidated on write, because their getters
  normalize them to defaults today. The rules live in one shared surface,
  `SettingsManager.validate_config_value(key, value)`, which returns the normalized
  value or raises `ValueError` naming the key, and one shared raw-text parser,
  `settings_manager.parse_config_value_text()`, used by `one/cli/main.py`, the Textual
  `/config` path, the legacy TUI `/config` path and `one/modes/interactive_mode.py`, so
  no mode re-derives the rule or swallows a `json.loads` failure in a bare
  `except: pass`. Every validator on this surface is ValueError-only: an arbitrarily
  large int or `1e999` (which `math.isfinite()`/`float()` turn into `OverflowError`) is
  reported as `webConnect.timeoutSec must be a positive finite number`, and the rollback
  also catches `OverflowError`/`TypeError`, so a rejected value can never leave a
  settings layer poisoned for the rest of the session. When the offending value lives in
  the other layer the error names that scope and its file — `project settings:
  webConnect.maxRedirects must be a non-negative integer; fix it in the project settings
  file (/path/to/.one/settings.json)` — and the repair itself succeeds, because
  validation runs against the settings as they would be after the write (`Updated
  config: webConnect.maxRedirects (project settings)`). A write to a validated group key
  persists the normalized subtree, so `one config webConnect '{"userAgent": "
  MyAgent/1.0  ", "maxRedirects": 2}'` stores `"MyAgent/1.0"`, and a key with an empty
  segment is rejected instead of silently collapsing (`Invalid config key segment:
  'webConnect..maxRedirects' has an empty segment`). `one/cli/main.py` no longer
  swallows a JSON parse failure: `one config webConnect.maxRedirects -- -5` now reaches
  the validator as the number `-5` (the leading `--` is dropped before the value tokens
  are joined) and is rejected with
  `webConnect.maxRedirects must be a non-negative integer` and CLI exit 2 instead of
  persisting the string `"-- -5"`; a non-JSON value for a key whose validated type is
  numeric or boolean is a usage error (exit 2) ending with `requires a JSON value
  (number, boolean, string or object)`, while bare text for an unvalidated open key
  (`one config theme dark`) and every previously valid JSON value
  (`one config theme '"dark"'`, `one config tools.maxSteps 9`, `one config
  context.policy provider-default`) keep working unchanged. Interactive and legacy-TUI
  `/config` now report the rejection and keep the session running instead of dying on an
  unhandled traceback. `one doctor` reports a stored numeric `webConnect` limit out of
  range — including a non-finite stored value — as `settings.invalid_value` (matching
  the existing `webConnect.userAgent` precedent), keeps `settings.nested_type` quiet for
  a value like `-5`, whose type is valid, and no longer collapses to a generic `A
  diagnostic check failed safely.` with no settings findings. `subagents.timeoutSec`
  alias behavior, RPC `set_config_value` framing, tool schemas and events are unchanged.
  Review follow-up (P2): `get_run_limits()` and `get_preset_overrides()` validate every
  settings layer before merging, so a write guarded only against the merged view could be
  accepted while the getter it was meant to fix kept raising — a global
  `runBudget.maxTokens = -1` shadowed by a valid project `runBudget` merges cleanly and
  `one config runBudget.maxTimeSec 60` exited 0. Such a write is now also checked against
  the raw layers, for exactly the settings whose getters validate layers (`runBudget`,
  `presets`), and is rejected with the offending scope, key and file named while both
  files stay untouched; `validate_config_value()` applies the same two views so no mode
  diverges, and the repair write of the offending key still lands in the layer that holds
  it. `webConnect` deliberately keeps its merged-view rule, because
  `get_web_connect_settings()` validates the merged settings, so a value shadowed there
  stays a Doctor finding rather than a reason to block unrelated writes in the group.
  Review follow-up (P3): a stored number too large for a float (`runBudget.maxTimeSec:
  10**400`, a 400-digit `generation.defaultTopP`) raised `OverflowError` inside
  `RunLimits.__post_init__` and inside `optional_top_p()`, which neither
  `SettingsManager.get_run_limits()` nor the Doctor caught, so one bad value produced an
  unhandled traceback (CLI exit 1) or a generic `check.failed` with no settings findings
  at all. `RunLimits` is now ValueError-only through a non-raising finiteness check that
  reports `runBudget.maxTimeSec must be a non-negative finite number`, and the Doctor's
  `generation`, `runBudget` and `presets` validators catch the same
  `TypeError`/`ValueError`/`OverflowError` set already used for `webConnect` and
  `subagents`, reporting `settings.invalid_value`, `settings.run_budget_invalid` or
  `settings.presets_invalid` instead.
  Review follow-up (P2, second pass): the rejection message now names each offending
  layer's own defect instead of repeating one blamed rule for every layer, so a global
  `runBudget.maxTokens = -1` and a project `runBudget.maxCostUsd = "oops"` are reported as
  the two different problems they are; offender detection uses the getters' own presence
  rule, so a layer that does not name the setting holds no value, cannot be blamed for a
  rejected write and is never offered as a repair target. Review follow-up (P3, second
  pass): the legacy `budget` group had no write rule at all, so `one config
  budget.maxTimeSec 1e999` exited 0 and persisted `inf`, which
  `get_budget_max_time_sec()` then turned into an uncaught `OverflowError` inside
  `AgentSession._budget_exceeded()` — a crash in the middle of a turn. `budget` is
  validated on write now, against the merged settings only (its getter reads the merged
  settings), and the rule is exactly the getter's usability rule: a float, `null` and an
  arbitrarily large integer stay accepted as they always were, while a non-number, a
  boolean and `inf`/`-inf`/`nan` are rejected with `budget.maxTimeSec must be a finite
  number` and nothing persisted. A `settings.json` edited by hand can still hold such a
  value, so the getter keeps its own guard and raises the same naming `ValueError` on the
  settings contract instead of `OverflowError`.

- **Warnings now carry a human sentence on every transport (#130).** A
  `type: "warning"` event has a stable contract: `warning` is the machine code,
  `message` is one bounded human sentence, and `reason` is a short machine label.
  `AgentRuntimeFacade._event_projection` previously dropped `message`, so only
  `output_truncated` was readable in the TUI and every other warning
  (`sampling_unsupported`, `prompt_cache_fallback`, `temperature_unsupported`,
  `tool_output_pruning_cache_conflict`, `compaction_skipped`,
  `compaction_output_reduced`, `compaction_extractive_fallback`,
  `compaction_truncated`) rendered nothing, while RPC already forwarded it. The
  projection now carries a sanitized, byte-bounded `message` for `warning`
  events only, leaving every other event DTO unchanged; RPC and interactive mode
  forward raw events, so they carry the same fields without that bounding and a
  client must sanitize `message` itself.
  The TUI has one generic warning branch (message → reason → code, with the
  previous `output_truncated` wording kept) and interactive mode prints one
  `[Warning]` line instead of nothing; both collapse newlines so a warning is
  one display line and never stringify a non-string `warning` code.
  **Field values that changed:** the `self_edit_stale_module` warning's `reason`
  was a sentence and is now the label `already_imported`, with that sentence
  moved to `message` (a non-additive value change for any client that rendered
  `reason`); `tool_output_pruning_cache_conflict` is now emitted once per session
  instead of once per provider request; the `compaction_skipped` warning is now
  emitted only when the skip left the request genuinely unsendable, because the
  `compaction_end` line already reports an ordinary skip; and a non-finite number
  in a projected lifecycle field becomes the literal `<non-finite>` instead of
  raising inside the facade's event path. Documented in the portal under
  library/architecture and guides/automation-rpc, and guarded by the new
  `tests/test_warning_events.py`. No field was renamed or removed.

- **Shared prompt aligned with native multi-call batching (#135).** The model-facing
  instructions used to tell every model to emit exactly ONE tool call per response
  and that execution order equals the order of its responses, contradicting the
  native tool batching and bounded parallel dispatch from #98. Both shared prompt
  locations (`_BASE_PROMPT` in `one/resources/resource_loader.py` and
  `_PRESET_TOOL_PROTOCOL`) now select their tool-call block from one injected
  policy: `DefaultResourceLoader.get_system_prompt(..., native_tool_calling=...)`
  is driven by the active provider's `supports_native_tools`, and
  `AgentSession._build_runtime_system_prompt` passes that flag (falling back
  through older loader signatures). Native mode allows several independent tool
  calls in one assistant response, encourages batching independent reads/lookups
  when useful (optional, not a requirement), keeps dependent calls sequential by
  waiting for the result, restates that only an all-`parallel_safe` batch may run
  concurrently under `tools.maxParallelCalls` with abort, budget, approval and
  renderer gates unchanged, and keeps `finish`, `ask_user` and
  `request_parent_input` alone in a response. The text-only JSON fallback keeps
  its existing single-dict contract byte-for-byte (and its strict-JSON wording),
  so smaller/non-native models are not asked for output the parser cannot read.
  The shared managed-process policy also states that a tracked `bash`
  background group is owned and cleaned up at the session boundary while
  `spawn_subagent` and Task DAG tools run independent agent work, not arbitrary
  tool calls or persistent shell processes. The `# MCP Tools` section and the
  tool-list heading in `_BASE_PROMPT` follow the same selection, so native mode
  no longer tells the model to print tool calls as `{"name": ..., "args": ...}`
  JSON while the text-only fallback keeps that wording. No runtime execution
  policy, tool schema, event or parser contract changed.

- **web_connect identifies ONE by default (#125).** Every request the built-in
  `web_connect` tool makes now sends
  `User-Agent: ONE/<VERSION> (+https://one.noxgle.com)`, with the version read from
  `one/config.py:VERSION` (`one/config.py:default_web_connect_user_agent()`) so the
  advertised identity tracks releases and carries no OS, hostname, hardware or other
  machine-specific detail. The value is configurable through the existing
  `webConnect` settings precedence (`webConnect.userAgent` in global or project
  `settings.json`) and is sent unchanged on every redirect hop; the generated default
  is applied at read time and is never written into a user's settings file. One
  validator, `one/tools/web_connect.py:validate_web_connect_user_agent()`, is used by
  both `SettingsManager.get_web_connect_settings()` and the tool itself, so a value
  containing CR or LF, any other control character (including at the ends), non-ASCII
  text or more than 512 characters fails as a `WebConnectError` before the request
  starts instead of injecting an extra header; trimming can never launder one because
  the header sent is compared against its own validated form. The same rule runs at
  write time in `SettingsManager.set_config_value()`, so `one config
  webConnect.userAgent ...` rejects an unusable value (CLI exit 2) rather than
  persisting a settings file that makes every later `web_connect` call fail, and
  `one doctor` reports such a stored value as `settings.invalid_value`. TLS
  verification, redirect handling, byte limits and every other request header and
  setting are unchanged; no relay, proxy, dependency or network-routing change is
  introduced, and the client IP and TLS fingerprint are unaffected.

- **Contributor rule: a merged PR must close the issue it completes (#143).**
  `CONTRIBUTING.md` now states the issue-linkage convention instead of leaving it as an
  undocumented habit: a PR that finishes an issue carries `Closes #<number>` or
  `Fixes #<number>` in its body so the merge closes it, and `Refs <issue URL>` is the
  deliberate non-closing link, usable only when the body says what shipped, what did not,
  and which issue owns the rest. The same rule appears as an `Issue linkage:` field in the
  PR-body validation template and as item 7 of the submission checklist. Motivation: PR
  #129 merged the fix for #123 while linking it as `Refs`, which closes nothing, so a
  completed `bug` stayed in the open list until it was closed by hand with an explanatory
  comment. `tests/test_test_suites.py` gained
  `test_contributing_states_the_issue_linkage_convention` so the rule cannot silently
  leave the file. Contributor guidance only: no behavior, CLI, settings, event, or API
  change, and no version bump.

- **Task DAG #109 - detect nodes racing over shared files.** Declared dependencies
  order nodes, not files, so a node with no dependency on a writer could review a
  version a concurrent sibling was still replacing and its findings were copied
  into the fan-in report unchanged. Every file a `read` tool opens is now hashed at
  read time and recorded as an artifact with `kind: "read"`, next to the captured
  writes; a read view is counted as `readArtifactCount` and never as a produced
  file or a side effect, so `artifactCount` keeps its old meaning. The new
  `one/core/task_graph_files.py` ledger derives bounded
  `staleArtifactRead`, `concurrentFileWrite` and `supersededArtifactWrite` conflicts
  from those manifests plus attempt windows, reports them in `graph_diagnostics`
  (`fileConflicts`, `fileConflictCount`, `fileConflictKindCounts`,
  `staleArtifactReadCount`, `tasksAwaitingStaleArtifactWarning`, `fileConflictHint`),
  emits `task_file_conflict` when an attempt's own manifest proves one, and warns a
  not-yet-dispatched fan-in node in its prompt while pinning each upstream artifact
  as `ref`/`kind`/`sha256`/`mtime` instead of a bare path. Observational only: no
  node is serialized, no dispatch is blocked, and no task status, retry disposition
  or outcome changes. The read fingerprint now travels on the registered
  `ToolDef.fn` seam rather than a private import inside `AgentSession` (#119):
  `one/tools/read.py:read_tool` is both the registered `read` body and the
  snapshot-capable one, it returns the fingerprint under the internal
  `READ_SNAPSHOT_RESULT_KEY` channel that `AgentSession` removes before the
  result reaches a payload, evidence or the provider, and the byte bound is
  declared once next to the reader and re-exported by the ledger. Replacing
  `all_tools["read"].fn` again replaces what actually runs, so the
  worker-thread, off-event-loop and lifecycle contracts in
  `tests/test_agent_tool_calls.py` and `tests/test_progress_summary.py` cover
  `read` like the rest of the read-only family instead of leaving the
  registered function unused.

- **Stable prompt cache for every provider (#112, follow-up to #93/#108).** The Active
  Plan and Current Date no longer rewrite the system prompt for non-Codex adapters, so
  creating, updating or clearing a plan no longer invalidates the provider-side cached
  prefix. OpenAI, Azure-style Chat Completions, OpenRouter, Strata, llama.cpp, Ollama and
  Ollama Cloud append the marked `<system-reminder>` block as their own trailing request
  turn, after the tools, system block and history; Anthropic appends it as a final block
  after every `cache_control` breakpoint has been assigned; Gemini appends it as a
  trailing user part instead of folding it into `systemInstruction`. Nothing volatile is
  inserted before the reusable part of the request any more, so the section providers cache
  (system prompt, tool definitions and history) stays byte-identical. `AgentSession` chooses the
  channel per adapter: `adapter` when the adapter exposes the dedicated `runtime_context`
  parameter, `developer_message` for pre-GPT-6.2 Codex (unchanged from #108), and a
  trailing user turn for any adapter without such a channel, so a custom or third-party
  adapter can never silently lose the active plan. Prewarm and compaction requests keep
  building only the stable prefix, the block is counted exactly once by the token estimate,
  gauge and context usage, and llama.cpp token counting sees the request the chat call
  actually sends. A persisted plan marker no longer flattens into an empty `user` turn
  when the raw message branch is reloaded (model switch, native-compaction retry or
  fallback), so the reusable history stays intact. Codex request behavior from #108 is
  untouched.
- **History fingerprint for cache diagnostics (#112 review).** `get_context_usage()` now
  reports `conversationHash` next to the existing prefix fingerprint: the fingerprint over
  the complete normalized conversation the provider actually sees - role, content and the
  private native tool-call correlation fields - serialized as canonical JSON, and excluding
  the request-scoped runtime block and the progress handoff. `provider_request_start.prefixHash`
  covers only the system prompt and the native tool definitions, so a change inside the
  history was invisible in the logs. No event payload changed.
- **Prompt-cache documentation corrected (#112 review).** `promptCache` is passed only to
  adapters that accept it, which today means Codex. Anthropic always attaches its own
  `cache_control: {"type": "ephemeral"}` breakpoints to the system block and the last user
  message, so Anthropic requests carry cache breakpoints - and cache-write billing - even
  with the all-off defaults, and `ttl`, `key` and `prewarm` have no Anthropic effect; Gemini
  sends no cache fields at all. The handbook section and the settings docstring now say so,
  and they also document the per-adapter channels for volatile plan/date state.
- **Usage from the terminal Chat Completions chunk.** A server that sends a usage-only
  final chunk (OpenRouter and OpenAI `stream_options.include_usage`) now has those
  counters captured instead of losing them: the terminal chunk supplements the completion
  rather than replacing it, and a short grace window ends the wait once the finish reason
  is known instead of holding a stream that never closes. The `timings` fallback for
  llama.cpp keeps its final completion chunk.

- **Enriched `ls` and `find` (#107).** Read-only filesystem inspection no longer
  needs `bash ls` / `bash find`. `ls` gained `long` (entry type, size in bytes,
  permission mode and UTC `modifiedAt`), `sort: name|mtime|size`, `recursive`
  (root-relative paths) and bounded `maxResults` / `maxDepth`; `find` gained
  `type: file|dir|any`, `maxDepth`, `exclude` (globs that prune whole subtrees)
  and `maxResults`. `maxResults` defaults to 200 with a hard maximum of 1000,
  `maxDepth` defaults to 8 with a hard maximum of 32, and every scan is also
  bounded by a fixed 20 000-entry work budget and a 64 KiB output budget that
  only cuts between complete entries. Results carry machine-readable
  `resultCount`, `truncated`, `truncationReason`/`truncationReasons`
  (`max_results`, `max_depth`, `scan_budget`, `output_bytes`), `scanComplete`
  and a bounded `scanErrors` summary, so a partial listing is never mistaken for
  a complete scan — and a limit is only reported when it actually omitted something,
  so an empty directory at `maxDepth` or a budget that ran out with nothing left
  unread does not claim an incomplete scan. Traversal is deterministic (sorted within
  each directory, depth-first) and never follows directory symlinks. `find` globs are
  component-scoped and relative to `path`: `*` and `?` stay inside one name, `**`
  crosses directories, a pattern with `/` matches the root-relative path at any depth,
  and a leading `/` is rejected. `ls` still lists names with `/` for directories and
  `find` still returns absolute paths, but a symlinked directory is now reported as a
  `link` entry without the `/` suffix, and raw filename bytes are shown as escapes so
  a listing can never break the JSON/event boundary; the output budget is charged on
  that escaped text, so the emitted listing stays inside the advertised limit. Invalid
  parameters (negative
  depth, zero/negative cap, unknown `sort`/`type`) fail validation instead of
  disabling a limit, and an over-limit request is clamped to the hard maximum with
  the clamp reported. Both tools stay
  `parallel_safe` and inside the `readonly`/`explore` ceilings, and the shared
  prompt guidance plus the generated tool reference now tell the model to use
  them instead of the shell equivalents.

- **Prompt cache prefix stability (#93).** Creating, updating, or clearing the
  `plan` no longer changes the stable Codex developer prefix. Codex Responses
  receives the active plan and current date through top-level `instructions`
  on GPT-6.2+ (appended after `input`, outside the cached prefix); earlier
  Codex models receive a later developer message. No synthetic user turn is
  added, native replay retains the same runtime context, and image attachments
  remain associated with the actual user turn. Other providers retain the
  legacy system-prompt placement. The explicit
  `prompt_cache_breakpoint` remains attached to the stable `developer` content
  block. Plan persistence and restore behavior are unchanged.

- **Task DAG #90 — distinguish tasks blocked by interrupted predecessors.**
  Derived state now reports \`blocked_by_interrupted\` separately from
  \`blocked_by_failure\`, propagates the interrupted root cause through
  success-dependent chains, and includes a \`blockedByInterrupted\` count plus
  bounded \`blockedByInterruptedTasks\` diagnostics in model-visible status.
  \`completed\` and \`failed\` dependency conditions retain their terminal-state
  semantics, so cleanup/after-completion branches can still run.

- **Task DAG #89 — non-blocking graph creation.** \`task_graph_create(execute=true)\`
  now hands the persisted DAG to the per-session \`TaskGraphExecutionManager\`
  and returns its graph id and scheduling state instead of awaiting every
  child attempt. The manager uses a detached `AgentSession` view with its own
  `RunContext`, while sharing the session-wide child-admission and provider
  cooldown registries. The Main Agent can continue coordinating and inspect progress
  through \`task_graph_status\`; the existing manager/run lifecycle remains the
  sole owner of execution.

- **Task DAG #92 — classify provider rate limits and retain safe evidence.**
  Provider failures carrying HTTP 429/rate-limit evidence are now treated as
  transient, receive an explicit \`retryAfterSec\` (provider delay or bounded
  default cooldown), and participate in the existing retry/cooldown path.
  Provider diagnostics retain a larger bounded message so status evidence is
  not truncated away, while free-text account identifiers are redacted before
  persistence and model-visible output.

- **Task DAG #91 — preserve external-effect evidence on failed provider attempts.**
  A failed child result with any captured `externalEffects` now has
  `external_state=unknown`, even when the error class would otherwise imply
  a pre-execution provider failure. The attempt remains visible to
  `task_graph_resolve` and cannot be retried until its external effects are
  explicitly reconciled. Provider failures before any effect is captured keep
  their existing classification.

- **Managed background processes instead of a blanket prohibition (Issue #100,
  2026-12-28).** `RESOURCE CONTROL` used to say `No background daemons or
  infinite loops`, which discouraged an agent from starting the very server, test
  server, local database, or file watcher its task required - while the shared
  preset protocol repeated the same ban. The prohibition is replaced by a
  managed-process policy that is injected verbatim into both shared prompt
  locations from one constant, `_MANAGED_PROCESS_POLICY_LINES` in
  `one/resources/resource_loader.py` through the new `_apply_prompt_placeholders`,
  so a replacement preset role cannot inherit a rule the default prompt does not
  have. Task-required long-running services are allowed; detached launches and
  unbounded waits are still prohibited, and readiness is polled with a deadline.
  The shipped
  `coder-junior`, `coder-senior`, and `implementer` presets carry the same policy
  instead of the old blanket line.
  Prompt wording alone was not sufficient: the audit showed that `sleep 5 & echo
  started` blocked `bash` until the timeout because the backgrounded child kept
  the output pipe open, and the timeout's process-group kill then destroyed that
  child, so the agent could not run a service at all and got a bare
  `Command timed out` back. `bash` now has a tracked background mode,
  `background: true`: the command starts in its own process session with stdout
  and stderr redirected into a per-launch log file, and the result reports
  `processId`, `pid`, `pgid`, `logPath`, a `running`/`exited` startup status
  decided by a short probe (a service that dies instantly is reported as a
  failure with its log tail), and the stop path. Readiness is inspected with
  ordinary tools - `kill -0 -<pgid>` for the group, or `read` on the reported log
  path.
  `one/core/background_processes.py` adds `BackgroundProcessRegistry` and
  `ManagedProcess`: session-scoped, created lazily so a session that never
  launches anything never creates the log directory, holding at most 16 groups and
  evicting only its own old exited records. Termination is `SIGTERM` to the
  process group, a 2 s grace window, then `SIGKILL`, and it targets exactly the
  groups the registry started. Liveness and escalation are group decisions rather
  than leader decisions: a command such as `sleep 60 & exit 0` stays a running
  tracked process while a child it started is inside the group, and a member that
  traps `SIGTERM` is escalated to `SIGKILL` instead of being reported as stopped.
  Every path that cancels a launch - the tool timeout, a session abort, or a
  cancellation during the startup probe - stops the group the launch already
  started. `AgentSession.abort()` and `AgentSession.dispose()` share that cleanup
  (`dispose` closes the registry, `abort` leaves the session usable), covering the
  session boundary (close, switch, TUI/CLI exit, RPC teardown, subagent
  teardown) behind a shielded 5 s window, and a process-exit net covers anything
  still running if that window is cut short. The launch result and the
  documentation give the group stop command `kill -TERM -<pgid>` and warn that a
  plain `kill <pid>` reaches only the leader. `background: true` without a registry
  is refused rather than silently detached, the tracked limit reports an
  actionable error instead of dropping a process, and a foreground timeout on a
  command containing a bare `&` now explains that the pipe wait killed the group
  and points at the tracked path. Capability policy is unchanged: a preset that
  does not allow `bash` cannot reach the background launch either.
  Tests: new `tests/test_background_processes.py` (33 tests, added to the `tools`
  suite and to the change selector) starts real processes and asserts that a
  foreground timeout, a cancellation, a registry termination, a session abort, and
  a session dispose each remove the whole group the agent started - children
  included - while an unrelated process group it did not start survives; plus
  launch status, log
  capture, immediate-failure reporting, refusal without a registry, the tracked
  limit, log-directory placement for transient versus persistent sessions, the
  readonly-policy block, a leader that exits first while its group stays alive, a
  `SIGTERM`-ignoring group member, a launch cancelled during the startup probe,
  the advertised group stop command as an executed command, and prompt regression
  tests that pin the identical policy
  block in both prompt locations and the advertised `bash` schema against the
  dispatched arguments. The three existing prompt assertions that pinned the old
  `bash` schema line were updated. Two budget-edge fixtures were given slack
  rather than weakened assertions: the two skill-invocation tests in
  `tests/test_skills.py` now run on a model with normal context headroom (gpt-4's
  8192 window sat exactly on the sendability edge of the default prompt) and the
  L5 truncation-planner test in `tests/test_compaction.py` uses a 9000 window that
  still forces tail truncation. Verification: see the PR evidence note.

- **Bounded parallel execution for concurrency-safe native tool batches (Issue #98,
  2026-12-28).** Independent reads that one model response asks for no longer pay the
  sum of their latencies. Every built-in tool now declares an execution policy in
  `one/tools/index.py`: `parallel_safe` (the audited read-only allowlist `read`,
  `read_image`, `grep`, `find`, `ls`, `evidence_read`), `serial` (the default, which
  keeps `bash`, `write`, `edit`, `apply_patch`, `web_connect`, the orchestration
  tools, and every MCP or extension tool with no declaration), and `control`
  (`finish`, `ask_user`, `request_parent_input`). A batch is dispatched concurrently
  only when **every** call in it is `parallel_safe`; one mutating or undeclared call
  keeps the whole batch sequential in call order, so a mixed batch never reorders
  side effects. `tools.maxParallelCalls` (default 4, minimum 1, and `1` reproduces
  the previous sequential dispatch) is a semaphore bound, not a request for that many
  calls. The batch protocol is unchanged: one assistant turn, exactly one `toolResult`
  per accepted call, the original `toolCallId` correlation, and results committed in
  the provider's call order even when they finish in a different order. A failing call
  produces its own error result and does not discard successful independent siblings.
  Abort, timeout, approval, tool-policy and budget checks stay per call: a call queued
  behind the semaphore is recorded as a cancelled result rather than starting after a
  boundary, in-flight read-only calls are drained, and unfinished tasks are cancelled
  and joined before the batch is committed. `tool_call_start` events still arrive in
  call order but no longer strictly alternate with `tool_call_end` inside a concurrent
  batch, so the two existing abort/budget pairing tests now pin
  `maxParallelCalls: 1`; `tests/test_parallel_tool_execution.py` covers the concurrent
  contract (25 tests) with barrier-synchronized threads and explicit event rendezvous
  instead of timing assertions: a boundary test waits until a call has really started
  before it requests the abort or exhausts the budget, so it never pins which call wins
  a scheduling race (the first draft of that assertion failed on the CI Python 3.13
  runner and was replaced by the data dependency).
  Review follow-ups on the same issue: a batch also stays sequential when its event
  consumer cannot render interleaved `tool_call_start` events - the default TUI
  transcript keeps a single active tool block, so `TuiRuntimeHost` declares the
  session incapable of concurrent batches (`AgentSession.set_tool_batch_concurrency_supported`)
  while the transcript journal (`tui.transcriptJournal: true`), headless, print, JSON and
  RPC keep them - and when a user-installed `tool.execute.before`/`tool.execute.after`
  extension hook wraps execution, because only the tool function is audited for
  concurrency (an extension runtime that cannot answer the question is treated as
  having hooks). Distinct provider call ids that collide after the 128-character id
  truncation are now rejected (`tool_call_parse_failed`, reason
  `colliding_native_tool_call_ids`) instead of sharing one correlation id, and the
  native-batch control check reads `CONTROL_TOOL_NAMES` instead of a hardcoded pair, so
  `request_parent_input` is enforced like `finish` and `ask_user`.
  The new [tool execution](website/src/content/docs/library/tool-execution.md) page
  separates native batching, parallel tool execution and Task DAG/subagent
  concurrency, and the generated `reference/tools.md` prints each tool's declared
  policy. Verification on 2026-12-28: the full ONE suite `4661 passed, 2 skipped in
  717.14 s` (baseline before this issue: `4634 passed, 2 skipped in 716.72 s`; 27 more
  tests, nothing removed), FONE `546 passed, 14 deselected in 28.44 s`, `fone-rpc`
  `165 passed in 4.35 s`, `.venv/bin/ruff check .` and `git diff --check` clean, and the
  regenerated TUI snapshots show only the sidebar version line. The Astro portal build and
  `npm run check:links` require Node.js 22.23.4+ and were not run on this host (Node 20);
  the docs CI runs them.

- **Two-stage test validation and slow-tier audit (Issue #101, 2026-12-27).** The
  contributor rules no longer contradict each other: `AGENTS.md`,
  `services/fone/AGENTS.md`, `CONTRIBUTING.md` and
  `website/src/content/docs/maintainers/test_strategy.md` now say the same thing —
  stage 1 is change-related validation while editing (`scripts/test-changed.sh`, a
  focused test, or one component suite), stage 2 is the full gate run once before a PR
  is opened or marked ready, and CI keeps the full Linux/Python 3.12 suite as the
  pre-merge gate. `scripts/test_changed.py` prints a `stage 1` line so a fast local run
  cannot be read as the gate. `scripts/test.sh` gained a `slow` tier (`-m slow`), states
  that `quick` is a smoke baseline only, and the six test modules that no suite named
  are now named: every module belongs to a suite unless the whole module is `slow`-marked,
  which `tests/test_test_suites.py` enforces along with the marker rules (a `smoke`
  module stays offline and subprocess-free) and the docs that describe them. Recorded
  baselines: ONE went from `4622 passed, 2 skipped in 1033.69 s` to
  `4634 passed, 2 skipped in 716.72 s` (31 % faster, ten more tests, nothing removed);
  FONE `546 passed, 14 deselected in 29–38 s` and `fone-rpc` `165 passed in 5.72 s`.
  Measured optimizations, with unchanged assertions: the catalog
  output-limit test builds one agent instead of 676 (33.5 s → 5.5 s), `tests/test_agent_tool_parsing.py`
  no longer lets its scripted fake provider run dry into three auto-retry backoffs
  (~141 s → 3.5 s), and the CLI subprocess tests share one `_cli_env()` helper that
  disables retry backoff in the scratch settings (~62 s → ~14 s). Deliberately expensive
  tests are now marked `slow`: the packaging wheel build, the two provider-deadline
  regression tests, the steering provider-deadline test, and the sustained 80-tool TUI
  workload. No test was deleted and no assertion was weakened.

- **TUI favorite models (Issue #99, 2026-12-27).** Favorites are now a first-class
  model-picker and sidebar feature. `favoriteModels` is a new global
  `settings.json` list of sorted, de-duplicated `provider/model` identities (cap 24,
  actionable error when exceeded, malformed stored values are dropped rather than
  raised) and it is independent of `defaultModel`: marking, unmarking, or clicking a
  favorite never writes the startup model. The picker keeps its old contract —
  Enter is session-only, `Ctrl+S` also saves the default, Esc/Ctrl+K close, errors
  leave it open — and gains a `Favorite` toggle (Space when focused, `Ctrl+F`
  anywhere in the picker), a `Favorites only` toggle, `★` row markers, and a
  searchable `provider/model` list. Both toggles are drawn like the picker's own
  buttons — same round border, same height, no `▐X▌` checkbox glyph — and sit in the
  same row as the controls next to them (`Favorite` between the Session/Default and
  Cancel buttons, `Favorites only` after the search field and provider filter); their
  on/off state shows in the border and label color instead of a glyph, so neither one
  renders as an unlabeled box or a stray `X`. Marking a favorite is a settings change, not a
  model change, so `Ctrl+F` keeps working while a response is streaming; only the
  sidebar row's model switch is refused while streaming, with an actionable
  message. A favorite whose provider currently serves nothing keeps a row marked
  `★ ⚠` so it can be unmarked, and selecting it explains that it is unavailable
  instead of changing the session. The detailed sidebar is now one framed column
  with a clickable `Favorites` section inside the existing width — its own
  section header like `Info`/`MCP`, not a bare separator line — with plain
  `provider/model` rows (no repeated `★`; the header names the section) carrying
  `●` on the current model, unavailable favorites dimmed and
  non-clickable, an empty state that says `none — mark one with Ctrl+K`,
  no focus/Tab-order change, and no nested border. Detached TUI sessions read the
  favorites only from the runtime sidebar DTO (`favoriteModels`,
  `favoriteModelsTruncated`) and mutate them only through the audited
  `ui`/`set_model_favorite` operation, which replies with the normal snapshot and
  never reuses the model-change message. The sidebar `Keys` block was removed:
  the command-center **Keyboard shortcuts** entry (`Ctrl+P`) renders the same
  list the sidebar used to print, and the freed vertical space belongs to the
  Favorites panel.

- **Task DAG Issue #87 follow-up (2026-12-26).** The model-visible
  `task_graph_status` text now includes bounded `blockedByFailureTasks` and
  `blockedByConditionTasks` rows, including `predecessorTaskId` and
  `rootCauseTaskId`; at most eight rows per class are included and the size
  ladder sheds these details before it drops aggregate metrics, marking
  `blockedTaskDetailsOmittedForSize` when needed. `task_graph_replan` now treats
  `dependencies` as additive: an identical persisted edge declaration is
  idempotent, while a different condition for the same `(taskId, dependsOn)`
  pair is rejected without persisting a new revision. A condition change is an
  explicit two-step replan (clear the predecessor set, then add the desired
  edge set), still protected by D-002 attempt history.

- **Task DAG live-test follow-up (2026-12-26).** A real 7-node DAG run (and the
  error/replan/concurrency probes around it) turned into a set of additive fixes:
  a `maxConcurrent` above the session child limit is now explicit - `maxConcurrent`
  stays a per-graph ceiling clamped at dispatch, and `task_graph_create` /
  `task_graph_replan` answer with `capacity: {requestedMaxConcurrent,
  effectiveMaxConcurrent, note, reloadContract}` only when the request
  was clamped, so a stored `max_concurrent` in the session sidecar cannot be read as
  the number of children that ran; a preflight validation error names the entry the
  caller sent (`addTasks[0] (id)` / `updateTasks[i] (id)` instead of an index in the
  merged graph, e.g. `tasks[3]` for a one-element `addTasks`); diagnostics gained the
  mirror of T105 in two classes - `completedAttemptsWithoutArtifacts` / `...Count` /
  `...Hint` for any `completed` attempt that captured no artifact, reported
  independently of `externalEffects` with its own `artifactCount: 0`, `effectCount`
  and a bounded `effectTools` sample, and the stricter
  `completedAttemptsWithoutCapturedEffects` / `...Count` / `...Hint` when nothing was
  observable at all - while the status digest row states both counts for a completed
  attempt (`artifactCount: 0`, `effectCount: 0`) plus `noCapturedArtifacts: true`
  (`noCapturedEffects: true` when nothing happened either); the `resultSummary` of
  such an attempt is the child's own unverified prose and nothing here changes a
  status, a retry disposition, `attemptsUsed` or an outcome; an oversized
  `task_graph_create` / `task_graph_replan` text reply is now shortened before
  serialization instead of being sliced, so it is always parseable JSON that keeps
  `ok`, `graphId`, `revision`, `outcome`, `finished`, `capacity` and `error`/
  `errorType` and names whatever it dropped in `fieldsOmitted`; provider error text
  stored in attempt, task and child records also
  redacts echoed account identifiers (`user_id`, `account_id`,
  `organization_id`, `request_id`, `trace_id`, `user_…`/`org_…` ids) in addition to
  keys and tokens. Two consistency gaps found while checking the report landed too:
  the attempt budget is now validated on every `TaskNode` assignment (a mutation
  such as `node.max_attempts = 9` no longer reaches a graph or the session sidecar
  with a value `task_graph_create` rejects), and `reportVerified` is documented and
  commented as reserved - the runtime never computes it, so `null` means no
  verification performed, never "failed"; the docs also state that a child's
  reported numbers are unverified and that a measurement task must name its method
  and its limits.
- **Task DAG quickcheck follow-up (2026-12-26).** `task_graph_replan.updateTasks`
  now accepts `dependsOn` for a pending task without attempt history, which the
  tool schema already advertised: the given ids replace that task's own
  predecessors - its incoming `taskId -> dependsOn` edges, while the edges of
  tasks that depend on it stay untouched - through the same unknown-reference,
  duplicate-pair, self-dependency and cycle validation as the `dependencies`
  argument; an empty list clears them, and a task with recorded attempts still
  fails with the D-002 history-protection message instead of
  `has unsupported fields: dependsOn`. `updateTasks` carries one entry per task
  id: a repeated entry now fails with `duplicate update_tasks entry for task
  <id>`, matching the existing duplicate task id and duplicate edge rules.

- **Task DAG repair plan (T100–T122, 2026-12-25)** — the 8-phase repair of the
  real-DAG test findings and the review follow-ups, additive and user-visible:
  - **`task_graph_resolve` / RPC `resolve_task` (T113).** Durable, auditable
    resolution of an `external_state=unknown` attempt with the closed set
    `confirmed_no_effects` | `effects_verified` | `compensated` |
    `still_unknown`, bound to `graphId`/`taskId`/`attemptId` with author,
    evidence and runtime timestamp in `task_resolutions`; it never dispatches
    and never consumes `maxAttempts`. `still_unknown` keeps the task blocked.
  - **`finished` is separate from `outcome` (T114).** Additive graph `outcome`
    (`success` | `partial` | `failed` | `blocked` | `in_progress`) shared by
    metrics, status, RPC and TUI; a blocked graph can be `finished: true` with
    `outcome: blocked`, never `success`. Changing `dependsOn` is rejected for a
    task with attempt history and allowed for a task without attempts.
  - **Replan `execute` contract (T115/T110).** `task_graph_replan` accepts
    `execute`; when omitted it inherits the graph mode, so a graph created with
    `execute: false` is not dispatched by replan unless `execute: true` is
    passed explicitly. `scheduled`, `dispatched`, `readyCount`, `finished`,
    `executionState` and `reason` keep their separate meanings.
  - **Effect-evidence retry classification (T116).** The runtime records
    effecting tools started per attempt (`externalEffects`); an
    `IncompleteExecution` or timeout with no started effect is `retryable`,
    while a started effect keeps `unknown_external_state` (no auto-retry). The
    effect registry is persisted per attempt (sidecar schema v8).
  - **`task_graph_resume` and `task_dispatch_attempt_started` (T117/T118).**
    Main Agent resume uses the same idempotent `resumeId` service as RPC/TUI;
    `task_resumed` marks acceptance and the new
    `task_dispatch_attempt_started` event (`graphId`, `taskId`, `attemptId`,
    `resumeId`) is emitted only when a new attempt actually starts.
  - **Model provenance (T120).** Every attempt records `requestedModel`,
    `effectiveModel` and `modelSource` (`task` | `preset` |
    `session_default`); omitting `model` on a task still inherits the session
    model. Persisted in sidecar schema v9.
  - **Session-wide concurrency (T121).** `subagents.maxConcurrent` is one
    session-wide limit shared by every Task DAG run; a graph may set a lower
    `maxConcurrent` on `task_graph_create`/`task_graph_replan` (persisted,
    schema v10). Limits are frozen per run (configuration changes apply from
    the next run), and `capacity` diagnostics expose `graphMaxConcurrent`,
    `activeChildren` and `effectiveGraphMaxConcurrent`.
  - **Worktree isolation (T119).** Opt-in `worktree: true` creates a detached
    git worktree per graph from the recorded `baseCommit`, persists
    `worktreePath`/`worktreeId` and the bounded dirty start state (schema v11),
    and runs that graph's children with the worktree as cwd.
  - **Partial results and side effects (T105/T111).** Files left by an
    incomplete or failed attempt stay visible and bound to `attemptId`
    (`attemptsWithSideEffects`, `failedAttemptsWithSideEffects`,
    `partialArtifactCount`, `sideEffectsHint`, status digest `sideEffects`),
    are never shown as confirmed success and never change `attemptsUsed`.
    Subagent instructions make `finish()` (or `request_parent_input`) the
    required end.
  - **Provider rate limits (T106).** A 429-type transient failure records a
    session-scoped per provider/model cooldown honouring `Retry-After` /
    "retry in Ns" (`retryAfterSec`, sidecar schema v12); other providers are
    not blocked and permanent errors never cool down.
  - **UTC timestamps (T107).** Attempt/artifact times use ISO 8601 UTC
    (`startedAtUtc`, `endedAtUtc`, `observedAtUtc`); subagent instructions
    require UTC timestamps and make runtime times authoritative.
  - **Replan preflight tests (T122).** `addTasks`/`updateTasks` use the same
    static preflight as `task_graph_create` (description, tools, presets,
    model, MCP) and the attempt-history dependency guard is covered.
  - **Code-review corrections (PR #78 review).** `effects_verified` now closes
    the task as a verified success (resume refused); `compensated` and
    `effects_verified` require non-empty evidence; `confirmed_no_effects`
    still allows an explicit resume. Worktree isolation always creates its
    directory outside the main tree and git dir; a dirty start tree or a
    failing `git status` aborts creation, and the graph plus all tasks are
    validated before a worktree is created (no orphan on validation or save
    failure). Direct Main Agent `spawn_subagent` children share the
    session-wide `subagents.maxConcurrent` admission counter with Task DAG
    attempts and wait for a free slot instead of failing or consuming retry
    budget; nested subagent spawns keep the RunContext tree limit.
    `externalEffects` is always an explicit list (started/completed/failed
    records; missing evidence is unknown and never retried), and a graph
    deadline preserves each attempt's real effect state.

- **Task DAG live-test fixes (2026-12-24)** — found by the real 7-node DAG run on
  `openrouter/openrouter/free`:
  - **`task_graph_status` no longer drops tasks in the model-visible text.** The
    bounded text now keeps the page metadata, task rows (with an attempt
    digest) and states; `truncated`/`hasMore` mean "more pages", while a size
    cap is reported separately as `textTruncated`. Ahead of the cap, detail is
    shed in a fixed order and an extreme graph shrinks the task list with
    `tasksOmitted`/`firstOmittedTaskId` instead of returning a header-only
    payload.
  - **`task_graph_replan` text carries the execution contract.** The text
    content now includes `scheduled`, `dispatched`, `readyCount`, `finished`,
    `executionState` and `reason` (previously only in the structured fields).
  - **`rootCauseTaskId` in block diagnostics.** `blockedByFailureTasks` follows a
    blocked chain to the task that actually failed/terminated (e.g.
    `verify -> report -> bench`), alongside the direct `predecessorTaskId`.

- **Task DAG quality wave (L2–L6, D1–D3)** — second review follow-up on the
  Task DAG work, additive and user-visible:
  - **Verifiable artifact manifest (T085).** `ArtifactRef` now carries
    `sha256`, `mtime`, `observedAt`, `taskId` and `attemptId`; the runtime
    observes files written/edited by a child from the filesystem and attaches
    them to the subagent payload. Older attempts keep their own manifest.
    Store schema v3 persists the fields.
  - **Runtime attempt timestamps (T086).** Attempt start/end in graph pages
    come from runtime `TaskAttempt` fields (`startedAtUtc`/`endedAtUtc`), never
    from child text.
  - **Structured report validation (T087).** `finish` accepts an optional
    structured `report`; `validate_task_report()` checks counters against list
    lengths structurally (no code evaluation). `TaskResult`/`TaskAttempt`
    persist `reportStatus`/`reportErrors` and never present an unverified
    child text as a fact.
  - **Fan-in evidence (T088).** Fan-in prompt context labels predecessor
    summaries `UNVERIFIED` and lists artifact refs with sha256/size/attempt;
    `graph_diagnostics` flags fan-in report tasks without a dedicated verify
    ancestor (`unverifiedReports`).
  - **Task spec preflight (T090).** `validate_task_spec()` runs before any
    `task_graph_create`/`task_graph_replan` write: non-empty `description`
    (the child prompt, closing the empty-description gap), active + policy
    tools, existing preset without sandboxes, known MCP servers inside the
    parent ceiling and a valid `provider/model`. Dynamic checks stay at
    dispatch. A bad plan no longer persists a revision that can only fail later.
  - **One `dependsOn` contract (T091).** Both `tasks[].dependsOn` and
    `dependencies[].dependsOn` accept a task id or a list of ids, normalized by
    one helper (`dependency_edges`) into one edge per id for create, replan,
    RPC and TUI; malformed values produce an explicit message.
  - **`maxConcurrent` contract and diagnostics (T092).** Changing
    `subagents.maxConcurrent` from another process applies from the next
    session or run (never reloads an active session/run) and lowering it never
    cancels running children. `get_task_graph` reports a `capacity` object
    (`configuredMaxConcurrent`, `runMaxActiveSubagents`,
    `effectiveMaxConcurrent`, `configurationReloadedAt`,
    `settingsFileChangedAfterLoad`, `reloadContract`).
  - **Explicit retry disposition (T093, T094).** Retry is no longer inferred
    from `external_state`: `classify_retry_disposition()` yields `retryable`,
    `permanent`, `unknown_external_state` or `not_applicable`, persisted on
    every attempt (schema v4). A clean `finish(goal_success=false)` is now
    `external_state=known` and retryable, a permanent
    `SubagentProviderUnavailable` fails fast, and transient provider errors are
    retryable under `maxAttempts` with `retryBackoffSec`. `subagents_disabled`
    and a new `RunCapacityExceeded` admission refusal never consume a retry;
    the executor pauses briefly on a full `RunContext` capacity instead of
    failing the task. Task rows/apply_result report `attemptsUsed`,
    `attemptsRemaining`, `maxAttempts` and `retryDisposition`.
  - **Shared `finished` and block diagnostics (T095).** `graph_is_finished()`
    is the single definition shared by the scheduler, metrics, RPC and TUI
    (now including `blocked_by_condition`). `graph_diagnostics()` exposes
    `blockedByFailureTasks`/`blockedByConditionTasks` with reason, predecessor
    and condition, keeping the counts and the legacy `blocked` list.
  - **Status pagination (T096).** `graph_page()` adds `truncated`, `hasMore`,
    `dependenciesTruncated` and `totalDependencies`; `task_graph_status`
    returns them at top level plus a `pageInstruction` and prefixes the text
    content with the exact next `offset`. The TUI `/graph` summary notes more
    pages.
  - **`taskLeadTimeSeconds` (T097).** Metrics expose `taskLeadTimeSeconds`
    (task creation to first attempt start); `readyWaitSeconds` stays as a
    documented deprecated alias with the identical value.

- **Task DAG Phase 9 review fixes (P9-001…P9-005)** — pre-merge corrections to
  the Phase 9 work, no architectural change:
  - **Truthful resume (P9-001).** A finished run no longer hides a resume: the
    new session-scoped `TaskGraphExecutionManager` starts a fresh run for the
    persisted graph through the normal run lifecycle (same store, policy,
    capacity and events — no second scheduler). `resume_task` is now async and
    returns `accepted` / `scheduled` / `dispatched` separately; the legacy
    `willDispatch` mirrors actual scheduling. `accepted: true` no longer implies
    that the task runs, and with `SubagentPolicy` OFF the resume is accepted with
    `scheduled`/`dispatched` false and `reason: subagents_disabled`.
  - **Deterministic derived states (P9-002).** `derived_states()` is a monotone
    fixpoint over the dependency graph: the result no longer depends on the order
    of `graph.tasks`/`graph.dependencies`, `completed`/`failed` conditions over a
    permanently blocked predecessor become `blocked_by_condition` instead of
    deadlocking the executor, and `success` dependents still inherit
    `blocked_by_failure`.
  - **Atomic resume (P9-003).** New `TaskGraphStore.resume_and_save()` commits
    the idempotency key and the resumed snapshot in one `BEGIN IMMEDIATE`
    transaction; a crash can no longer leave a `resumeId` without a resumed
    graph, and a retry with the same key finishes the operation.
  - **SSE replay/live race and durable sequence (P9-004).** The FONE SSE stream
    registers its subscriber before reading history and deduplicates by the
    job's durable sequence, so an event recorded during the initial replay is
    delivered exactly once.
  - **Explicit SSE retention semantics (P9-005, variant A).** `job_events`
    persistence no longer stops counting events after truncation (durations and
    sequence stay monotonic, and the truncation limit is now actually applied by
    the SQLite store). The stream starts with an `event: stream_meta` frame
    carrying `historyTruncated`, `persistedEvents`, `earliestSeq`/`latestSeq` and
    `replayUnavailable`, and documents that `Last-Event-ID` replays only the
    persisted range. FONE `TaskResumeResponse` gains additive `scheduled` /
    `dispatched` fields. See `website/src/content/docs/library/task-graph.md`
    and `website/src/content/docs/guides/automation-rpc.md`.

- **Task DAG Phase 9 — round 2 (R9-001…R9-007, L1)** — second review pass on the
  Phase 9 commit, again without architectural change:
  - **Dispatch correlation (R9-001).** `TaskGraphExecutionManager` tracks one
    expectation per `(graph_id, task_id, resume_id)` with the attempt baseline
    taken before the resume. `dispatched: true` only appears when a *new*
    attempt for the resumed task exists: dispatching another task, a run that
    ends without dispatch and a live executor that merely exists no longer
    count. The live-executor path observes the same signal instead of assuming
    `dispatched = target_live`.
  - **Fail-closed policy read.** If `SubagentPolicy` cannot be read, a resume
    reports `scheduled: false`, `dispatched: false` with
    `reason: policy_read_error` instead of silently allowing dispatch.
  - **Atomic ledger on every path (R9-002).** `resume_and_save()` (one SQLite
    transaction for the idempotency key and the snapshot) is now used for every
    `resumeId`, including resumes observed by a live executor.
  - **Multi-blocker determinism (R9-003).** `derived_states()` computes the
    failure-blocked and condition-blocked sets independently to a fixpoint and
    then classifies with a documented precedence (`blocked_by_failure` wins),
    so graphs with several independent blockers no longer depend on task order.
  - **SSE (R9-004/005/006).** `stream_meta` is produced by the stream itself
    after the subscription (never before it); the transcript byte limit is
    recomputed from UTF-8 byte length after a store restart; a failed
    `append_events` is signalled (`persistenceGap`, `persistedThroughSeq`,
    `latestProducedSeq`, `persistenceFailures`) and triggers a fresh
    `stream_meta` frame instead of disappearing.
  - **Replan executes work (L1).** `task_graph_replan` delegates to the session
    execution manager: a running graph adopts the new revision in place, an
    idle graph starts a run only when `ready` work exists, and `execute: false`
    persists without executing. The response adds `readyCount`,
    `executionState` (`running`/`idle_with_ready_tasks`/`waiting_dependencies`/
    `finished`), `scheduled` and `dispatched`. `TaskGraphStore` refuses to
    overwrite a newer revision with a stale snapshot, so an in-flight executor
    cannot erase a replan.
  - One executor per `graph_id`: a second start reuses the live run, and
    `_run_task_graph` no longer replaces an active executor reference.
  - Version `0.1.182` stays the single source; the portal version references
    were corrected. See `library/task-graph.md` and
    `guides/automation-rpc.md`.

### Added

- **Subagent policy, autonomy and parent-input mediation (Task DAG Phase 8)** —
  one central `SubagentPolicy` (`one/core/subagent_policy.py`, owned per
  session) now guards admission for both the Task DAG scheduler and
  `spawn_subagent` with the effective rule
  `process_capability_enabled AND settings_enabled AND run_enabled` (the existing `subagents.enabled` session setting; no separate durable global policy axis). `--no-subagents`
  is a hard ceiling; the snapshot exposes `source` (`process_capability`,
  `settings`, `run`, `enabled`) and a typed `subagents_disabled` result replaces
  the generic spawn error. OFF never cancels running children, fails tasks, or
  retries because of the toggle: ready DAG tasks stay pending and resume after
  ON without duplicate attempts (`task_dispatch_paused` /
  `task_dispatch_resumed`). Children are forced autonomous at runtime and
  cannot call `ask_user` (direct calls fail with `AskUserUnavailableInSubagent`);
  their `tools.approval` remains inherited and independent. A new internal
  `request_parent_input` tool and persisted session records mediate missing
  context up the parent chain to the Main Agent, with correlated
  `requestId`/`taskId`/`attemptId`, idempotent answers, additive
  `parent_input_requested`/`parent_input_resolved`/`parent_input_cancelled`
  events, optional non-blocking requests, and a waiting DAG attempt state
  (`WAITING_FOR_PARENT_INPUT` / derived `blocked_waiting_input`) that resumes
  the same attempt without a new `attempt_id`. Only the Main Agent can use
  `ask_user`, and only when its own autonomy allows it; otherwise it adopts an
  explicit safe recommendation or records `blocked`. A parent-input wait is
  not treated as child idleness. Approval requests keep their origin and carry
  `sessionId`/`taskId`/`attemptId`/`graphId`/`runNodeId` attribution. New RPC
  commands `get_subagent_policy`, `set_subagent_policy` (global/run),
  `get_pending_parent_inputs`, and `answer_parent_input`; RPC and TUI expose
  policy source, pending parent inputs, and mediation/approval source labels
  without opening a separate conversation channel per child. FONE adds
  policy/parent-input/approval REST endpoints backed only by those optional RPC
  commands (no local policy or queue) with controlled `feature_unavailable`
  for older ONE builds. The TUI transcript distinguishes context questions
  (`[Mediation]` with task/attempt/graph/run-node/agent source, reason and
  recommendation), approvals (`PENDING TOOL APPROVAL` overlay with `Agent:` and
  `Source:`), and ordinary child results; `/parent-inputs` lists open requests,
  `[Policy]`/`[Graph]` lines report admission changes and dispatch pauses, the
  sidebar exposes the age of the oldest pending parent input, and `/graph`
  reports `waiting for parent input` and `dispatch paused`.
  See `website/src/content/docs/handbook/cooperation-and-safety.md`.

- **Task DAG orchestration (durable plan with task-to-task dependencies)** — a
  new additive layer beside `RunContext`: `TaskGraph`/`TaskNode`/`TaskDependency`/
  `TaskAttempt`/`ArtifactRef`/`TaskResult` models (`one/core/task_graph.py`),
  a deterministic DAG validator with controlled replan rules
  (`task_graph_validator.py`), a pure `GraphScheduler`
  (`task_graph_scheduler.py`), an event-driven `TaskGraphExecutor`
  (`task_graph_executor.py`) with immediate ready-task dispatch, explicit
  limited retries (new `attempt_id` per retry; `external_state=unknown` is never
  auto-retried) and a transactional SQLite sidecar `<session>.jsonl.tasks`
  (`task_graph_store.py`, schema versions and restart recovery that marks
  running attempts `interrupted`). `TaskDispatcher` extracts the shared
  subagent construction from `AgentSession` so `spawn_subagent` and the DAG
  use one lifecycle and existing `RunContext` limits/policies; a task attempt
  maps to `run_node_id` + `session_id` without adding task edges to
  `RunContext`. Additive `task_ready`/`task_started`/`task_progress`/
  `task_completed`/`task_failed`/`task_blocked`/`task_interrupted` events
  carry `graphId`, `revision`, `taskId`, `attemptId` and bounded redacted
  summaries/artifacts only. Main Agent tools `task_graph_create`,
  `task_graph_status`, `task_graph_replan` (subagents cannot mutate a graph);
  RPC commands `run_history_page`, `get_task_graph`, `get_task_graph_page`,
  `cancel_task`; TUI `/graph [graphId]` view separated from the parent-child
  run tree with revision-aware pagination; additive graph metrics/diagnostics.
  FONE exposes the existing graph through read-only REST endpoints
  (`/v1/jobs/{job_id}/execution-tree`, `/v1/runs/{run_id}/execution-tree`,
  `/v1/jobs/{job_id}/task-graph`, `/v1/runs/{run_id}/task-graph`,
  `POST /v1/runs/{run_id}/tasks/{task_id}/cancel`), nullable `jobs.one_run_id`/
  `jobs.graph_id` migration (`004_job_run_refs.sql`) and optional graph
  capabilities; missing capabilities return controlled `feature_unavailable`.
  See `website/src/content/docs/library/task-graph.md`. Existing
  `spawn_subagent`, run tree and session behavior are unchanged.

- **`services/fone` is now part of this repository** as a separate package (HTTP/SSE
  service driving `one --mode rpc` as a child process). Its image installs `one-agent`
  from the same commit instead of PyPI, `ARG ONE_AGENT_VERSION` is a compatibility pin
  asserted at build time, and the service has its own versioning
  (`services/fone/fone/__init__.py`) reported by `/health`, while the ONE version and
  gate state are reported by `/metrics`. Maintainer commands: `scripts/test.sh fone`,
  `scripts/test.sh fone-rpc`, and path-based CI in `.github/workflows/fone.yml`.
  Portal entry: *The FONE service* (`library/fone-service`). No effect on the `one`
  CLI, its dependencies, or existing storage.

- **TUI transcript journal (opt-in) and long-session streaming fixes** — the TUI
  transcript now has a disk-backed display journal (`one/core/transcript_journal.py`,
  private SQLite sidecar, sanitized/allow-listed rows, bounded pages with cursors,
  never provider context) and a windowed renderer behind `tui.transcriptJournal`
  (default `false`). The runtime host mirrors streamed assistant/thinking/tool
  blocks into the journal and serves `transcript_page` pages; the TUI renders a
  bounded window, pages backward/forward on wheel/scroll, and falls back to the
  legacy renderer when the journal command is unavailable. This removes the
  per-frame full-buffer re-wrap of live blocks and the 500-line mutable list for
  journal mode.

- **`ask_user` decision form: three concrete options plus a written answer** —
  each question in a multi-question form now needs a model-authored `id`,
  exactly three distinct `options` (`{"id","label"}`), one `recommended_option`
  and a `recommendation_reason`. Up to 8 questions are accepted (5 preferred by
  the prompt). The runtime adds a fourth **Custom answer** choice with its own
  text field per question and one optional shared `additional_text`, and it
  rejects malformed forms (fewer/more than three options, duplicate ids or
  labels, a recommendation outside the option list, empty labels) instead of
  repairing them silently. The typed answer keeps `selected_option`,
  `selected_label`, `answer_text` and the original `recommended_option`.
  The TUI renders one radio group per question with the recommendation marked
  and pre-selected, a per-question custom input and a **Cancel** button that
  releases the form with the recommendations; the interactive CLI prints
  numbered options plus `c` for a custom answer; RPC and `one run --answer-file`
  exchange the same structure. `schemaVersion` is carried on the event and in
  every question snapshot. The legacy `{"question": "..."}` open question and
  the v1 `recommendation: "yes" | "no"` shortcut still work (v1 is adapted to
  two options); plain text for a multi-question form is rejected with a clear
  error rather than dropping answers.

- **Independent tool approval and agent autonomy** — the former `cooperation`
  switch is now two orthogonal controls. `tools.approval` gates the tools in
  `tools.approvalTools`; `agent.autonomous` controls whether `ask_user` is
  available and whether the model may pause for questions. Defaults keep the
  old behaviour for users who never opted in (`approval: false`,
  `autonomous: true`); configurations without the new key and with
  `tools.approval: true` are read as non-autonomous for compatibility, without
  rewriting the file. `--cooperation` remains a legacy alias for
  `--confirm-tools --no-autonomous`; new per-run flags `--confirm-tools` /
  `--no-confirm-tools` and `--autonomous` / `--no-autonomous` never persist.
  TUI `Ctrl+Z` toggles approval, `Ctrl+Y` toggles autonomy, `/approval` and
  `/autonomous` manage each axis, and `/cooperation` keeps the historical pair.
  Text/JSON rejects `--no-autonomous` and fails closed on gated tools; `one run`
  requires `--answer-file` for `--no-autonomous` and sends approval prompts to
  stderr under `--json`. RPC gains independent axis commands plus a correlated
  `tool_approval_request` / `approval_resolve` protocol that is separate from
  `answer_question`. Subagents inherit both axes.

- **Multi-question `ask_user` form** — `ask_user` accepts either the legacy
  single `question` or `questions[]` with 1–5 closed questions, each carrying a
  `recommendation` (`yes`/`no`) and `recommendation_reason`. The runtime assigns
  question IDs and adds a final free-text field; the TUI shows one form with
  pre-selected recommendations that the user may change before a single send.
  The interactive CLI asks each question with a `y/n` fallback and then a final
  text prompt. RPC returns `questions[]` and accepts a structured answer set;
  `one run --answer-file` writes a JSON question document and accepts either a
  legacy text answer or a structured `answers[]` + `additional_text` object.
  Answering a question never approves a tool call.

- **Progress handoff fixes (code review of the context-injection contract)** — a
  fork no longer appends a boundary entry to the session it forks from (the
  fork file is selected before any append, so the source handoff is never
  cleared); progress pruning is branch-scoped, so activity on one branch cannot
  delete another branch's state; prompts and `finish` write no `progress_state`
  entry when the feature was never used; input received while streaming keeps
  the current handoff and task id; compaction candidate accounting no longer
  counts the live handoff in requests that deliberately exclude it. Navigation
  cost also dropped: appending the handoff no longer deep-copies the whole
  request.

- **Progress handoff (`progress_summary`) and opt-in working context** — seven
  built-in tools (`read`, `grep`, `find`, `bash`, `edit`, `write`, `apply_patch`)
  accept an optional `progress_summary`: a short, factual, model-authored state
  note that is split from the operational arguments before approvals, extension
  hooks, execution, evidence and `toolResult.args` (file content of `write`
  still never enters the provider context). The newest handoff is stored as a
  `progress_state` session entry (`turnId`, `taskId`, `cleared`) and restored on
  resume; a fork inherits it only inside the same task, `/handoff` never
  transfers it. `finish` and a new user prompt clear the active state, while
  steering/follow-up in the same turn keeps it. The new `workingContext`
  settings block (default `enabled: false`) injects the handoff exactly once as
  a separate trailing user message — never inside tool-result data — and can
  keep only the last N complete tool call/result groups (`recentToolPairs`,
  default 5). Compaction and prewarm requests never carry it; `response`,
  `nudge` and `repair` do. Bad metadata no longer blocks a correct call: an
  unsupported tool, a non-string or an empty value is dropped with a
  content-free `progress_summary_rejected`, and an oversized value is truncated
  and reported with `progress_summary_truncated` (limit default 1000). Estimate,
  exact count, context gauge and compaction trigger now share one request
  builder, so the measured size matches what the provider receives. See
  [progress handoff](website/src/content/docs/library/progress-summary.md) and
  `scripts/bench_progress_summary.py`.

- **Generation sampling: `top_p` and `top_k`** — model defaults and capability
  are declared per model in `models.json` (`defaultTopP`, `defaultTopK`,
  `supportedParameters`); the effective values live on the session and are
  persisted as an additive `sampling_change` JSONL entry, so resume/fork keeps
  them even when a model default changes. `generation.defaultTopP` /
  `defaultTopK` in `settings.json` are an optional fallback. OpenAI-compatible
  endpoints receive `top_p` (and `top_k` only where the adapter opts in:
  llama.cpp, local Ollama, Strata, OpenRouter), Gemini uses
  `generationConfig.topP/topK`, and the native Ollama adapter uses
  `options.top_p/top_k`. Anthropic and Codex omit both with a
  `sampling_unsupported` warning; the GPT-6.2 family omits
  `temperature`/`top_p`/`top_k`. Presets accept `top_p`/`top_k`, RPC exposes
  `topP`/`topK` in `get_state` and accepts `set_sampling`, and the TUI Info
  panel shows the effective values. Compaction summaries never inherit
  sampling values.

- **Compaction soak + fault-injection harness** — `tests/test_compaction_soak.py`
  drives scaled synthetic history (30% tool results) through the compaction
  ladder and asserts INV-P/S/D/B/L/A/R after each turn, with fault injection for
  timeout/HTTP 500/auth/ENOSPC/restart/branch/oversized payloads. The full-size
  run is gated behind `ONE_SOAK_FULL=1`; the default is CI-fast. An offline
  report runner (`scripts/soak_compaction.py`) prints bounded aggregate metrics
  (request sizes, p50/p95 preflight, bytes on disk, cache requests, tier) with
  no prompts or paths.

- **Models manager (Ctrl+P → Models)** — a dedicated TUI screen to add, edit,
  delete, and set a default model across builtin and `models.json` entries. The
  add/edit form accepts provider, model ID, optional base URL, context window,
  `temperature`/`top_p`/`top_k` defaults, the declared sampling capability,
  reasoning/image flags, and an **API key**; local Ollama / llama.cpp / Strata
  setup (including *Fetch models*) moved here from the Ctrl+K picker. Saving the
  form writes `defaultTemperature`/`defaultTopP`/`defaultTopK`/
  `supportedParameters` into `models.json` and refreshes the live model, so an
  edit of the model in use applies immediately; a blank field removes the key
  instead of forcing a value, and a declaration of another parameter is
  preserved. Builtin models can be deleted permanently through a
  `"disabled": true` tombstone in `models.json`. API keys are stored per
  provider in `auth.json`, never in `models.json` or the UI, and cannot be read
  back after saving.

- **RPC protocol handshake (`get_protocol_info`)** — the RPC mode answers this new
  command with `data.protocolVersion` (integer, `1`), `minProtocolVersion`,
  `maxProtocolVersion`, `oneVersion` and the sorted `capabilities` list of command
  names this build recognizes. `protocolVersion` describes the framing only
  (JSON-lines commands, one `response` frame correlated by `id`, session events,
  the `Unknown command` error frame) and is independent of the application
  release: it bumps only on a breaking change of the framing, required fields, or
  the command set, so existing RPC clients are unaffected. Builds that predate the
  command answer it with the ordinary `Unknown command: get_protocol_info` error
  frame. `services/fone` queries it once per worker, best effort, and reports the
  verdict (`ok`/`mismatch`/`unsupported`/`not_queried`/`disabled`) in the log, the
  new additive `protocol` object of legacy `GET /status`, and `/metrics`
  (`fone_protocol_handshake_info`, `fone_one_protocol_state`,
  `fone_protocol_handshake_total{state=…}`, `fone_one_protocol_version`,
  `fone_protocol_handshake_age_seconds`).
  No handshake verdict blocks a worker, `/ready`, `/v1/*`, or the version gate;
  `FONE_PROTOCOL_HANDSHAKE=false` skips the query and `FONE_PROTOCOL_TIMEOUT` bounds
  it. Guide:
  *Automation with RPC* → *Protocol handshake*.

- **Task DAG Phase 9: dependency conditions, retry backoff and explicit resume** —
  dependency conditions are now the closed set `success` | `completed` |
  `failed` (no expressions evaluated as code; `failed` enables cleanup/
  compensation tasks that run only when the predecessor terminally failed).
  Tasks may set `retryBackoffSec` (0–3600, default 0): a failed attempt eligible
  for retry records `retryNotBefore` and is not redispatched before that time.
  A `failed`-condition dependency whose predecessor succeeded is derived
  `blocked_by_condition` (not runnable, not a failed task). New RPC
  `resume_task` (`graphId`, `taskId`, optional `resumeId`) explicitly returns a
  safely terminated task with known external state to `pending` (new attempt,
  preserved trace, bounded `maxAttempts` extension); `external_state="unknown"`
  is always refused. `resumeId` is idempotent per graph and bound to one task
  (persisted `resume_requests` ledger, sidecar schema v2 with additive
  `retry_backoff_sec`/`retry_not_before` columns). Graph metrics add
  `blockedByCondition` and `retryBackoffActive`. FONE exposes
  `POST /v1/runs/{run_id}/tasks/{task_id}/resume` and an optional
  `GET /v1/jobs/{job_id}/events` SSE stream over persisted/live `job_events`
  (`after_seq`/`Last-Event-ID`, `types` filter, no worker RPC/lock). Dynamic
  task splitting and agent profiles are designed in ADR-006 (deferred
  implementation, T027). See `website/src/content/docs/library/task-graph.md`.

### Fixed

- **Resumable sessions no longer hard-fail on malformed rows** — a session JSONL
  whose header advertised `version: 4` while containing rows appended by another
  writer (no `id`, `type` or `timestamp`) crashed on open with `KeyError: 'id'`
  from `_reindex()`, because the id backfill was gated on the self-declared header
  version. `_migrate_if_needed()` now always runs a content-based structural repair
  (backfilling missing or duplicate ids, chaining orphaned rows to the preceding
  entry, normalizing timestamps, and giving a header without an id a new one), the
  repair is persisted so it runs once, `_reindex()` skips an unaddressable entry
  instead of raising, non-object JSON rows are dropped with one warning like
  unparsable lines already were, `_get_branch()` stops a cyclic `parentId` chain
  instead of hanging, and a message entry whose payload is not an object stays in
  the file but never becomes provider context. Garbage header versions (`"abc"`,
  `null`, `true`) no longer raise during load, while a version newer than the
  current one is loaded without downgrade. A healthy session file is never
  rewritten. Reported through FONE worker resume, where the traceback was only
  visible at DEBUG level and the session became permanently unusable
  (`Worker dead after 5 attempts`).

- **FONE CI and the change-aware selector after the T043/T063 review** — the
  `fone-rpc-contract` job set `PATH` in a step `env:` block
  (`PATH: ${{ github.workspace }}/.venv/bin:${PATH}`); Actions treats `env:` values
  literally, so PATH became that string with an unexpanded `${PATH}` and every command
  in the step failed (`dirname: not found`) while reporting a missing FONE venv. The
  `one` executable is now exported inside the `run:` block, which is where the
  contract and version-pin tests need it (`shutil.which("one")`). The `test-changed`
  matrix jobs install the FONE package in its own venv, because `scripts/test_changed.py`
  exits 2 for an RPC-boundary change when no FONE interpreter exists; the informational
  selection step in `test-base` passes `--no-fone` instead. `FONE_CONTRACT_MODULES`
  now includes `services/fone/tests/test_protocol_handshake.py`, so a `one/core/**` or
  `one/modes/rpc_mode.py` change selects the same FONE contract set that
  `scripts/test.sh fone-rpc` runs, and a new test fails if the two lists drift apart.
  Selector tests stopped depending on the checkout's own `services/fone/.venv`
  (interpreter stubs), and a regression test rejects shell `$VAR`/`${VAR}` in any
  workflow `env:` block. The `fone-image` job (FONE image build from the repo root plus
  smoke) was always skipped: its `changes`/`detect` step printed `image=true` to stdout
  only, while `steps.detect.outputs.image` reads `$GITHUB_OUTPUT`, so the condition never
  saw a value. The step now writes the decision to `$GITHUB_OUTPUT`.

- **Long-session TUI CPU saturation and lost tail-follow** — the legacy
  transcript renderer no longer serializes `TuiSessionView.snapshot` on hot paths
  (`_trim_stream`, spinner tick, history rendering); it reads the detached
  `sidebar` DTO/scalars instead. Tail-follow is delegated to Textual's native
  `VerticalScroll.anchor` instead of the sample/after-refresh settle loop, so
  multi-line streaming deltas keep the viewport at the tail without resizing and
  user upward scrolling still wins. Growing live blocks preserve stable line IDs
  for unchanged prefix lines (only the changed tail re-wraps), and a long single
  thinking line is sanitized/accounted incrementally and presented as a bounded
  tail window instead of re-wrapping 64 KiB per delta. `_trim_stream` uses a
  single metric pass and protects newly prepended history pages from being
  dropped immediately, fixing backward history paging. Offline sustained
  profilers gained a `--long-session` scenario (follow gap, long line, resize,
  history paging) and new regression tests cover each symptom.

- **Subagent timeouts now stop a subagent blocked in one long tool** —
  `subagents.idleTimeoutSec` suspended its clock for as long as the child had
  any tool call in flight, so a child blocked inside one long `bash`, MCP or
  nested `spawn_subagent` call (or one that kept streaming deltas) was never
  interrupted while `subagents.maxDurationSec` stayed at its default `0`. An
  active operation now suspends the idle deadline for at most `idleTimeoutSec`,
  measured from the outermost tool start, so nested activity cannot extend it
  and a tool whose own timeout is longer than the subagent budget is stopped by
  the idle watchdog (`SubagentIdleTimeout`, `timedOut: true`). A child that keeps
  reporting activity and never stays quiet for `idleTimeoutSec` still relies on
  `tools.maxSteps` or a positive `subagents.maxDurationSec`, as documented. A
  `spawn_subagent`
  `timeout: 0` argument selects the configured `subagents.idleTimeoutSec`
  instead of disarming the child watchdog entirely; only an explicit
  `subagents.idleTimeoutSec: 0` disables it. `one config subagents.timeoutSec
  <value>` now persists the legacy name and `idleTimeoutSec` in the same
  settings layer (the same normalization the Doctor `v0 -> v1` migration
  performs), so a newer `idleTimeoutSec` in another layer can no longer silently
  shadow the value just written. Getter precedence is unchanged.

- **`ask_user` form hardening after review** — model-authored question and
  option ids are no longer used as Textual widget ids (a dot, space or leading
  digit made the form fail to render and left the session waiting forever);
  widget ids are positional and the model id survives only in the payload. A
  render failure now releases the question with the recommendations instead of
  hanging. The option id `custom` is reserved for the runtime, so a model option
  with that id is rejected at validation time instead of colliding with the
  fourth choice. `answer_question` rejects plain text for a multi-question form
  (previously it silently handed the model an uncorrelated string), a
  `cancelled` payload no longer needs hand-built answers (the recommendations
  are filled in), a failed TUI submit keeps the form open for correction, the
  TUI header names the actual recommended option instead of a hard-coded
  `Recommendation: YES`, `schemaVersion` is projected for open questions too,
  and the interactive CLI sanitizes question text and option labels. `one run
  --answer-file` now rewrites the question with the validation error so the
  client can correct it, instead of silently substituting the recommendation.
  Esc closes an open question form without stealing the key from the command
  palette, session browser or pickers.

- **`ask_user` form follows the theme and shows its button label** — the
  multi-question overlay now paints itself with the active palette instead of
  inheriting Textual's default surface, and its header, footer, input, radio
  labels and confirmation button are all themed. The button's text colour is
  chosen from the palette by WCAG contrast, so a theme whose accent is close to
  its `user` background (Solarized was ~3.4:1) still gets a legible label. The
  form body now owns the only flexible row (`height: 1fr`), so a long set of
  questions scrolls instead of pushing the actions row past the overlay's
  `max-height` and clipping "Send answers" down to its top border.

- **Explore preset description no longer tells the worker to delegate** — the
  packaged `explore` description said "Delegate broad searches and extraction",
  but delegation belongs to the coordinating agent and the preset body explicitly
  forbids the worker from delegating further. The description now states the
  actual contract: read-only local fact gathering for one bounded assignment,
  concise findings with `file:line` evidence and explicit gaps, no
  implementation. It is 145 characters (limit 160); the body, tools and
  `mcp_servers: []` are unchanged.

- **macOS CI: the one unguarded checkpoint test now skips** — every checkpoint
  test that records a file is guarded on `os.listxattr`, because standard macOS
  Python does not expose it and the engine correctly fails closed there.
  `test_eviction_removes_oldest_completed_and_counts` was the single test missing
  that guard, so the macOS job failed on it while the rest of the module skipped
  cleanly. The guard is added, and a meta-test now fails if a future test that
  calls `capture_preimage` forgets it.

- **Compaction checkpoints no longer quote the tool envelope** — the deterministic
  extractive fallback copied the first 500 characters of each `toolResult`, so a
  pruned result contributed `{"pruned":true,…,"evidenceInstruction":…}` to
  `# Important Context`: a 500-char cut could end *inside* the boilerplate, while
  the only useful part (the digest) never fit. Because L1 pruning protects the
  same ~15k token window that retention targets, the three markers it saw were
  exactly the first freshly elided results, so the artefact was systematic rather
  than occasional. The fallback now emits one sanitised, bounded outcome line per
  observation (`bash: error — ModuleNotFoundError … ev:<id>`), keeps successes and
  failures apart (a failure can no longer be hidden by three later successes),
  deduplicates, and caps the section at 3 items / 1200 characters. The fallback
  also passes the strict residue guard again — the `check_residue=False` opt-out
  existed only to let the raw `"tool":` key through — and degrades deterministically
  (context → file list → minimal checkpoint) instead of failing as
  `invalid_fallback`. Checkpoints stay self-contained when evidence segments
  expire; the full id is preserved because `SessionManager` matches ids exactly,
  so no prefix is read back. Empty constraint ledgers now render as `None`, and
  the prompt explicitly forbids copying `pruned`, `notice`, `evidenceInstruction`
  or `args` into a section.

- **Pruning digests describe the outcome, not the request** — the evidence-backed
  L1 marker built `digest` from the serialised payload, so it leaked `args`
  (shell commands, absolute paths) and the start of `patchText` source into the
  provider view and any checkpoint that quoted it. The digest is now taken from
  outcome fields (`result`, `output`, `error`), with credentials, ANSI escapes
  and home paths redacted, and is bounded to 160 characters. Markers written by
  older versions stay readable and re-pruning them remains a no-op.
- **`bash` timeout contract on platforms that report a positive child exit** —
  a killed child can report a positive return code (macOS observed 255, Linux
  usually -9). The nonzero-exit branch converted the timeout into a generic
  `RuntimeError`, so callers lost `timedOut`/`errorType: "TimeoutError"`. The
  branch now excludes timed-out calls, keeping the structured result.
  Regression: `test_timeout_keeps_structured_result_when_child_exits_positive`.

### Changed

- **Compaction checkpoints describe the current state, not a retelling** — the
  V2 checkpoint prompt now carries explicit rule blocks: state accuracy (newer
  directly observed evidence wins; an intention or attempted action is never a
  completed result), source priority for contradictions (tool results → user
  statements → evidence-backed assistant statements → older history → previous
  checkpoint), per-section rules for `Completed`/`Active`/`Blocked`/`Next Move`,
  technical fidelity (paths, symbols, config keys, versions, numbers), tool
  evidence semantics (a write is not a test, a test is not a commit), guidance
  for `Important Context`, and `Confirmed:`/`Unverified:`/`Unknown:` labels.
  The previous checkpoint is now explicitly a reference point, not a source of
  truth, and an explicit user goal change takes precedence over the previous
  objective. The prompt grows from ~680 to ~5400 characters (~174 → ~1350
  estimated tokens), which is input cost only: `summary.maxOutputTokens` (4000)
  and `maxSummaryInputTokens` (20000) are unchanged, and a new test guards that
  the history still gets the majority of the budget.

  `validate_checkpoint()` now exempts lines explicitly attributed as
  `Untrusted tool result:` / `Untrusted tool error:` from the residue guard, so
  a checkpoint that quotes a real observation may contain JSON or a tool name;
  the same text without attribution is still rejected. A narrow directive check
  rejects imperative tool invocation (`call the bash tool`, `edit(path=…)`)
  while allowing an ordinary next step such as "run the test suite". Ten
  deterministic quality regressions live in
  `tests/test_compaction_checkpoint_quality.py`.

- **`defaultTemperature` from `models.json` now applies to new sessions** —
  temperature resolves with the same layered shape as `top_p`/`top_k`: explicit
  override → preset → model `defaultTemperature` → `settings.json`
  `defaultTemperature` → provider default. An absent settings key keeps the
  historical balanced 0.5; an explicit `"defaultTemperature": null` opts out so
  no `temperature` is sent and the provider default applies. A resumed or
  forked session keeps its persisted temperature, and `AgentSession` records
  the provenance (`temperature_source`) so a model switch re-resolves only an
  inherited value and never an explicit or preset one. The Models screen
  already writes `defaultTemperature`; existing configurations are unaffected.

- **Compaction V2 is now the default** — `compaction.experimentalV2` defaults to
  `true`, so a fresh install gets the structured checkpoint, the constraint
  ledger, the L1/L5 reduction ladder, bounded file rehydration and the
  failure-safe transactional commit instead of the legacy raw-window summary.
  Existing installations that never wrote the key also switch, because the
  default is applied when the key is absent; set `"experimentalV2": false`
  explicitly to keep the legacy behaviour. The V2 retention defaults
  (`recentTokens` 15000, `minKeptMessages` 8) now apply unless overridden.

  Enabling V2 by default exposed one latent bug: `_native_tool_definitions()`
  assumed every MCP manager implements `tools()`, but lightweight managers
  (diagnostics, read-only status views) only implement `server_status()`. Token
  estimation runs on every request under V2, so this raised `AttributeError`
  and broke the TUI sidebar. Tool discovery is now optional.

- **Compaction reads the real history when it summarizes** — elision used to
  feed both the planning view *and* the checkpoint prompt, so a model-written
  summary saw `output elided` exactly where the freshest outcome was. Compaction
  now keeps two views: the elided planning view (retention boundary, truncation
  plan, committed tail) and a summary view whose newest elided results are
  restored under a hard budget (`compaction.fidelity`: 20 messages / 6000 tokens
  by default, `enabled: false` or a zero limit reproduces the old behaviour).
  Summary-prompt clipping also keeps both ends of a long tool result
  (70% head / 30% tail), because a tool's conclusion lives on its last lines.

- **An unsendable auto compaction truncates instead of skipping** — L5 was gated
  on `survival`, so an ordinary `auto` compaction at ~80% skipped with
  `no_safe_reduction` and the *next* request failed at ~90% with “Request needs N
  tokens”. L5 now also runs for `auto` when the summary-plus-tail candidate is
  genuinely unsendable; a candidate that is merely above the soft trigger but
  still sendable is still declined, so the hysteresis is unchanged.

- **Compaction review fixes** — `evidence.maxSegments`/`retentionDays` are now
  actually applied (the session manager had no settings handle, so the limits
  were silently ignored); `AgentSession` pushes them via
  `SessionManager.set_evidence_limits`. The TUI context-health panel now reads
  real values (`get_compaction_stats` lives on `SessionManager`, not
  `AgentSession`, a mistake that previously blanked the whole panel) and is
  computed on the refresh path so the 10 Hz sidebar paint never walks stats.
  The compaction non-streaming timeout is now a single shared constant.

- **First-prompt abort fix** — the preflight sendability gate used the model's
  advertised context window alone; when a model was unavailable at prompt
  time (no window metadata, "Input budget: unknown"), it computed an effective
  window of `None` and aborted even a tiny request with "Request needs N
  tokens; the effective window is None". It now falls back to the resolved
  `input_budget` (always a positive cap), so the first prompt proceeds. A
  genuine transport failure now shows a clear "No connection to the model
  (provider/model)" message with a network/base-URL hint instead of a raw
  socket error or a misleading compaction suggestion.

- **Compaction UI feedback (Phase 5)** — the TUI now shows the precise
  compaction outcome instead of a generic "already within the limit" line:
  every `skipReason`/`failureReason` has its own message, a real failure is
  reported as `Compaction failed: … (turn preserved)` while benign no-ops stay
  informational, and automatic compactions print a bounded (up to 4 KB) checkpoint
  excerpt rather than the full model summary. A new content-free
  `compaction_progress` event drives a `compacting: phase elapsed` footer
  (`planning/pruning/summarizing/validating/rehydrating/truncating/committing`)
  that is always cleared on `compaction_end` or an aborted turn; no thinking or
  partial summary ever reaches the UI. The sidebar gains a context-health panel
  (constraint-ledger %, evidence %, session size, average growth per turn,
  consecutive failures, last tier) with warnings at 70% of each cap.

- **Deterministic emergency reduction (L5)** — when a compaction summary plus
  its retained tail still exceed the send window, `force_truncate` now drops the
  oldest retained messages (newest replay-safe suffix kept, constraints/plan
  pinned) and commits a `truncate`-strategy compaction instead of returning a
  bare `no_safe_reduction`. If even the newest atomic message cannot fit, the
  skip reports an explicit `atomic_tail_exceeds_budget` /
  `pinned_prefix_exceeds_budget` reason. Session history and evidence remain
  authoritative; the reduction is a real, audited provider-view change.

- **Compaction reliability (v2 preflight)** — a compaction that is skipped
  while the request is still sendable no longer consumes the preflight guard,
  so a near-threshold no-op at ~80% can no longer make a later, genuinely
  oversized turn abort with "Request needs N tokens …". The TUI now prints the
  specific skip reason (e.g. *no safe reduction*, *latest exchange exceeds the
  input budget*) instead of the misleading "history is already within the
  configured limit".

- **Bounded growth (ledger, evidence, snapshots, checkpoints)** — the constraint
  ledger archives old non-active directives to durable evidence on overflow
  (`constraints.overflowPolicy: archive|fail`); the evidence sidecar is split
  into 8 MB segments with a checksummed manifest and pin-aware
  `evidence.retentionDays`/`maxSegments` rotation; a post-compaction snapshot
  sidecar is written atomically (with fallback to the JSONL when stale/corrupt);
  and `CheckpointManager` FIFO-evicts the oldest completed checkpoint preimages
  when its storage limit is hit. `build_session_context` is memoized per
  branch/leaf/history version.

- **Test feedback loop** — added `scripts/test-changed.sh` (backed by
  `scripts/test_changed.py`), which maps changed files to related unit,
  integration, and contract tests against the merge-base of `--base`
  (`origin/main` by default), merges multi-area selections without duplicates,
  and falls back to the full suite for shared test infrastructure, CI,
  packaging, project configuration, or unmapped paths. `--dry-run` prints the
  selection without running pytest.
- **`scripts/test.sh`** — `quick` now runs `-m smoke`; the themed suites were
  refreshed to cover every current test module and gained `presets`,
  `compaction`, `runs`, and `doctor` groups. The help text states that the
  suites are hand-maintained lists, not a dependency graph.
- **CI** — the full suite on Ubuntu/Python 3.12 is the required pre-merge gate
  and reports `--durations=30`; other OS/Python combinations run change-selected
  tests on pull requests; the complete matrix runs nightly; the duplicate
  post-suite `tests/test_cross_platform_smoke.py` job was removed.
- **Provider timeout regression tests** — replaced the 10 ms scheduling margin
  with idle windows and fragment gaps that keep a wide, load-tolerant margin
  while still failing if tool-call fragments stop extending the watchdog.

### Added

- **Strata provider adapter** — `strata` is now a first-class provider for
  [Strata](https://github.com/Niko1221/Strata) local inference servers, which
  expose an OpenAI-compatible `POST /v1/chat/completions` endpoint plus the
  llama-server operational routes (`GET /health`, `GET /props`, `GET /slots`,
  `GET /v1/models`). The adapter reads the served context window from `/props`,
  falls back to `/slots` and then to Strata's `/v1/models` catalogue fields
  (`max_model_len`, `context_length`, `max_context_length`, `meta.n_ctx`), so
  the model picker shows the real limit instead of "unknown (no registry
  limit)". Streamed requests send `stream_options: {"include_usage": true}` so
  the final usage chunk reports real token usage, and thinking is controlled
  through `chat_template_kwargs: {"enable_thinking": ...}` as Strata documents.
  No token-counting endpoint is probed: Strata serves neither `/apply-template`
  nor `/tokenize`, so the inherited pre-flight estimate is skipped. Strata works
  without an API key, and a configured key (`STRATA_API_KEY`, `--api-key`, or
  `/login strata`) is sent as `Authorization: Bearer`. `--strata-url` (or
  `STRATA_BASE_URL`) selects the server; the default is `http://127.0.0.1:8080`.
  A base URL that ends in `/v1` is accepted and normalized to the server root,
  so `/props`, `/slots`, and `/v1/chat/completions` all resolve correctly.
  The TUI model picker gained a **Configure Strata** button that reuses the
  local-server setup screen, so a URL and model ID can be saved offline or
  filled from `GET /v1/models`. Selecting the builtin `strata/strata`
  placeholder opens that setup screen instead of activating an id the server
  does not serve.
  Multimodal Strata served models are supported through the same
  `models.json` `"inputImage": true` flag used by llama.cpp; the builtin
  `strata` entry stays text-only, so images are rejected before the request
  unless the saved model entry declares image input.

- **Preset switching hardening** — preset changes now separate the active
  preset from the immutable capability ceiling and the runtime capabilities
  actually available. After a committed switch the next request receives a
  bounded, system-level `# Active Preset Transition` reminder describing the
  effective tools and inherited ceilings, so stale instructions from a previous
  mode do not linger. Extension state is tracked explicitly (`not_loaded`,
  `loaded`, `executed`, `shutdown`, `disabled_by_preset`,
  `requires_clean_session`); once extension code has executed, activating
  `readonly`/`explore` fails closed with a clear reason. User preset discovery
  now isolates malformed files (reported with ID and source, other presets keep
  working) and rejects reserved-ID collisions explicitly instead of aborting or
  shadowing. Preset snapshots are versioned (v2 adds provenance, lifecycle, and
  the last transition; v1 remains readable), and `list_presets`/`preset_list`
  report builtin-vs-user `source`, the active preset, and discovery diagnostics.

- **Scrollable transcript window with on-demand history paging** — the TUI now
  bounds the active transcript to `tui.transcriptBufferLines` logical lines
  (default `500`, range 1–10000) instead of relying on a message count. The
  currently streaming message is never truncated by the viewport budget, and
  durable session history, evidence, and model context are unaffected. Scrolling
  to the top of the window loads older messages in bounded pages while
  preserving the reader's scroll position, so long sessions stay responsive
  without loading the whole history into memory. A metadata-only `/diagnostics`
  command reports TTFT, inter-token timing, render/frame cost, queue depth, and
  window/cache sizes for attributing latency to the model, runtime, queue, or
  renderer.

- **Compaction works in single-turn agentic sessions** — a session with one
  user message and dozens of tool steps used to be structurally uncompactable:
  the whole history counted as the "latest exchange", so every attempt returned
  `oversized_exchange` and the turn eventually died with "Request exceeds the
  input budget after compaction". `plan_retention` now splits an oversized
  exchange at a tool-step boundary (never orphaning a tool call/result pair) and
  adapts the `minKeptMessages` floor downward to the effective budget.
  `compaction.elideToolResults` (default `true`) elides stale tool observations
  in the detached candidate as a last resort; durable history and evidence are
  never rewritten. Survival compactions (`auto_preflight`,
  `context_limit_retry`) are accepted when they fit the input budget instead of
  being rejected by the hysteresis trigger, bounded to two per turn.

- **Actionable compaction telemetry** — `compaction_skipped` entries now record
  `skipReason`, `tokensBefore` and `availableTokens`; `get_compaction_stats`
  aggregates `skipReasons`, `lastSkip` and `elided` counts. The preflight error
  reports the actual token counts and the real cause instead of claiming a
  compaction happened, and a `compaction_skipped` warning is emitted before the
  hard failure. `get_context_usage` reports `countSource` (`exact`/`estimate`).

- **llama.cpp usage from `timings`** — when a llama-server build omits the
  OpenAI `usage` object, `prompt_tokens`/`completion_tokens` are derived from
  the final chunk's `timings`, restoring estimator calibration and
  output-generation telemetry.

- **Per-tool usage in session statistics** — `/stats`, interactive mode, and
  RPC now include a `toolUsage` map of tool name → call count for the current
  session, covering every tool call that reached execution (including
  cancelled/aborted calls).

- **GPT-6.2 prompt caching** — `gpt-6.2-sol` and `gpt-6.2-astra` are
  selectable with a known ~1.05M context window. The ChatGPT/Codex adapter
  moves the system prompt into the first `developer` message (GPT-6.2 never
  caches top-level `instructions`) and, when `providerProfiles.<provider>.promptCache.enabled`
  is set, sends `prompt_cache_options`, an explicit `prompt_cache_breakpoint`
  after the stable block, and optional `prewarm`. Cache telemetry now splits
  cache writes by TTL (`cacheWrite`, `cacheWrite30m`, `cacheWrite12h`) and
  reports `nonCachedInput`; pricing supports a separate 12h write rate. A
  400/422 from a backend without cache support triggers one bounded retry
  without the cache fields. No live benchmark was performed. Disabling the flag
  preserves the existing payload behavior for the adapters that consume this
  profile; Anthropic attaches its own `cache_control` breakpoints regardless.
- **Native llama.cpp tool calling** — `llama.cpp` now uses a dedicated
  `LlamaCppAdapter` (a thin subclass of the shared OpenAI-compatible adapter)
  that enables native `tools`/`tool_calls` by default instead of the legacy
  JSON-in-text protocol. Server-specific `/props`, `/apply-template` and
  `/tokenize` handling and `chat_template_kwargs` (`enable_thinking`) stay in
  the adapter while the shared HTTP/SSE transport, tool serialization,
  response normalization and `AgentSession` tool execution remain unchanged.

- Docker offline runtime smoke tests, pinned image/runtime dependencies, and a
  gated amd64 GHCR release workflow with SBOM, provenance and vulnerability scanning.

- Deploy supports explicit `--allow-self-signed` / `FTP_ALLOW_SELF_SIGNED=true`
  for self-signed FTPS servers, with a warning and TLS still required.

- Manual deploy script supports `--docs`, `--all` and `--dry-run`: builds
  documentation locally, checks links and uploads static files recursively.
  Credentials use curl stdin; FTPS is required unless explicitly disabled.

- Static Astro + Starlight documentation portal with migrated manuals, offline
  reference inventories, link-check CI and local-build/manual-upload instructions.
  Application behavior is unchanged; version advanced for the user-facing documentation update.

- **Explicit session handoff** — `/handoff <goal> | <brief>` in TUI and
  interactive mode creates and switches to an isolated session with bounded,
  user-authored context. The effective preset snapshot is preserved; history,
  evidence and native opaque state are not copied. Failed or cancelled
  construction leaves the source active and removes the candidate session.

- **Cybertrunk TUI theme** — a high-contrast dark palette with cyan, yellow, and magenta accents (`/theme cybertrunk`).
- Compaction summary failures are recorded as bounded, content-free reason codes
  and included in session statistics; legacy placeholder behavior is unchanged. Additive
  normalized V2 settings and sanitized compaction metrics are available. Opt-in
  V2 applies budget-aware retention and triggering, and produces validated
  structured checkpoints with user-sourced constraints and a consecutive-failure
  latch for automatic compaction. V2 commits validated checkpoints transactionally,
  preserves history on failure or cancellation, and never installs a failure
  placeholder; manual instructions are hints. Cache-aware local summaries reuse
  eligible OpenAI official/Azure, Anthropic and Gemini request prefixes with
  tool calls disabled; Codex, Ollama and unverified endpoints use separate
  summaries. Codex V2 normal requests project summaries as a suffix without
  changing canonical history. Prefix equality does not guarantee cache hits;
  no live cache benchmark has been performed. Native Responses replay has an
  offline-only implementation tested with fakes; production capability remains
  disabled pending verification of the ChatGPT backend and models. This is not a
  native rollout. V2 preserves bounded plan and ledger blocks and optionally
  rereads policy-allowed workspace files within hard caps; file reread defaults
  off. Precompute remains future work.
- **ChatGPT cache affinity** — ChatGPT/Codex requests send stable, official
  `session-id` and `thread-id` headers derived from one non-secret session
  lineage id; subagents and forks inherit it. The legacy underscore
  `session_id` header keeps its previous per-request behavior. Disable the new
  affinity without rebuilding via
  `providerProfiles.chatgpt.experimentalStableSessionId: false`.
- **Provider cache telemetry** — `/stats` now includes `providerCache` with
  request counts, provider-reported input/cached/output/reasoning totals,
  `cacheRatio`, and coverage. Missing provider usage stays unknown (`null`),
  never zero.
- **Local provider setup** — Ctrl+K offers guided Ollama and llama.cpp configuration:
  preview global configuration paths, explicitly fetch server model IDs or enter one
  manually, then save the model URL and defaults. Opening setup does not contact a
  server or download models; malformed configuration and conflicting project defaults
  are preserved and reported for review.
- **TUI shows native tool-call streaming progress** — while a native tool call's
  argument fragments are still arriving, the TUI now shows a transient
  `streaming <tool> (N chars)` indicator in the waiting footer instead of a
  bare spinner, and the fragments keep the streaming watchdog alive so long
  tool arguments no longer trip the idle timeout. The indicator clears when the
  tool block appears at `tool_call_start`. No argument content crosses the
  runtime boundary; only the tool name and fragment size are surfaced.

### Fixed

- **TUI transcript crash and unreachable tail after trims** — a scheduled
  transcript render could be overtaken by a front trim (compaction, live
  block replacement, history windowing). A terminal/layout resize then asked the
  widget to reflow its older, longer retained snapshot, but the content callback
  indexed the application's newer, shorter line list and raised `IndexError`
  from Textual's resize callback. The resize path swallowed that exception, which
  left the widget with a stale wrapped height: the scrollbar sat at the bottom
  while the newest rows were still unreachable, and only another resize
  recovered the view. Transcript reflow now builds every line from the widget's
  own validated snapshot (`index`, stable line ID, retained text) and degrades a
  failing renderer to literal text, so a trim can no longer invalidate an
  in-flight or resize-driven reflow. An incomplete reflow keeps the last
  committed geometry rather than publishing a half-built layout, and remains
  observable through `reflowFailures`/`staleLines`/`geometryMismatches`
  diagnostics. In-place trim truncation now keeps the parallel value/ID
  bookkeeping aligned (it used to mint fresh IDs and drop view links), and
  `styles.height` is only reassigned when the wrapped total actually changes,
  avoiding a redundant layout/Resize pass per frame.

- **TUI keeps following new output during long runs** — the deferred tail-follow
  reconcile used a symmetric distance guard against the sampled scroll position.
  During a long agent run the viewport legitimately drifts downward (a previous
  frame's `scroll_end`, layout growth, or a coalesced non-follow intent), so the
  guard rejected a still-valid tail intent and follow stayed lost for the rest
  of the run: the newest output stopped appearing even after scrolling to the
  bottom, and only a terminal resize (which forces a fresh render) recovered it.
  Tail follow now rejects only upward movement (real user intent) and rebases
  the retained intent onto the tail it just reached, so continued output keeps
  following while a deliberate scroll-up still wins.

- **TUI shows the compaction result** — the TUI handled `compaction_start` (a
  separator) but never `compaction_end`, so the summary and token counts never
  appeared and the next thinking block followed immediately. The runtime facade
  now projects a bounded `result` DTO (summary, `tokensBefore`, `kept`,
  `skipReason`, `failureReason`, strategy) for `compaction_end`, and the TUI
  renders it. A manual `/compact` shows the summary; automatic compaction (which
  can fire several times per turn) prints a single status line with the token
  counts instead of repeating the full summary.

- **V2 compaction no longer thrashes to the budget ceiling** — `split_exchange`
  kept the largest suffix that merely fit, and the message floor could keep
  `minKeptMessages` huge tool results verbatim. Both filled the input budget to
  90-99%, leaving no headroom, so the next tool result overflowed again and the
  turn cycled compact → grow → compact until it failed with "Request needs N
  tokens but the input budget is M". Retention now targets `recentTokens` (the
  soft tail target) instead of the budget ceiling: a split keeps the smallest
  suffix that still retains the target, and a floor that would exceed the target
  yields to it (never dropping the mandatory latest exchange). Compaction now
  leaves ~35-55% headroom, so a growing turn compacts once per threshold instead
  of thrashing.

- **Single-turn tool loops are split even when the tail fits the budget** — the
  split only triggered when the mandatory tail exceeded the *available* budget.
  A one-user-message tool loop whose tail (e.g. 32k tokens) fit a 34k budget but
  was twice the 15k target was kept whole, so compaction left 88-99% of the
  budget and the next tool result overflowed again. The split now triggers when
  the tail exceeds the soft target, keeping the smallest step-boundary suffix
  that still retains `recentTokens`; a genuinely indivisible tail that fits the
  budget is kept as-is.

- **Compaction no longer aborts with "Context window has no room for output"** —
  the summarizer request was charged the size of the full live history instead
  of its own size. `_current_request_tokens` ignored its `request` argument in
  legacy mode and estimated `self.messages`, so a small summarizer request on a
  73k-token history computed `outgoing_max_tokens == 0` and raised before the
  summary could run. It now estimates the exact request that is about to be
  sent in both modes.

- **Estimator calibration no longer inflates the main request** — two problems
  in `_record_context_usage` made a context that fit the budget look over it
  ("Request needs N tokens but the input budget is M"). First, it summed only
  message tokens while the provider's `prompt_tokens` include the native tool
  schemas, so a small summarizer request (dominated by those schemas) produced a
  ~1.66x ratio. Second, that ratio was folded into one global factor and applied
  to the main request, whose shape and text density differ. Calibration now
  counts the tool schemas exactly as the wire estimate does and is recorded only
  from the main response request; auxiliary requests (summarizer, nudge, repair)
  no longer move it. Verified on the incident session: calibration 1.66 → 1.00,
  compaction 102% → 62-80% of the budget.

- **Legacy (V1) compaction no longer fails with "Context window has no room for
  output"** — the raw-window retention kept `minKeptMessages` messages verbatim
  regardless of their size, so a single-turn tool loop with a few large tool
  results could exceed the input budget while compaction dropped almost nothing.
  The legacy path now verifies the retained tail against the same estimate the
  request gate uses and shrinks it (even below the configured floor) until it
  fits, so a survival compaction always produces a sendable request. This
  complements the V2 single-turn fix and covers both `experimentalV2` modes.

- **llama.cpp router-mode token counting and context window** — a router-mode
  `llama-server` (`--models`/`--models-dir`) rejected `/apply-template` and
  `/tokenize` with "model name is missing from the request" because the model
  was only sent as a query parameter. The adapter now names the model in the
  JSON body (single-model servers ignore the extra field), restoring exact token
  counts. `get_context_window` also falls back to `/slots?model=` and then the
  `/v1/models` catalogue (`memory.effective.n_ctx` / `meta.n_ctx`) when `/props`
  reports the router stub (`n_ctx: 0`), so the context gauge and compaction use
  the real per-model slot size instead of a stale training limit.

- RPC now exits cleanly at stdin EOF after delivering accepted wait responses.
- Docker onboarding avoids overwriting `.env`, restricts config directory access,
  and no longer automatically restarts the interactive Compose service.

- **TUI thinking shortcut** — keep the current thinking level visible in the
  compact header on narrow terminals when cycling with Ctrl+T.
- **Local provider initialization** — start configuration loading only after the
  modal is mounted and active, preventing an early task from leaving setup stuck
  on “Loading configuration”. Configuration-load timeouts offer a retry; saves
  are not cancelled by that deadline.
- **Local provider wizard** — keep Save/Cancel and operation feedback visible in
  compact terminals, use theme-aware button colors, show fetch/save progress and
  retryable errors, and allow manual model entry with Enter to save. Fetch lists
  existing server models; it does not download model weights.
- **Doctor diagnostics** — assess local model selection and authentication offline, reporting unusable or fallback defaults for review.
- **Doctor setup** — select custom local model defaults at runtime and reject conflicting project overrides before global writes.
- **Doctor diagnostics** — flag ignored or normalized configuration values without exposing their contents.
- **Doctor repairs** — report interruptions and partial outcomes, and avoid unverified rollback after an interrupted settings replacement.

- **Documentation portal Node.js requirement** — `website/package.json` declared
  `node >=22.22.1`, but Astro 7 refuses to build below `22.23.4`, so the
  documented minimum failed with "Node.js v22.22.1 is not supported by Astro!".
  The declared engine and every documented Node requirement now state
  `22.23.4+`.

### Added

- **Docker** — build a non-root container with persistent configuration and workspace binds; see [the Docker guide](docs/DOCKER.md).

- **TUI startup hints** — interactive startup suggests offline Doctor setup or migration review when appropriate.
- **ONE Doctor** — `one doctor` runs offline, read-only installation and settings checks; use `--json` for a report.
- **Doctor repairs** — `one doctor --fix` can migrate approved safe settings changes with private backups; `--dry-run` previews them.
  Repairs are per-file, not transactional; advisory locks cannot prevent races with non-cooperating editors.
- **Doctor setup** — `one doctor --setup` configures a provider and model offline; login and provider verification remain separate.

### Documentation

- **Doctor guide** — document diagnostics, schema migrations, write limitations and recovery in [docs/DOCTOR.md](docs/DOCTOR.md).

- **Run documentation and phase 4** — [runs and diagnostics](docs/RUNS.md)
  describes shared limits, estimated costs, cancellation, resume and public
  inspection interfaces. End-to-end regression coverage and release preparation
  are complete; final full verification passed on 2026-11-04: 2719 tests (2 skipped),
  Ruff and `git diff --check` all passed.

- **Preset documentation** — document current frontmatter validation and file limits,
  MCP server selection, wildcard and omission behavior, reserved preset ID collisions,
  explicit subagent override precedence, and inherited capability ceilings.

### Fixed

- **TUI session lists** — load persisted sessions in bounded pages so large lists
  no longer exceed the runtime command result limit when listing or selecting sessions.

- **Output-limit precedence** — outgoing generation limits now prefer the model's
  explicit `models.json` `outputLimit`, then catalogue capacity, and only then
  `settings.json` `generation.maxOutputTokens` as a fallback. `/stats` exposes
  the chosen source, effective limit and last request limit; truncation warnings
  distinguish configured capacity from available-context clipping. This also
  applies when resuming older sessions.
  Compaction uses a separate bounded reserve; independently verified server
  output hard caps and available context constrain the actual request and are
  distinguished in diagnostics.

- **Model output limits** — use advertised output limits by default, while respecting
  explicit generation settings and available context.
  Apply local metadata before the first status request and use exact-ID OpenAI
  output capabilities for Codex when absent, without copying API context limits.

- **TUI thinking output** — render streamed reasoning as literal text so markup-like
  content or an incomplete bracket cannot terminate the application.

- **Subagent View links** — open the exact agent beyond the first inspector
  page without accepting stale session or link results.

- **Shared run budgets and cancellation (phase 2, T003–T005)** — enforce opt-in
  `runBudget.maxTokens`, `maxTimeSec`, `maxCostUsd` and `maxActiveSubagents`
  across the root and all descendants using one frozen limit snapshot and ledger.
  Retry, repair, summarization, automatic compaction and queued follow-ups share
  the run; independent prompts and standalone compaction start new runs. Atomic
  batch admission rolls back startup failures; existing local limits still apply.
- **Conservative provider admission and pricing** — token/cost limits reserve
  full known input capacity plus capped output, not estimated prompt size, and
  require an enforceable adapter output cap. Unknown capacity or applicable
  prices deny the corresponding admission, rather than assuming free usage.
  Explicit, identity-bound `models.json` pricing uses schema version 1, a schedule
  version/source, USD per million tokens and decimal rates; no builtin price
  fallback. Missing or contradictory usage retains conservative reservations and
  accounting uncertainty. See [runs and pricing configuration](docs/RUNS.md) and
  the focused `tests/test_run_*.py` evidence.
- **Execution-tree stop and bounded cleanup** — root abort, deadline and budget
  exhaustion propagate through descendants; subtree cancellation preserves
  siblings and pending questions are cleaned up. Cleanup waits are bounded
  (1 second per wait stage); a timeout reports unknown external state and blocks
  further work in that session. These are application controls, not billing or
  OS-level termination/isolation guarantees, and do not roll back external effects.
  The separate authentication login probe remains outside run budgets.

- **Subagent inspector** — keep loaded history visible while activity refreshes,
  including when the inspector is paused.

- **Preset tool diagnostics** — `/tools` lists tools currently advertised to the
  model, respecting cooperation and subagent visibility. Failed preset selections
  keep the command-center picker open instead of appearing to succeed.

- **Subagent session recovery** — children without an explicit preset now save
  effective tool and MCP server ceilings for manual resume and fork. Forking a
  child session also preserves its subagent depth instead of resetting it.

### Changed

- **Explore skill** — replace the duplicated investigation manual with a short
  delegation guide that selects the system Explore preset and its configured
  model. Existing installed skills remain untouched; refresh them manually after
  reviewing local customizations.

- **Explore preset** — focus local investigation on bounded assignments, efficient
  reads, concise evidence-backed reports, and explicit gaps. Default tools no
  longer include user questions or nested delegation; MCP servers are explicitly
  disabled. Model selection and saved effective session snapshots are unchanged.

- **Model picker layout** — a compact command-palette layout with inline search
  and provider filter, result counts, a highlighted list, separated model details,
  and labelled action buttons adapts to smaller terminals.

### Added

- **TUI tool limit** — display the effective tool step limit and toggle unlimited
  with Ctrl+U in the command input.

- Run-tree inspection in the TUI, with budget and uncertainty indicators,
  revision-pinned pagination, and confirmed cancellation. Programmatic run
  summaries in headless and JSON output, and RPC/SDK run-tree
  pagination and identity-checked run or subtree cancellation. Cancellation does
  not undo external effects; unknown usage and cost remain explicitly marked.

- **Preset model overrides** — configure per-preset models in global or project
  settings without editing preset files. Explicit model selections retain priority;
  preset listings expose the configured model and its source.

- **Task checkpoints (opt-in)** — record direct `write`, `edit`, and `apply_patch`
  changes in private session sidecars. TUI `/checkpoints` commands list records,
  prepare selective undo, require explicit confirmation, and delete retained data.
  Conflict checks protect intervening changes; shell, MCP, and child effects are
  not covered. See [checkpoint usage and limitations](docs/CHECKPOINTS.md).

- **Preset wildcards** — `tools: ['*']` and `mcp_servers: ['*']` dynamically
  select available tools or servers under inherited ceilings. Future tools and
  servers may become accessible; omission and empty server lists retain their
  existing semantics.

- **Preset MCP server selection** — select servers under inherited ceilings; selection
  reports unavailable and restricted servers.

- **Subagent MCP restrictions** — `spawn_subagent` supports an optional
  `mcp_servers` allowlist, intersected with inherited server and tool restrictions;
  omit it to inherit or use an empty list to deny MCP access.

- **Explore preset** — a built-in, evidence-focused project investigation role
  with an application-enforced local read-only tool ceiling and no shell or HTTP
  tool. It is not an OS sandbox.

- **MCP browser** — Ctrl+P → MCP servers lists enabled, disabled, and failed
  servers with connection states and bounded tool details. Explicit buttons
  enable/disable servers with existing persistence; streaming, Readonly policy,
  and `--no-mcp` block mutations. Raw commands and diagnostic secrets are excluded.

- **Thinking shortcut** — Ctrl+T cycles the thinking level in the TUI using the
  same behavior and persistence as `/thinking-cycle`, without submitting the draft.

- **Session browser** — Ctrl+P → Sessions opens a searchable recent-first
  browser with exact-ID loading, current-session marker, refresh, and preserved
  command-palette search on Back. Drafts require explicit keep-and-switch
  confirmation; streaming and stale selections cannot load another session.

- **Command center** — Ctrl+P provides grouped searchable ONE actions, shortcut
  hints, current toggle states, disabled-action explanations, and nested theme,
  preset, thinking, temperature, and layout choices without consuming chat drafts.

- **Modal model picker** — `Ctrl+K` opens a searchable, keyboard and mouse
  navigable provider/model picker with model capability details and a current
  marker. Selections can apply only to the current session or also save the
  startup default; model changes are blocked during streaming with actionable
  feedback.

### Fixed

- **MCP stdio responses** — accept JSON-RPC lines up to 4 MiB, including large
  tool lists, and report a transport error for oversized messages.

- **Model picker button contrast** — action buttons keep explicit outline, text,
  and background styles when hovered, focused, or pressed instead of inheriting
  the default opaque button tint.

- **Detached model picker catalog loading** — `Ctrl+K` now byte-paginates large
  model catalogs through the runtime facade and sends only picker-relevant
  identity/capability metadata, avoiding its 64 KiB DTO limit.
- **Model picker capabilities and controls** — detached TUI model DTOs retain
  reasoning, vision, and context metadata; unknown limits are identified as
  absent rather than fabricated. Picker actions are visible bordered buttons
  with session/default labels at compact terminal sizes.

- **OpenRouter and DeepSeek tool calls** — both providers now send native
  `tools` and execute returned `tool_calls`; DeepSeek DSML text is parsed as a
  fallback instead of appearing as the answer. OpenRouter non-streaming
  reasoning reads the `reasoning` field, and mid-stream error chunks raise a
  provider error instead of ending silently.

- **Self-edits left the session running pre-edit modules (#123)** — editing a
  `.py` file that the running interpreter had already imported changed the file
  on disk but not the live session, because Python caches imported modules. A
  module imported for the first time *after* such an edit resolved its imports
  against the stale object and failed with an `ImportError` on code that was
  correct on disk, and `spawn_subagent` children and Task DAG nodes inherited the
  same failure. `write`, `edit` and `apply_patch` now report which edited files
  are already-imported modules - the names defined on disk but missing from the
  loaded module, in the tool result and as a `self_edit_stale_module` warning -
  and an `ImportError` on one of those modules says so in its own error text and
  names the restart as the remedy instead of implying the file was broken.
  Observational only: nothing is reloaded or re-executed, the tool's own text,
  success flag and details are unchanged, a detection failure can never break
  the edit that triggered it, and a valid edit outside the loaded set gains
  nothing.

### Documentation

- **Contributor guide** — `CONTRIBUTING.md` now covers the whole contributor
  workflow: environment setup, focused test suites and the full verification
  gate, the validation report expected in a pull request, docs and generated
  reference checks, and release ownership. The portal mirrors it in
  [the contributor guide](website/src/content/docs/handbook/development.md),
  cross-linked from the portal landing page, the developer workflow guide, the
  release checklist and the README.
- **Architecture reference corrections** — the tool registry count, dispatch
  notes, test suite inventory and version reference now match `one/tools/index.py`,
  `one/core/agent_session.py`, `scripts/test.sh --help` and `one/config.py`.

### Removed

- **Repository `TODO.md`** — the scratch roadmap file was removed and every
  reference to it was dropped from `AGENTS.md`, `README.md`, `CONTRIBUTING.md`,
  `CHANGELOG.md`, the portal docs, the default `one` skill and
  `scripts/test_changed.py`. Open work is tracked in GitHub issues and pull
  requests; shipped behavior stays in `CHANGELOG.md`, and the compaction design
  and gate status live in
  [compaction](website/src/content/docs/library/compaction.md).

## [0.1.106] - 2026-10-26

### Changed

- **Session selection by ID** — `/sessions` shows the number, full session ID,
  title, age, and message count. Loading, renaming, and deleting accept an exact
  full ID or a number from the last displayed list, not a title. IDs work without
  listing first; stale numbered selections are rejected without renumbering.

### Added

- **Subagent preset labels** — `/agents` shows the effective preset name beside
  the actual provider/model, including saved history; old records keep the
  model-only label.
- **Subagent model failures** — invalid model selections and unsupported providers
  return actionable failures to the parent before spawning. Permanent provider
  authentication/model errors stop even with unlimited retry.

- **Native `web_connect`** — bounded async HTTP(S) GET without bash,
  HTML-to-Markdown/plain-text extraction and raw textual source, configurable
  deadlines/byte/preview limits, and full permitted output via durable evidence.
  Available in Default and Readonly; network access is not sandboxed and GET
  may have side effects. Explicit parent/CLI restrictions still apply.

- **Readonly network capability** — the reserved Readonly preset now includes
  `web_connect` for HTTP(S) retrieval. This does not restrict network access;
  localhost/private services may be reachable and GET can have side effects.

- **Fullscreen subagent inspector** — `/agents` fills the terminal, keeps status
  and navigation fixed, and opens a single timeline starting with the complete
  task prompt. Provider-emitted display Thinking is included, block colors follow
  the selected theme, and tool completion updates the original operation block.
  New runs retain the redacted full prompt; older runs explicitly show a summary
  fallback when the full task was not recorded.

- **Subagent history** — `/agents` now reads paged, private display journals rather
  than just the last two operations. Home/End and PageUp/PageDown browse recorded
  work or return to live updates; completed runs remain available after resuming
  a saved parent session. N/P browse additional pages of direct child agents.

- **Generation budget** — `generation.maxOutputTokens` configures per-response
  output tokens independently of the default context reserve, clamped to model
  capacity and remaining context. Default remains 16,384 tokens.

### Fixed

- **Tool approval agent labels** — pending approvals identify the main agent as
  `Main` and direct subagents by their number in the agents panel and preset name.
  Detached runtime session IDs no longer appear as `Child unknown`; unmatched
  children show a shortened session ID instead.

- **Subagent toggle recovery** — Ctrl+S can re-enable subagents after they were
  disabled in settings. The runtime now reports the immutable `--no-subagents`
  restriction separately from the current toggle state.

- **ChatGPT output truncation** — output-token exhaustion preserves partial text,
  usage and the requested limit, with an actionable warning rather than an opaque
  exception. Truncated responses never execute tools or trigger automatic repair
  or retry; unknown incomplete reasons remain errors.

- **Preset shortcut recovery** — after a preset fails to activate (for example,
  because its model is unavailable), the next Shift+Tab advances to the next
  preset instead of repeatedly retrying the unavailable one.

### Added

- **Preset shortcut** — Shift+Tab cycles named presets from the TUI main input
  while idle, preserving the draft and normal dialog focus navigation.

- **Named presets** — packaged Default and Readonly single-file YAML-frontmatter presets,
  strict user preset validation, CLI selection, and runtime Readonly tool enforcement.

- **Optional workspace presets** — added Project, Researcher, and two coding-agent
  profiles under `extras/presets/`. Copy a preset into the configured agent
  directory's `presets/` folder to use it; these files are not packaged built-ins.

## [0.1.93] - 2026-10-21

### Fixed

- **Release verification** — regenerate all TUI golden snapshots for the current
  package version, fixing the snapshot mismatches that blocked the 0.1.92 release.

## [0.1.92] - 2026-10-21

### Fixed

- **Idle TUI flicker** — evicting completed-response pages preserves rows shared
  with retained pages, preventing repeated blanking and refetching at the bottom
  of the transcript. Already-loaded queued rows no longer trigger extra requests.

- **Patch matching** — `apply_patch` now preserves context/change order, finds
  exact hunks beyond the start of a file, rejects ambiguous matches and reports
  actionable mismatch locations without partially writing files.

- **Targeted edits** — `edit` accepts an empty replacement to delete a matched
  block. Guidance favors short, unique matches and `apply_patch` over rewriting
  entire files when JSON escaping becomes cumbersome.

### Changed

- **Model catalog default source** — the packaged catalog snapshot now fetches
  directly from `https://models.dev/api.json` instead of the OpenCode GitHub
  pinned snapshot. The `--source-revision` flag is optional and omitted from
  output when not provided; offline generation via `--source` is unchanged.

### Added

- **Read line numbers** — text returned by `read` now includes original 1-based
  line numbers, including when reading a range. Number prefixes are presentation
  metadata, not file content, and must be omitted from edits.

- **Thinking default mode** — `on` is available through settings, CLI, sessions,
  interactive mode, and TUI controls to request provider/model-default thinking.
- **Model capacity catalogue** — offline models.dev-derived metadata now keeps
  total context, input/output limits, endpoint ceilings, effective input budget,
  provenance, and Codex default/maximum values separate.  A validated,
  privacy-safe cache refreshes in the background when enabled; see
   `docs/MODEL_CATALOG.md`.
- **Context budget policy** — `context.policy` now defaults to `endpoint-max`;
  use `provider-default` to retain a provider's advertised default input budget.
  Diagnostics distinguish the selected total, reserved output, effective input
  budget, and internal estimates.

### Fixed

- **TUI transcript clipping** — wrap live and completed responses within the
  padded content area and reserve a stable scrollbar gutter so text is not
  hidden at the right edge when scrolling becomes necessary.

- **TUI image attachments** — preserve file and clipboard image references across
  the detached runtime boundary instead of silently sending text only; accept
  image-only prompts and validate attachment references before execution.

- **ChatGPT image input** — recognize GPT-6.1 Sol and GPT-6 Luna as vision-capable
  models, including when older saved model metadata disables image input.

- **Verified model context windows** — ChatGPT/Codex catalogue metadata and
  llama.cpp's configured `/props` context are used when available; unknown
  metadata is shown as unknown rather than as the internal 128k estimate.

- **TUI execution footer and context gauge** — the lightweight spinner remains
  active for every running turn (including long tools), and model changes refresh
  context usage against the newly selected context window immediately.

- **README logo preview** — retained the compact text-logo rendering alongside
  the image so Markdown documentation keeps both visual previews available.
- **Runtime cancellation test determinism** — wait for the facade command to
  enter the owner-loop coroutine before cancelling it, avoiding a scheduling race.
- **Retry recovery** — enabled retries now use a finite default, unlimited mode
  continues past that cap, observes live retry-mode changes, and keeps backoff
  arithmetic bounded.
- **Provider recovery and TUI feedback** — repair-request timeouts can recover
  without replaying completed tools; the TUI keeps its footer spinner active
  while hidden/native tool arguments stream or tools execute.
- **TUI completed tool turns** — native tool-call carrier messages no longer
  leave `[empty]` / `[empty response]` panels before a successful finish summary.

## [0.1.81] - 2026-10-14

### Added

- **Theme-aware CommandPalette (Ctrl+P) and model overlay (Ctrl+K)** — every built-in
  TUI palette is now registered as a Textual ``Theme`` so native widgets (CommandPalette,
  Input, OptionList, etc.) pick up ``$foreground``, ``$background``, ``$surface``,
  ``$panel``, ``$border``, and ``$block-cursor-*`` colours immediately via
  ``app.set_theme()``. The model picker overlay is styled dynamically in
  ``_apply_theme`` and model/provider strings are sanitised with ``rich_escape``
  to prevent markup injection.

- **Detached TUI plan projection** — active structured plans now cross the
  runtime facade with explicit presence and clear state, so seven-step plans
  survive streaming, reloads, and the sidebar without treating omitted data as
  a clear.

- **TUI footer inside conversation border** — the spinner/abort footer (`#waiting_status`)
  now lives inside a shared `#conversation` wrapper with the scrollable transcript.
  The wrapper carries the panel border, background, and theme; the inner scroll body
  has no border. The footer row is reserved even when idle to avoid relayout, stays
  fixed while browsing the transcript, and displays an animated block-shade glyph
  followed by `Ctrl+C — abort`. Theme changes apply to both wrapper and footer.

- **Bounded TUI result viewer** — durable tool results expose a trusted `[view]`
  action. Pages are fetched on the runtime worker, show only sanitized result
  data, and are rejected after a session change; very large results are read
  with PageUp/PageDown rather than copied into the transcript.

- **Live subagent monitor** — the TUI now provides `/agents`, a read-only view
  of the current session's direct child agents with a selected bounded live
   response and single-row tool lifecycle preview, with safe redacted operation summaries
   and safe result/error text only while
   the existing details toggle is enabled. Generated inline **[view]** links on
   `spawn_subagent` tool calls open the corresponding preview; `/subagents on|off` remains the enable/disable control
  for subagent tools.

### Changed

- **TUI transcript renderer** — the bounded stream now uses a virtual,
  line-at-a-time Textual renderer with stable line IDs and demand-cached wrapped
  rows instead of rebuilding an aggregate `Content` visual for each update.

- **Sidebar subagent status** — `Subagents: on` and `Agents: N running` are
  consolidated into a single `Subagents: on (N running)` line; the `/agents`
  command is unchanged.

- **TUI responsiveness validation** — the offline profiler now exercises the
   detached `TuiSessionView`/runtime-facade route under bounded delta floods,
   child invalidations, slow worker I/O/Git stubs, and CPU contention. It reports
   measured UI latency and explicit gate status without recording content,
   including paint/render p99 and count plus the maximum measured event-loop
   block across input, paint, drain, and sidebar paths.
- **TUI runtime ownership** — explicit `--mode tui` startup now constructs
  settings, providers, resources, MCP, and session state on the dedicated
  runtime loop instead of the Textual loop; CLI image paths are imported by
  that owner when sent with the first TUI prompt.
- **Bash prompt guidance** — system instructions now use the actual `exitCode`
  result field, distinguish successful process exit from task completion, and
  advise diagnostic retries only for changed commands that can address a
  recoverable cause.
- **Subagent delegation guidance** — prompts and native tool metadata tell
  smaller/less capable models to prefer one `task`, reserving parallel `tasks`
  for explicitly requested independent subtasks.
- **Read tool guidance** — prompts and native tool metadata now explain its path,
  line-offset, and line-limit arguments, bounded output, and image handling.

### Fixed

- **TUI transcript selection** — virtual cached rows now apply Textual selection
  at paint time with physical-row character offsets, preserving CJK, emoji,
  combining characters, and whitespace without leaking a selection into shared
  row cache entries.
- **TUI completed responses** — the detached runtime carries the canonical
  completed assistant text separately from the bounded live preview, so a
  completed answer replaces a streaming preview rather than retaining its
  truncation marker.
- **TUI context projection** — provider and tool completion coalesce an
  owner-loop context/stat refresh during a turn; the sidebar no longer waits
  solely for the final turn event to update.

- **TUI runtime replacement** — new, switched, and forked sessions retain the
  worker-owned MCP, auth, tool, and resource configuration.

- **Sustained TUI tool runs** — waiting animation now updates a dedicated status
  widget instead of rebuilding the transcript. Transcript line fragments are
  bounded by retained stable IDs and evidence actions use constant-time line
  lookup, avoiding repeated sequence matching during normal paints.

- **Invalid tool-call recovery** — explicit malformed text and rejected native
  tool batches now receive one bounded repair attempt. Persistent invalid calls
  end as a visible failed turn rather than a successful raw-JSON answer; detached
  TUI diagnostics retain their safe source/category/reason metadata.

- **TUI evidence overlay theming** — evidence viewer (header, body, content,
  actions, and Previous/Next/Close buttons) now follows the selected theme
  via `_apply_theme`; changes apply immediately while the viewer is open
  without raw content leakage.

- **TUI approval summary displayArgs** — detached runtime `tui_approval_request`
  events now propagate sanitized `displayArgs` (bounded to 512 characters) into
  the pending approval dict so `_approval_summary` shows the actual tool
  arguments instead of `{}`.

- **TUI evidence and model paging** — production runtime command allowlisting now
  permits bounded evidence and model pages. The viewer distinguishes a rejected
  runtime request, stale session view, and genuinely unavailable durable result
  without exposing runtime error details.
- **Flat JSON tool calls** — conservative normalization now accepts unambiguous
  flat `bash`, `spawn_subagent`, and `finish` arguments while rejecting conflicts
  with nested arguments and preserving bounded malformed-call repair.

- **TUI tool results and evidence actions** — result previews now default to 100
  logical lines, preserve safe command/task summaries, and generated full-result
  links remain valid across completion, later turns, reflow, and transcript trim.
- **TUI MCP sidebar** — detached runtime snapshots now carry normalized MCP
  connection state so configured, failed, retrying, and running servers render
  correctly.

- **TUI assistant response retained** — when the next message starts before a
  scheduled final paint, the assistant response is preserved and runtime events
  are bridged so no output is dropped.

- **Detached TUI streaming** — the runtime host now bridges its current
  session's events into the facade and safely rebinds them after session
  changes, so streamed assistant, thinking, and tool activity remains visible.
- **Default TUI mode startup** — bare `one` now honors the configured
  `defaultMode` when starting through the detached TUI runtime.
- **Large TUI tool results** — tool-result previews no longer exceed the 64 KiB
  UI ingress limit because duplicated output fields are removed.
- **MCP TUI rendering** — sidebar and shutdown status rendering is now
  normalized and safe.
- **TUI main transcript scrolling** — incoming assistant, tool, and subagent
  activity now follows output only when the viewer is already at the tail. Tail
  follow is coalesced and respects later wheel/scrollbar input; retained history
   stays anchored across viewport trimming where possible.
- **Live assistant paint stalls** — active assistant presentation is now capped
  at 8 KiB before wrapping/formatting (while full content remains in session
  history and evidence), preventing a large in-progress response from causing
  an ordinary UI stall.
- **TUI responsiveness during filesystem inspection** — synchronous built-in
  `read`, `grep`, `find`, and `ls` bodies now run in a worker thread while the
  shared asyncio loop continues to process UI input, approvals, and events.
- **TUI cooperation approvals** — main and child tool approvals now share one
  fail-closed FIFO overlay with a labeled origin, safe operation summary, and
  dedicated rejection-reason field. Explicit buttons or Alt+A/Alt+R resolve
  approvals; ordinary prompt input never does.
- **Live subagent monitor layout** — `/agents` now renders the selected child
   header and chronological activity timeline inside one frame.
- **TUI overlays** — `/agents` and cooperation approval surfaces, including their
  action buttons, now follow the selected TUI theme.
- **Rejected tool-call diagnostics** — invalid text tool candidates now identify
  their response stage and safe parse category without exposing model content;
  the TUI explicitly confirms that no tool was executed.
- **Default skill startup** — silently preserve existing lower-precedence skills
  instead of warning on every startup.

- **TUI snapshot render-settlement** — snapshot capture now waits for pending
  stream/sidebar frames, revisions, viewport updates, and compositor flushes
  before capturing, eliminating flaky test diffs.

- **TUI completed-assistant scrollbar/reflow geometry race** — a committed
  wrap-width fix prevents the completed response provisional 1-row / scrollbar
  width oscillation and ensures geometry stabilises before copy/selection
  (up to 1800 rows).

## [0.1.64] - 2026-10-04

### Changed

- **Project roadmap** — `TODO.md` now lists only current, verified work;
  completed implementation details are available in Git history rather than a
  separate delivered-work ledger.

### Added

- **First-run default skills** — fresh installations copy the packaged `explore`
  and `one` skills into the active user agent directory without overwriting user
  files or lower-precedence existing skills.

- **Live subagent controls** — `/subagents on|off` now updates tool visibility
  in the active session. `--no-subagents` remains a hard disable that cannot be
  overridden by the runtime toggle.
- **Restricted TUI manual commands** — `/bash` now uses a fail-closed,
  shell-free strict/dev command profile. It is separate from model bash and
  RPC/interactive commands, which retain their existing behavior. Manual TUI
  commands and output remain local session history (and may persist sensitive
  output on disk); they are never sent to the model. Strict/dev is not an OS
  sandbox, while model bash results still enter model context.

- **Lifecycle elapsed timing** — durable, monotonic `timing` entries record whole
  turns, attempts, provider requests, and tool handling without entering the
  provider conversation context. `/stats` and RPC summarize current-branch
  timing by scope and outcome; the TUI displays completed tool durations and a
  single completed-turn timing summary.

- **Beginner documentation** — added a five-minute Quickstart, copy-and-paste
  prompt examples, and an FAQ/troubleshooting guide, linked from the README and
  included in source distributions.
- **Session statistics** — `/stats`, interactive mode, and RPC now report
  durable compaction counts/reasons and timings, session age, normal response
  timings, and measured provider output tokens per second when available.

- **Model temperature modes** — sessions default to balanced (`0.5`) and support
  coder (`0.2`), creative (`0.8`), and experimental (`1.2`) presets, plus
  numeric values from `0.0..1.2`. Temperature is available in the TUI, RPC,
  CLI, and isolated subagent overrides.

- **Subagent lifecycle timeouts** — subagents now use an activity-aware
  `subagents.idleTimeoutSec` watchdog (default 1800 seconds) plus optional
  `subagents.maxDurationSec` hard cap (default 0, disabled). Timed-out children
  retain their session and return bounded partial diagnostics rather than success.
- **Structured plans** — the `plan` tool now accepts validated step/status
  lists, persists them across sessions, and renders status-aware checklists.
- **TUI logo asset** — startup artwork now loads from the packaged
  `one/assets/logo.txt`, which is also linked from the main documentation.
- **Ollama Cloud image input** — `glm-5.3-flash:cloud` is registered as a
  vision-capable model and sends native Ollama raw-Base64 image payloads.

### Changed

- **TUI plan display** — the sidebar now keeps a focused three-step window
  around the active or next unfinished structured-plan item, while standalone
  plan updates render their full bounded plan panel without a `Tool:` label.
- **TUI tool panels** — lifecycle status remains under `Tool:`, while command
  and tool output now render under a distinct `Result:` heading; the sidebar
  also shows the attached Git branch beside its CWD when available.
- **Subagent timeout compatibility** — legacy `subagents.timeoutSec` remains an
  idle-timeout alias when `idleTimeoutSec` is not configured.
- **MCP disable persistence** — `/mcp disable <name>` now saves `enabled: false`,
  including unavailable servers with no live tools, until `/mcp enable <name>`.
- **TUI MCP availability markers** — enabled MCP servers in the sidebar now
  display `[ok]` when running normally and `[!]` when unavailable or retrying.
- **MCP recovery** — configured stdio servers can opt into delayed automatic
  restart after an unexpected exit or stdout EOF, while streamable HTTP servers
  now recover failed transport/protocol connections by default (`restart: false`
  opts out). Failed tools are removed from the live agent catalog immediately;
  retries, exhaustion policy, and runtime status are configurable without
  persisting a runtime disable. Interrupted tool calls are not replayed.
- **Unified TUI and interactive details rendering** — completed reasoning is
  styled as italic `Thought:` content, tool and MCP status lines report their
  actual effective timeout, and `/details-show` consistently controls detailed
  result bodies while preserving visible status lines.
- **README mode documentation** — reorganized onboarding and added an accurate
  mode/automation reference distinguishing TUI, one-shot text/JSON, JSON-RPC,
  and `one run`.
- **Complexity-aware planning policy** — plan-tool usage is limited to explicit
  or genuinely complex tasks; simple tasks skip planning, and approval prompts
  occur only when cooperation is enabled.

### Fixed

- **Subagent timeout isolation** — the parent's `tools.timeoutSec` no longer
  shortens a spawned child's idle timeout. Subagents use their own configured
  idle timeout, with an optional per-call `timeout` override.
- **Cooperative questions** — runtime prompts now accurately advertise `ask_user`
  only when cooperation and the tool are active, and distinguish a resumable
  question from terminal `finish` results.
- **Plan completion guard** — status-only plan updates no longer re-arm the
  post-plan finish guard after a tool step has executed.
- **Write argument safety** — write calls now require explicit string content,
  reject omission metadata, and keep source bodies out of ordinary model-context
  previews while retaining durable evidence.
- **Codex native calls** — Responses stream fragments now normalize each completed
  function-call item exactly once, preventing duplicate-call diagnostics.
- **Native tool batches** — distinct provider-native calls now execute sequentially
  with ordered replay results; mixed control-tool batches are safely rejected.
- **Native tool-call diagnostics** — malformed native calls are rejected without
  execution and shown as a concise safe TUI diagnostic while the agent performs
  its bounded repair path.
- **Cooperation-off human-input invariant** — model `ask_user` calls now proceed
  deterministically without creating a prompt or blocking when cooperation is
  disabled; pending model questions and TUI approvals are released on disable.
- **TUI lifecycle separators** — horizontal rules now start after a blank line,
  preventing assistant output from visually joining the separator.

- **Write tool parsing** — write-content bodies now preserve exact text safely;
  escaped bodies omitted from feedback no longer leak or corrupt parser state.
- **TUI session selection** — numbered `/sessions <n>` selections now resolve
  against the most recently displayed list, rather than a newly mtime-sorted
  scan; stale listed sessions direct users to rerun `/sessions`.
- **TUI session loading** — persisted aborted requests are now labeled as
  historical status after `/sessions` reload, while their durable session
  history is retained.
- **TUI session switching** — queued output from a replaced session is discarded
  before the loaded transcript is rendered.
- **ChatGPT/Codex compaction** — Responses API calls always use required SSE
  streaming, including non-live summarization, without emitting live TUI deltas.
- **Cooperation persistence** — TUI and interactive cooperation commands and
  shortcuts now save their approval setting for subsequent sessions.
- **Streaming provider timeouts** — `providers.timeoutSec` now measures idle
  time between meaningful content or reasoning tokens, allowing active streams
  to continue past the configured interval while retaining finite transport
  safeguards. Non-streaming requests retain their absolute deadline.
- **Reasoning-only first responses** — tool-enabled turns now make one bounded
  strict JSON-tool-call recovery request when a provider emits display-only
  reasoning with empty assistant content, without treating reasoning as actions.
- **Post-tool format repair** — each completed non-terminal tool now restores
  one bounded JSON-repair opportunity, allowing a later malformed response to
  recover into `finish` without bypassing tool-step, abort, or budget limits.
- **Malformed tool-output recovery** — strict JSON repair after tool outputs
  preserves untrusted provider-view boundaries, while OpenAI-compatible
  reasoning remains separate from parseable content.
- **TUI compaction output** — `/compact` now displays a readable status,
  summary, and counters instead of exposing the raw JSON result object.
- **llama.cpp thinking off** — `/thinking off` now passes llama.cpp's
  `chat_template_kwargs.enable_thinking=false` request control for compatible
  chat templates, preventing unwanted reasoning output where the server and
  model support that option.
- **Manual context compaction** — `/compact` now forces a summary below the
  automatic threshold; automatic and recovery compaction remain threshold-driven.
- **TUI slash completion focus** — Tab no longer moves focus out of the command
  input when slash completion has no match; slash completion remains functional.
- **Thinking levels and persistence** — `/thinking` and `/thinking-cycle` now
  save the selected level for new sessions while retaining each session's own
  recorded choice. OpenAI-compatible, Anthropic, Gemini, and Codex adapters
  now map supported levels to their native reasoning controls; `off` avoids
  enabled reasoning configuration and provider thought streams stay separate
  from visible answers.
- **Provider-native TUI thinking** — ChatGPT/Codex Responses summary deltas,
  OpenRouter reasoning traces, and Ollama Cloud native thinking now render
  separately from visible answers; OpenRouter and Ollama Cloud use their native
  reasoning request controls.

- **Docker diagnostic coverage** — special diagnostic scenarios now explicitly
  request their safe tools, disabled capabilities are reported separately, and
  a final idle wait truncated only by the outer deadline no longer fails an
  otherwise completed workload.
- **Diagnostic workload duration** — long Docker diagnostic runs now continue
  scheduling scenarios through the configured duration instead of stopping at a
  premature half-duration reserve.
- **SSH terminal paste after focus loss** — terminal text paste now restores
  TUI input focus after a terminal security confirmation clears it, while
  preserving exactly-once insertion and other widget focus ownership.
- **Bounded TUI transcript viewport** — long conversations now render only the
  latest 500 display lines while retaining complete session history. Stream
  refreshes coalesce equivalent output, and mouse-selection copying remains
  reliable during streaming and viewport trimming.
- **Tool/MCP evidence preservation** — provider requests retain bounded tool
  previews. Complete sanitized results are kept in durable session evidence and
  can be read by the model after reload through `evidence_read`; optional stale
  preview pruning remains available for smaller requests.
- **Responsive TUI streaming input** — one ordered UI accumulator now batches
  both ordinary and thinking deltas at a bounded cadence, flushing before
  lifecycle boundaries. This avoids token-rate transcript/sidebar rebuilds so
  keyboard input remains visibly editable and submittable while providers wait,
  reason, stream, or retry.
- **Steering checkpoints** — steering received while a tool is running is now
  delivered FIFO to the next provider request after its result, without waiting
  for the entire turn; terminal finish, abort, timeout, and error paths retain
  queued input for an explicit follow-up.
- **Skill invocation syntax** — the system prompt now explicitly states that
  `/skill:<name>` is a TUI/interactive UI command, never a `read` tool path.
  When the model passes `/skill:<name>` or `skill:<name>` to `read`, the agent
  returns a structured diagnostic with the matching skill's `filePath` instead
  of attempting filesystem access. Skills in the prompt now include their
  `filePath` in metadata for unambiguous autonomous loading.
- **Plan completion guard** — a `finish` immediately after creating a plan is
  rejected until the agent executes another tool step.
- **Reporting integrity** — the system prompt now prohibits claims of changes
  or verification without a successful observed tool result.
- **MCP context estimation compatibility** — context usage calculation now
  tolerates lightweight MCP test/client tool objects without an input schema.
- **Context compaction** — auto-compaction now uses the complete provider
  request estimate (runtime prompt and tool schemas included) and runs at the
  default 80% threshold before sending a request.
- **Terminal `finish`** — queued steering/follow-up messages are no longer
  executed automatically after the agent reports a completed task; they remain
  pending for an explicit next turn.
- **Provider stream hangs** — provider calls now have an outer deadline, SSE
  streams stop on terminal events, and stalled streams fail closed instead of
  leaving the TUI stuck on `Thinking:`. Spawned subagents also respect tool
  timeouts.
- **Clean TUI shutdown** — quitting with Ctrl+Q no longer prints
  `BaseSubprocessTransport ... Event loop is closed`: MCP stdio servers are
  fully closed (stdin/pipes/drain task), the session aborts first, and bash
  processes are reaped on cancellation.

### Added

- **TUI input history** — local history now combines prompts and slash commands,
  retains the latest 50 entries, restores multiline input, and supports
  Ctrl+Up/Ctrl+Down navigation.
- **TUI session browser** — `/sessions` lists current-project sessions and loads
  by number or unique full exact name; it supports validated rename and
  confirmation-protected deletion of a session JSONL plus its evidence sidecar.
  New sessions receive a locally derived, normalized first-prompt title (64
  Unicode characters maximum).

- **Docker diagnostic soak telemetry** — bounded container CPU, memory, PID,
  network/block-I/O and disposable workspace/session-size samples are included
  in diagnostic reports, with unavailable stats reported explicitly.

- **llama.cpp configuration guidance** — document remote/custom
  `models.json` entries, context-window alignment, tool parser order, endpoint
  verification, and safe host configuration.

- **Subagent timeout diagnostics** — `inspect_subagent_timeout()` returns the last
  subagent timeout diagnostic (cause, duration, timeoutSec, task summary); exposed
  via `/inspect-timeout` in TUI and RPC, and logged in interactive mode.
- **Streaming delivery modes** — TUI dispatches queued steer/follow-up messages
  using `deliveryMode` (`followUp` vs `steer` vs `idle`), matching the
  `deliveryMode` event field emitted by the session.
- **14 tools** (was 12): added `read_image` for vision/image input and
  `evidence_read` for bounded retrieval of durable tool evidence.
- **Multimodal image input** — `--image <path>` CLI flag and `read_image` tool support PNG, JPEG, WebP
  (up to 4 images per prompt, 10 MB source / 5 MiB Base64). Images are transient per-turn.
- **Codex image input** — the ChatGPT/Codex Responses adapter sends `input_image`
  parts for vision-capable models (`gpt-5.6-sol/terra/luna`); invalid attachments
  are rejected before any HTTP request.
- **Retry mode `unlimited`** — third mode next to `off`/`on` (`/retry <on|off|unlimited>`,
  `/retry-cycle`, Ctrl+R in TUI cycles `off` → `on` → `unlimited`).
- **`maxSteps=0`** — `tools.maxSteps` set to `0` means unlimited tool steps per turn
  (abort, budget limits, `finish`, and normal completion still end the turn).
- **TUI additions** — version line in the sidebar and `one v<version>` CLI banner;
  effective timeout in tool lines (`tool start (timeout Ns): bash {...}`);
  shortcuts overlay entries for SSH-safe text/image paste shortcuts and Ctrl+R;
  cooperation toggle moved from Ctrl+A to Ctrl+Z in the TUI.
- **TUI reliability fixes** — no more duplicated assistant/tool output across
  streamed retries and history trimming; single-insert paste; working waiting
  spinner; backspace/delete/arrows fire once.
- **SSH-safe TUI paste shortcuts** — Ctrl+V retains host/system clipboard text;
  Ctrl+Shift+V accepts terminal bracketed text paste without remote clipboard
  binaries; image paste moved to Ctrl+Alt+V, with `/paste-image` as a fallback.
- **`/login` help** — all help outputs show the `[subscription]` argument.
- **Skills system** — modular, discoverable instruction sets via `SKILL.md` files
  with YAML frontmatter (name, description, optional license/compatibility/metadata/allowed-tools/disable-model-invocation).
  Skills are listed in the system prompt (metadata only) and loaded on demand via
  `/skill:<name>` (TUI/interactive) or `invoke_skill` ctype (RPC). Supports progressive
  disclosure, trust warnings, cooperation approval gates, and `/reload` for resource
  refresh. Includes `docs/SKILLS.md` with full specification.

### Changed

- **Default settings** — new configurations now use the `hacker` theme, hide
  bash output by default, allow 100 tool steps, and make no automatic retry
  attempts (`retry.maxRetries=0`). Existing explicit global and project
  settings remain unchanged.
- **Compaction threshold** — new configurations now default to 80% context
  usage; existing saved `thresholdPercent` values are preserved.
- **Provider timeout** — increased the default outer provider and HTTP
  transport timeout from 190/180 seconds to 300 seconds; the 120-second SSE
  idle watchdog remains active for stalled streams.
- **README** — added "Resources and skills" section documenting skill discovery,
  `/skill:name` invocation, `/reload`, project vs global skill directories,
  and trust warning; links to `docs/SKILLS.md`.
- Auth precedence wording corrected to **runtime → stored → env** in README and docs.
- SECURITY.md scoped atomic-storage claims to text config/session persistence (blob store
  uses its own 0600/0700 handling).
- Security reporting contact set to s.wielgosz@noxgle.com.

## [0.1.0] — 2026-08-30

### Added

- **Autonomous terminal agent** with 4 modes: headless (`run`), text, JSON-RPC, and Textual TUI.
- **12 tools**: read, bash, edit, write, grep, find, ls, finish, plan, spawn_subagent, ask_user, apply_patch.
- **Cooperation mode** (`--cooperation`, Ctrl+A in TUI) — approval gates for mutating tools.
- **Provider adapters** for OpenAI-compatible, Anthropic, Gemini, and Codex Responses API (ChatGPT subscription).
- **Subscription OAuth login** for Anthropic (Claude Pro/Max) and ChatGPT/Codex (Plus/Pro).
- **MCP server support** — stdio and streamable-HTTP transports; tools exposed live to the agent.
- **Project extensions** (`.one/extensions/*.py`) with hook contract inspired by opencode.
- **Session management** — `.jsonl` format, compaction, branching, navigation.
- **Thinking/reasoning streaming** — raw reasoning deltas rendered chronologically with tool boundaries.
- **Bash timeout semantics** — model-controlled per-command timeout with clear "Command timed out" results.
- **Plan tool** — persistent execution plan injected into the system prompt every step, persisted in session jsonl.
- **apply_patch tool** — unified-diff patches with collision-safe, rollback-aware staging.
- **TUI features** — full-height sidebar, live streaming, themes, MCP panel, thinking visualization, slash command history.
- **SDK** — programmatic agent session creation with `agentDir` isolation.
- **Atomic, private persistence** — `0700`/`0600` file modes, atomic writes via `os.replace`.
- **Complete credential removal** (`/logout`) — removes API keys and OAuth tokens locally.
- **RPC login validation** — validates credentials before storage; consistent with TUI/interactive.

### Changed

- All user-facing text, help, and documentation in English.
- `one run` flag parsing fixed — all value-taking flags retain their values.
- Edit tool robustness — tolerates model-side `path` nesting inside `edits[0]`.

### Security

- Trust boundary documented: extensions and MCP servers are not sandboxed.
- Private LAN IPs, stale claims, and sensitive paths removed from documentation.
- Token redaction in error messages and RPC responses.
