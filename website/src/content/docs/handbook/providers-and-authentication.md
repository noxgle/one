---
title: "Providers and authentication"
---

Supported backends include OpenAI-compatible providers, Anthropic, Gemini,
llama.cpp, Ollama, Strata, and ChatGPT/Codex. Credential precedence is runtime
input, then stored `auth.json`, then the provider environment variable. Common
variables include `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, and `GEMINI_API_KEY`.

### Thinking levels

`/thinking <off|on|minimal|low|medium|high|xhigh>` and `/thinking-cycle` save the
selected level as the default for future sessions; a loaded session continues
to use its recorded level. Models without reasoning capability remain at
`off`. `off` omits enabled reasoning where supported. OpenAI-compatible and
Codex APIs use their available effort enums (their highest/lowest available
effort may be used for `xhigh`/`minimal`); Anthropic and Gemini 2.5 use
deterministic thinking-token budgets. Provider and model API restrictions still
determine which controls a request accepts.

### Temperature

Temperature for a new session resolves in this order: explicit override
(`--temperature`/`--temperature-mode`, RPC/TUI change) → active preset's
`temperature` → the model's `defaultTemperature` from `models.json` → the
`defaultTemperature` setting → the provider's own default. The last two are
optional: an absent `defaultTemperature` keeps the historical balanced value
(0.5), while an explicit `"defaultTemperature": null` leaves the provider
default in force and no `temperature` is sent. Presets are `coder` (0.2),
`balanced` (0.5), `creative` (0.8), and `experimental` (1.2); numeric values
are rounded to tenths and bounded to `0.0..1.2`. A resumed or forked session
keeps its persisted temperature, so a later model or settings default change
does not rewrite history. The TUI shows the nearest mode and exact value and
changes it with **Ctrl+Left/Right** or `/temperature <value|mode>`.
`get_state` exposes temperature plus its `temperatureSource` provenance through
RPC, and `set_temperature` accepts a numeric `temperature` or preset `mode`. Subagents inherit the parent's resolved
value unless their `spawn_subagent` call supplies `temperature` (which wins) or
`temperatureMode`. Anthropic and Codex omit temperature and emit a warning;
requests still run.

### Sampling (`top_p` / `top_k`)

`top_p` (0.0–1.0, not rounded) and `top_k` (non-negative integer; `0` means no
filter) are generation parameters, not process settings. Defaults belong to the
model: declare `defaultTopP`, `defaultTopK`, and `supportedParameters` in
`models.json`. A session stores its effective values and persists changes as a
`sampling_change` entry, so resume/fork keeps them even if the model default
changes later. `generation.defaultTopP`/`defaultTopK` in `settings.json` are
only a fallback when neither the session nor the model supplies a value.

RPC exposes `topP`/`topK` (and `topPExplicit`/`topKExplicit`) in `get_state`;
`set_sampling` accepts `topP`, `topK`, and `clear: ["top_p"|"top_k"]`. The TUI
shows the effective values in the Info panel. OpenAI-compatible endpoints
receive `top_p`, and `top_k` only where the adapter opts in (llama.cpp, local
Ollama, Strata, OpenRouter); Gemini uses `generationConfig.topP/topK`; the
native Ollama adapter uses `options.top_p/top_k`. Anthropic and Codex omit both
and emit `sampling_unsupported`; the GPT-6.2 family omits
`temperature`/`top_p`/`top_k` entirely. Compaction summaries never inherit
sampling values.

OpenRouter uses its native `reasoning: {"effort": ...}` request dialect and
streams reasoning separately. OpenRouter and DeepSeek also use native Chat
Completions tool calling: requests carry `tools`, `tool_calls` are replayed with
matching tool results, and mid-stream error chunks surface as provider errors.
DeepSeek models that emit their trained DSML text protocol
(`<｜DSML｜tool_calls>`) are parsed as a fallback, so tool markup is executed
instead of being shown as the final answer. Ollama Cloud uses native `think`;
`minimal` and
`low` map to `"low"`, `medium` to `"medium"`, `high` and `xhigh` to `"high"`,
and `off` to `false`. ChatGPT/Codex Responses reasoning summaries
also render separately from answer text. Local Ollama and llama.cpp retain their
OpenAI-compatible/local behavior. Strata speaks the same Chat Completions
dialect and additionally exposes native `GET /props` and `GET /slots` endpoints;
ONE reads the model's real context window from `/props` and requests usage data
with `stream_options: {"include_usage": true}`, so streamed Strata responses
report token usage instead of leaving it unknown.

Strata vision models work the same way as with llama.cpp: the builtin `strata`
entry is text-only, so a multimodal served model needs `"inputImage": true` in
its `models.json` entry to accept pasted or tool-loaded images. Without it,
images are rejected before the request is sent.

For local models, no key is required:

In the TUI, press **Ctrl+P** and choose **Models**, then **Add model**.
Select the provider (Ollama, llama.cpp, or Strata), enter the server base URL,
and optionally click **Fetch models** to list models already available on that
server; select one or type the exact model ID. Saving writes the entry to global
`models.json`; tick **Set as default model** to save the provider/model default
in global `settings.json` and activate it. Selecting an unconfigured `local`
(or `strata`) placeholder in the **Ctrl+K** picker opens the same Models screen
with the provider preselected. The screen respects `ONE_CODING_AGENT_DIR` and
XDG, and a form error keeps it open with feedback. The same form also accepts an
API key: it is stored per provider in `auth.json` — never in `models.json` — so a
blank field keeps the existing key and **Remove stored key** clears it.

Run Ollama, `llama-server`, or a Strata server with a loaded model separately;
ONE does not install servers or download model weights. Opening the dialog makes
no network request,
and saving a manually entered ID does not verify server/model availability.
From a container, use an address that reaches the host rather than container
localhost; see [Docker](../library/docker.md). Existing unrelated configuration is
preserved; repair malformed files or conflicting project defaults before saving.
The two files are written individually, not as a cross-file transaction; a
partial save or activation failure is reported so you can review and retry.
`one doctor --setup` remains an offline alternative for selecting defaults.

```bash
LLAMA_CPP_BASE_URL=http://127.0.0.1:8080 one --provider llama.cpp --model local
one --provider ollama --model local --ollama-url http://localhost:11434/v1
one --provider strata --model strata-coder --strata-url http://127.0.0.1:8080/v1
```

`/login` validates credentials before storing them and refreshes available
models. Anthropic and ChatGPT/Codex also support subscription OAuth login; see
[Subscription login](providers-and-authentication.md#subscription-login-oauth). Provider-controlled OAuth
endpoints can change without notice.

### Subscription login (OAuth)

- `/login anthropic subscription` starts Anthropic OAuth. `/login refresh anthropic`
  refreshes models; `/logout anthropic` removes local stored credentials.
- `/login chatgpt subscription` starts ChatGPT/Codex OAuth. Seed Codex models
  are available before a live model list is fetched; `/login refresh chatgpt`
  refreshes it.

`/logout <provider>` removes one-managed runtime/stored credentials locally. It
does not revoke a provider account token or remove environment credentials.
