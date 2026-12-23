You are a senior product designer, frontend engineer, and technical copywriter.

Your task is to design and implement a polished, production-quality landing page for the open-source project:

https://github.com/noxgle/one

Before writing code, inspect the repository carefully, especially:

* README.md
* CHANGELOG.md
* pyproject.toml
* one/config.py (the single `VERSION` source for the product)
* website/src/content/docs/ (canonical documentation source)
* website/README.md (local build and manual static deployment)
* docs/ (legacy compatibility pointers, not the canonical articles)
* relevant CLI/TUI source code
* `one/core/sdk.py` and `one/modes/rpc_mode.py` before restating Python API or RPC claims
* `services/fone/` before restating HTTP/API claims
* `landing_page/` (`index.html`, `favicon.svg`, `deploy.sh`, `deploy.py`, `deploy.env.example`)
* `tests/test_landing_deploy.py` (the deploy regression suite that already protects this page)
* existing assets, screenshots, examples, commands, branding, and terminology
* any existing website or frontend code

Do not invent product capabilities. Everything presented on the website must be supported by the repository.

# Documentation links — canonical destinations

The published documentation portal is **https://one.noxgle.com/docs/**.
It uses Astro + Starlight; its canonical Markdown sources are in
`website/src/content/docs/`. The landing page remains a separate static site in
`landing_page/`; do not replace it with the documentation application.

For every generation or update of the landing page:

* Point the navigation “Docs”, footer “Documentation”, and “Read the docs” CTA
  to `https://one.noxgle.com/docs/` (or `/docs/` for same-origin links).
* Point documentation-oriented “Get started” and “Quickstart” links to
  `https://one.noxgle.com/docs/library/quickstart/`.
* If offering a separate local-model onboarding link, use
  `https://one.noxgle.com/docs/guides/local-first-quickstart/`.
* Do not use `https://github.com/noxgle/one#readme` or
  `https://github.com/noxgle/one/blob/main/docs/QUICKSTART.md` as documentation
  destinations. Keep GitHub links for the repository, source, issues, changelog,
  contributing, security and license where appropriate.
* Audit existing navigation, hero buttons, onboarding CTAs and footer links;
  update outdated documentation URLs, not only newly added links.
* Verify documentation destinations return HTTP 200 and contain the expected
  article, rather than a soft-404 page. Do not claim browser checks unless run.

The documentation is compiled locally to `website/dist/`. Only the generated
static files are uploaded to the server; no server-side Astro/Node.js/Python
runtime is required. Updating landing links does not require rebuilding or
redeploying the portal.

# Existing website handling

Before creating anything, inspect the repository and determine whether a landing page or website already exists.

Look for:

* `website/`
* `web/`
* `site/`
* `docs/`
* frontend applications
* static HTML files
* Next.js / React / Vite projects
* existing landing page components
* existing styles
* existing assets
* branding
* deployment configuration
* hosting configuration
* SEO metadata
* analytics
* existing routes

If an existing website or landing page already exists:

* DO NOT rebuild it from scratch unless there is a clear technical reason.
* DO NOT replace the existing stack unnecessarily.
* DO NOT migrate frameworks just for convenience.
* DO NOT remove working sections, components, metadata, analytics, deployment configuration, or integrations without justification.
* Preserve the existing visual identity where it is already strong and consistent with the project.
* Update and improve the existing page instead.
* Reuse existing components, styles, assets, layout primitives, utilities, and dependencies wherever practical.
* Integrate the new messaging and sections into the existing architecture.
* Preserve existing URLs, routes, and anchors where possible.
* Avoid breaking the current deployment setup.
* Keep backward compatibility with the existing build process where reasonable.

Treat the existing website as an established codebase that should be evolved, not discarded.

Before making changes, understand:

1. how the current website is structured,
2. which framework and build system it uses,
3. how it is deployed,
4. which parts are already working well,
5. which sections need updating to reflect the current state of `one`,
6. whether the page already contains installation instructions,
7. whether it already contains GitHub links,
8. whether SEO metadata already exists,
9. whether product descriptions are current,
10. whether there are existing visual patterns that should be preserved.

Then make the smallest coherent set of changes needed to produce the desired result.

If the existing page already satisfies some requirements from this prompt, keep those parts instead of recreating them.

Prefer incremental improvement over unnecessary rewrites.

Only create a brand-new landing page if no suitable website currently exists in the repository.

When finished, clearly report whether you:

* updated an existing website, or
* created a new website from scratch.

If you updated an existing website, summarize:

* which existing sections/components were preserved,
* which were modified,
* which were added,
* which were removed and why.

# Product context

`one` is an autonomous Python terminal agent.

Its core idea is simple:

Give it a goal. It can plan, inspect files, use shell and filesystem tools, execute work, verify the result, and report back.

The project currently supports concepts including:

* interactive terminal UI
* autonomous headless tasks via `one run`
* planning and tool execution
* filesystem and shell tools
* verification of completed work
* approval/cooperation gates
* steering and follow-up instructions
* persistent sessions
* session evidence sidecars and bounded tool previews
* run budgets, step limits, and context compaction
* subagents through `spawn_subagent`, with capabilities intersected with the parent ceiling
* Task DAG orchestration through `task_graph_create`, `task_graph_status`, `task_graph_replan`
* presets and tool capability policy
* MCP servers and tools
* extensions
* skills
* image input
* RPC mode
* multiple AI providers
* OpenAI-compatible APIs
* Anthropic
* Gemini
* llama.cpp
* Ollama
* ChatGPT/Codex
* local models

The project is open source, MIT licensed, written for Python 3.12+, and currently in alpha.

PyPI package:
`one-agent`

CLI command:
`one`

# Important meta requirement: this website is created by `one`

This landing page is itself being designed and implemented by the `one` agent.

Make this part of the website identity.

The finished website should include a tasteful, visible attribution such as:

`Built by one`

or:

`This website was designed and built by one.`

This should not feel like a generic footer credit.

Use it as a subtle demonstration of the product itself.

A good placement could be:

* near the final CTA,
* inside the open-source section,
* in the footer,
* or as a small badge / terminal-style annotation.

Example:

```text
Built by one
Autonomous terminal agent
```

The page may also use a stronger message such as:

“This page was built by the agent you’re reading about.”

Keep it concise and credible.

Do not claim that every aspect of the site was autonomously produced if human intervention occurred during execution.

If the website already exists and you are updating it, make the wording accurate.

For example:

`Updated by one`

or:

`This website was updated by one.`

Use:

* `Built by one` if this task creates the site,
* `Updated by one` if this task modifies an existing site.

Do not falsely claim that `one` originally created a website if it only updated it.

# Version and date displayed on the page

The landing page shows the product version in several places: the hero terminal demo line, the
RPC example frame, and the footer runtime line. All of them must show the same value.

Rules:

* Read the version from `one/config.py:VERSION` in `HEAD` (`git show HEAD:one/config.py`), not
  from a working-tree file that may contain an uncommitted bump from another session.
* Do not advertise a version that has no release evidence. Check the newest tag
  (`git tag --sort=-creatordate | head -1`) and the `CHANGELOG.md` sections. A version that is
  only in an `Unreleased` block or only in an unstaged diff is not a released product version;
  keep the previously published value instead and report the mismatch.
* Do not change the version strings as a side effect of an unrelated content update.
* Keep `protocolVersion` (RPC frame framing) separate from the ONE version reported as
  `oneVersion`.
* The footer `updated <YYYY-MM-DD>` value is the date the page content was last published.
  Update it in the same change that publishes the page, and do not claim a future or invented
  date.
* If a version bump is intended but the release is not confirmed, ask rather than publish an
  unverified version claim.

# Detect and display the AI model used to build or update this page

Determine which AI model is actually being used by `one` during this task.

Do not hardcode or guess the model name.

Inspect available runtime information and project/session metadata where appropriate, including things such as:

* current `one` provider configuration
* current model configuration
* runtime arguments
* session metadata
* reports generated by `one`
* environment/configuration available to the current run
* provider/model information exposed by the agent runtime

Use the most authoritative runtime source available.

If the exact provider and model can be determined reliably, expose them on the page.

For example:

```text
Built by one
Powered by <actual-model>
Provider: <actual-provider>
```

or:

```text
Updated by one
Model: <actual-model>
Provider: <actual-provider>
```

Do not use example model names unless they are the actual values detected during this run.

Prefer a subtle presentation rather than making the model the central marketing message.

For example, near the final CTA or footer:

```text
This website was built by one
model: <actual-model>
provider: <actual-provider>
```

or, when updating an existing site:

```text
This website was updated by one
model: <actual-model>
provider: <actual-provider>
```

A terminal-style presentation would also work well, but render it as a static information block,
not as a CLI invocation. `one --about-this-page` does not exist in the current CLI and must not
appear on the page or in any example:

```text
agent      one
provider   <actual-provider>
model      <actual-model>
task       landing page
status     completed
```

If only the model is reliably available, show only the model.

If only the provider is reliably available, show only the provider.

If neither can be determined with confidence:

* do not fabricate the information,
* do not infer it from unrelated repository examples,
* do not use a model shown only in README example commands,
* instead omit the specific model/provider value or render a neutral value such as `runtime metadata unavailable`.

The README examples are NOT evidence of which model built or updated this website.

# Main objective

Create or improve a landing page that makes a developer understand the value of `one` within approximately 10 seconds.

The page should communicate:

“one is a powerful autonomous coding/terminal agent that lives where developers already work: the terminal.”

It should feel like a serious developer tool rather than an AI SaaS marketing template.

Think:

* terminal-native
* minimal
* technical
* precise
* fast
* open source
* hacker/developer aesthetic
* premium execution

Avoid:

* generic AI gradients everywhere
* huge meaningless illustrations
* fake customer logos
* fake testimonials
* fake usage statistics
* fake GitHub star counts
* enterprise marketing clichés
* excessive cards
* excessive rounded UI
* buzzwords like “revolutionary”, “next-generation”, or “supercharge your productivity” unless clearly justified

# Visual direction

Build or preserve a dark-first interface.

Suggested visual language:

* near-black / graphite background
* slightly lighter terminal surfaces
* off-white primary typography
* muted gray secondary text
* one restrained accent color
* subtle borders
* monospace accents
* excellent typography
* strong spacing
* subtle glow only where useful
* restrained animations
* subtle grid/noise/background texture if appropriate

If an existing website already has a coherent visual language, do not discard it merely to force this style.

Instead:

* preserve strong existing visual patterns,
* refine them where needed,
* adapt new sections to match the existing design system,
* only introduce major visual changes when clearly beneficial.

The design should feel closer to a developer tool, terminal, code editor, or modern open-source infrastructure project than a conventional SaaS website.

Reference the visual philosophy of high-quality developer products such as:

* Linear
* Raycast
* Vercel
* Warp
* Resend
* shadcn/ui
* modern CLI/open-source project websites

Do NOT copy any of them directly.

Develop a distinct identity around the name:

`one`

The lowercase wordmark can itself be a strong visual element.

# Page architecture

If the website already exists, adapt the following architecture to the current structure rather than blindly recreating every section.

Do not duplicate sections that already exist and work well.

## Current landing page inventory

`landing_page/` today contains:

```text
landing_page/
  index.html          single self-contained static page (inline CSS + vanilla JS)
  favicon.svg
  deploy.sh           wrapper; --landing (default), --docs, --all, --dry-run
  deploy.py           the actual upload implementation
  deploy.env.example  configuration template; real credentials live in ignored landing_page/.env
  prompt.md           this brief
```

`index.html` contains fourteen `<section>` blocks in this order, with these anchors/classes:
`hero`, logo strip, `manifesto`, `how-it-works`, `features`, `modes`, `shapes`, `api`,
showcase strip, control section, ecosystem section, `install`, open-source strip, final CTA,
followed by the footer. Preserve the existing ids and class primitives (`mode-card`,
`modes-grid`, `shape-grid`, `api-grid`, `feature-block`, `pipeline`, `oss-grid`,
`control-grid`, `install-grid`, `feature-code`, `copy-btn`) and the CSS custom properties; new
sections should reuse them rather than introducing a parallel design system.

`tests/test_landing_deploy.py` covers the deploy behavior. Changing the deploy flow means
changing that suite in the same task.

## Core manifesto — required landing-page content

ONE is built around a **local-first** philosophy. Make this message visible to visitors, not just buried in documentation or metadata.

Use the following manifesto copy **verbatim** in a distinct, concise, visually prominent section near the top of the landing page (ideally directly below the hero/terminal demo, before the detailed features):

```markdown
## Why ONE?

I believe the future of AI is **local-first**.

- **Local-first.** Most everyday AI tasks should run on your own hardware.
- **You decide.** Local, cloud, or hybrid — the choice is yours.
- **The future is local.** Local models will power the future of everyday work.

**Your hardware. Your models. Your rules. Not theirs.**
```

Implementation guidance:

* Preserve the manifesto's direct, independent, developer-focused tone; avoid diluting it into generic marketing copy.
* Give the final line special typographic emphasis as the project's signature statement.
* The manifesto should be readable at a glance and look good on mobile as well as desktop.
* It should reinforce, not compete with, the hero's immediate explanation of what the agent actually does.
* The manifesto expresses the creator's vision; do not misrepresent it as a proven benchmark or claim that all tasks already run locally.
* Clearly distinguish the ability to **choose** local/cloud/hybrid workflows from automatic model routing; do not claim automatic switching unless repository code supports it.
* If an equivalent manifesto already exists on the site, refine or reposition it instead of duplicating it.

---

## 1. Navigation

Minimal sticky navigation.

Left:
`one`

Right:

* Features
* How it works
* Modes
* API
* Install
* Docs
* GitHub

Primary CTA:
“View on GitHub”

Keep navigation compact.

The published page currently uses seven nav links: Features, How it works, Modes, API,
Install, Docs, and the GitHub CTA. Keep that budget. Sections such as the manifesto,
execution shapes (`#shapes`), the terminal showcase, control and safety, ecosystem, open
source, and the final CTA are reached by scrolling and do not need nav entries. If a new
section deserves a nav slot, merge or rename an existing anchor instead of growing the bar.

Do not invent nav anchors that do not exist in the HTML, and do not drop an existing anchor
that still resolves to a working section.

If an existing navigation already provides equivalent functionality, improve it rather than replacing it.

---

## 2. Hero

The hero is the most important section.

Use a strong developer-oriented headline.

Explore copy along the lines of:

“Give your terminal a goal.”

or:

“One agent. Your terminal. Real work.”

or another concise headline derived from the actual product.

Supporting copy should explain that `one` is an autonomous Python terminal agent capable of planning, using tools, executing tasks, verifying work, and reporting results.

Primary CTA:
“Get started”

Secondary CTA:
“View on GitHub”

Immediately show the simplest installation command:

```bash
pip install one-agent
```

Then demonstrate usage:

```bash
one run "fix the failing tests and summarize the changes"
```

Add a premium interactive-looking terminal demo next to or underneath the hero copy.

The terminal demo should visually illustrate an agent loop, for example:

```text
User:
> fix the failing tests

Agent:
→ inspecting repository
→ reading failing tests
→ planning changes
→ editing files
→ running pytest
✓ tests passed
✓ goal completed
```

This demo may be simulated, but must represent real product behavior accurately.

Do not pretend it is a real live terminal unless it actually is.

---

## 3. Core value proposition

Introduce the mental model.

For example:

“Give it the outcome. `one` handles the loop.”

Show a simple pipeline:

```text
Goal
→ Plan
→ Use tools
→ Execute
→ Verify
→ Report
```

Use subtle motion or sequential highlighting.

Explain each stage with very short copy.

If an equivalent section already exists, improve its clarity rather than duplicating it.

---

## 4. Feature section

Do not make a generic 12-card grid.

Create or preserve 4–6 substantial feature blocks, alternating layout where useful.

Highlight real differentiators.

### Autonomous execution

Show:

```bash
one run "refactor the auth module"
```

Explain that `one run` executes autonomous headless tasks and returns a final result.

### Interactive terminal UI

Explain the TUI:

* streamed responses
* tool lifecycle visibility
* persistent sessions
* slash commands
* steering
* follow-ups
* abort controls

Show a realistic terminal/TUI representation.

### Stay in control

Present cooperation / approval gates.

Explain that users can require approval before mutating tools execute.

Communicate clearly:

autonomous does not have to mean uncontrolled.

### Bring your own model

Present supported provider categories based on current repository state:

* OpenAI / OpenAI-compatible
* Anthropic
* Gemini
* ChatGPT/Codex
* Ollama
* llama.cpp

Emphasize both hosted and local model workflows.

Do not present provider logos unless licensing and assets are handled correctly.

Text labels are sufficient.

### Extend it

Explain:

* MCP servers
* extensions
* skills

Show conceptual configuration/code snippets where useful.

### Built for automation

Present:

* `one run`
* JSON output
* RPC mode
* CI/headless usage

Make it clear that `one` can be used beyond an interactive shell.

---

## 5. Modes / interfaces

Create an elegant comparison explaining the available ways to use the tool:

TUI
For human-driven interactive work.

Text
Simple one-shot output.

JSON
Machine-readable session output.

RPC
Long-lived integration with orchestrators and custom UIs.

`one run`
Autonomous headless tasks and CI workflows.

Use only the CLI spellings the current parser accepts (verify with `one --help`): `one run
<task>`, `--mode <text|json|rpc|tui>`, `--provider <name>`, `--model <pattern>`, `--preset
<preset>`. Do not invent flags and do not reuse flags that only appear in older screenshots or
historical README snippets.

Do not overwhelm the visitor with every technical detail from the README.

Provide enough information to help them understand the architecture.

---

## 5a. Programmatic API

The landing page must not read as a CLI-only tool. Show the programmatic surfaces the
repository actually exposes and keep every claim verifiable against the code:

Python API
`import one`; `await create_agent_session(options)` wires auth storage, model registry,
settings, resources, and a JSONL session, then returns `session`, `runtimeHost`,
`extensionsResult`, and `modelFallbackMessage`. The live `AgentSession` is driven through
`subscribe(listener)`, `prompt()`, `steer()`, `follow_up()`, `compact()`, `wait_for_idle()`,
`abort()`, and `dispose()`. Run inspection helpers live in `one.core.sdk`: `run_tree_page`,
`run_history_page`, `cancel_run`.

JSON output
Machine-readable session messages plus a bounded `run` object; complete tool and MCP results
stay in session evidence sidecars.

RPC protocol
JSON-lines commands (`prompt`, `steer`, `follow_up`, `get_state`, `wait_for_idle`, `abort`,
`get_protocol_info`) answered by streamed event frames. `protocolVersion` describes framing only
and is separate from the ONE version reported as `oneVersion`.

Link the portal pages for each surface (`/docs/library/runs/`, `/docs/library/architecture/`,
`/docs/guides/automation-rpc/`).

FONE service (`services/fone`)
Present it as the way to reach ONE over HTTP: a FastAPI + SQLite service that spawns
`one --mode rpc` workers and exposes an async job API — `POST /v1/sessions`,
`POST /v1/sessions/{session_id}/prompts` (`message`, optional `Idempotency-Key`, `202` with
`job_id`), `GET /v1/jobs/{job_id}` (`include_transcript`), `GET /v1/jobs/{job_id}/events`
(SSE), `POST /v1/jobs/{job_id}/abort`, session `steer` / `follow-up` / `abort`, attachments,
`/health`, `/ready`, `/metrics`. Bearer keys come from `FONE_API_KEYS`; Docker Compose
publishes `127.0.0.1:8080` by default. FONE is a separate package with its own version and it
never imports ONE — the only shared contract is the JSON-lines RPC frame shape.

Truthfulness rule: FONE is self-hosted. The repository publishes no public hosted FONE
endpoint, so the landing page must not advertise a shared API URL, a free tier, or a
sign-up; describe the local or self-hosted deployment instead.

---

## 5b. Execution shapes

Show how one agent scales, without inventing capabilities:

Single agent
One session, one loop: plan, tool use, verification, report. Step limits (`tools.maxSteps`)
and the shared `runBudget` are captured when a run starts.

Main agent + subagents
`spawn_subagent` delegates a bounded subtask to an isolated child session with its own
`preset`, `model`, `tools`, and `mcp_servers`; the child's capabilities are intersected with
the parent ceiling and tool policy. Subagents never face the human directly — their questions
travel back through the main agent.

Task DAG orchestration
`task_graph_create`, `task_graph_status`, `task_graph_replan`: a durable acyclic graph of at
most 64 tasks with dependencies, priorities, and per-task attempts, persisted beside the
session as `<session>.jsonl.tasks`. A deterministic scheduler (no model calls) orders ready
tasks, running and completed tasks stay immutable during replan, and `ready`, `blocked`,
`blocked_by_failure`, `blocked_by_condition`, `blocked_waiting_input` are derived views.
Main Agent only.

Keep the limits honest (`subagents.maxConcurrent`, `subagents.maxDepth`, 1-5 attempts, max 64
tasks) and link `/docs/library/task-graph/` and `/docs/library/presets/`.

---

## 6. Terminal showcase

Create or improve a visually strong full-width terminal section.

Example scenario:

```bash
$ one run "find the bug causing the failing parser tests and fix it"

one
├─ Inspecting repository
├─ Running targeted tests
├─ Found regression
├─ Applying patch
├─ Running tests
│  └─ tests passed
└─ Verifying diff

✓ Goal completed

Fixed the issue and verified the result.
```

Use tasteful animation:

* line-by-line appearance
* cursor blink
* status progression

Respect `prefers-reduced-motion`.

Do not make animations interfere with reading.

Do not fabricate exact test counts or file paths unless they correspond to a real example from the repository.

---

## 7. Control and safety

Because this is an autonomous terminal agent, explicitly address trust and control.

Create a section such as:

“Autonomy with a human in the loop.”

Explain:

* cooperation/approval mode
* steering
* aborting
* explicit tool visibility
* trusted repository considerations

Do not claim that the tool is sandboxed.

The repository explicitly distinguishes approval gates from a security sandbox, so the website must preserve that distinction.

Include a concise warning that extensions and MCP servers may execute with the user's permissions and users should only enable trusted configurations.

Keep this section factual rather than alarming.

---

## 8. Open ecosystem

Show how `one` integrates with developer workflows.

Possible visual:

```text
              ┌── OpenAI
              ├── Anthropic
              ├── Gemini
one ──────────├── Ollama
              ├── llama.cpp
              ├── MCP
              └── Skills / Extensions
```

Keep the graphic clean and responsive.

---

## 9. Installation / Quick start

Make this highly actionable.

Primary path:

```bash
pip install one-agent
```

Then:

```bash
export OPENAI_API_KEY=sk-...
one run "summarize README.md" --provider openai --model <model>
```

Also show source installation in a secondary expandable area:

```bash
git clone https://github.com/noxgle/one.git
cd one
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
one --help
```

Add copy buttons.

Also show a local-model path next to the hosted one, because the repository states that
`llama.cpp` and `ollama` need no API key. Keep the hosted example’s key as an obvious
placeholder, never a real credential.

Do not hardcode a model name as “recommended” unless the repository explicitly recommends it.

If equivalent installation content already exists, verify and update it rather than creating redundant blocks.

---

## 10. Open-source section

Emphasize:

* open source
* MIT license
* Python
* GitHub-native development
* community contributions

CTA:
“Explore the source”

Secondary:
“Read the docs”

Mention that the project is currently Alpha / `0.1.x`.

Do not hide its maturity status.

Instead frame it cleanly:

“Currently in alpha. APIs and tool contracts may evolve.”

---

## 11. Built or updated by one

Add a dedicated, compact section showing that the website itself is an example of `one` performing real work.

If this task created the website, possible heading:

“This page was built by one.”

Supporting text:

“The autonomous terminal agent described above was also used to design and implement this website.”

If this task updated an existing website, use accurate wording such as:

“This page was updated by one.”

Supporting text:

“The autonomous terminal agent described above was used to improve this website.”

Do not claim that `one` originally created an existing website unless you can verify that.

Underneath it, render verified runtime metadata.

For example:

```text
agent       one
provider    <detected-provider>
model       <detected-model>
repository  noxgle/one
task        landing page
```

Only include metadata that can be verified.

If possible, derive the model/provider information automatically during the task. The current page renders it inline in the footer runtime line (`agent … · model: … · provider: … · updated …`); there is no generated data or config file today. Do not add a generated config file or a fetch step unless it is actually implemented and verified — an unused file or a broken request is worse than inline text.

For example:

```json
{
  "agent": "one",
  "provider": "...",
  "model": "...",
  "action": "updated"
}
```

Possible values for `action`:

* `built`
* `updated`

The exact implementation is up to you.

Avoid leaking:

* API keys
* tokens
* credential paths
* private configuration
* session contents
* unrelated environment variables
* personally identifiable information

Only expose safe descriptive metadata such as:

* agent name
* provider name
* model identifier
* whether the page was built or updated

This section should function as subtle product proof:

`one worked on the page about one.`

---

## 12. Final CTA

Strong minimal closing section.

Possible copy:

“Your next task starts with one command.”

```bash
pip install one-agent
```

Buttons:
“Get started”
“GitHub”

---

## 13. Footer

Include:

* GitHub
* Documentation → `https://one.noxgle.com/docs/`
* Changelog
* Contributing
* Security
* MIT License

Also include a subtle attribution.

If this is a new website:

`Built by one · <actual model if reliably detected>`

If this is an existing website that was updated:

`Updated by one · <actual model if reliably detected>`

Keep it minimal.

# UX requirements

The website must:

* work perfectly on desktop and mobile
* have excellent responsive behavior
* have semantic HTML
* meet WCAG-conscious contrast standards
* support keyboard navigation
* have visible focus states
* respect `prefers-reduced-motion`
* avoid layout shifts
* load quickly
* avoid unnecessary dependencies
* use smooth but restrained interactions
* provide copy-to-clipboard behavior for commands
* make every copy button copy the full visible code text of its block; nested markup must not
  silently produce an empty clipboard payload (`innerText`/`textContent` of the block, not only
  direct child text nodes), and the behavior must be checked in a real browser
* use anchored navigation
* include proper hover/focus states
* have polished mobile navigation

# Technical requirements

First inspect the existing repository and determine whether a web stack already exists.

If there is an existing frontend stack:

* integrate with it,
* preserve its architecture,
* reuse its dependencies,
* avoid unnecessary framework migration,
* update the current page instead of recreating everything.

If there is no existing landing-page application, choose a lightweight, maintainable setup appropriate for a static project website.

Preferred implementation characteristics for this page:

* one static HTML file with inline CSS custom properties and small vanilla JavaScript
* no framework, bundler, package manager, build step, or server runtime
* no external runtime dependencies beyond the Google Fonts stylesheet already in use
* semantic HTML, responsive CSS with explicit breakpoints, `prefers-reduced-motion` support
* everything the deployment uploads must already be static files in `landing_page/`

A build-based frontend is not the current design of this page. Do not introduce TypeScript,
React, Next.js, Vite, or Tailwind here without an explicit decision and a plan to keep
`landing_page/deploy.py` uploading plain static files. `website/` is the separate Astro +
Starlight documentation portal; it is not the landing page and must not be turned into one.

Do not create a new frontend directory or a parallel landing application. The landing page
lives only in `landing_page/`.

# SEO and metadata

Add or update:

* meaningful `<title>`
* meta description
* Open Graph metadata
* Twitter/X card metadata
* favicon if an appropriate project asset exists; `landing_page/favicon.svg` is uploaded today
* canonical metadata if a canonical deployment URL is known; the known production origin is
  `https://one.noxgle.com/` and the page carries `<link rel="canonical" href="https://one.noxgle.com/">`
* Open Graph image only when a real, deployed image asset exists; do not point `og:image` at a
  path that is not uploaded
* keep `preconnect` origins such as `fonts.googleapis.com` and `fonts.gstatic.com` as connection
  hints, not as links to validate with page-status checks

Suggested SEO positioning:

“one — autonomous terminal agent”

Description should mention:

“An open-source autonomous Python terminal agent that can plan, use tools, execute tasks, verify work, and integrate with multiple AI providers.”

Do not invent the production domain if none exists.

If SEO metadata already exists, update it carefully rather than duplicating tags.

# Copywriting rules

Write the website in English.

Audience:

* software engineers
* AI engineers
* CLI power users
* open-source developers
* teams experimenting with coding agents

Use short, confident technical copy.

Prefer concrete capabilities over marketing adjectives.

Bad:

“Revolutionize your development workflow with next-generation AI.”

Good:

“Give `one` a task. It plans the work, uses tools, verifies the result, and reports back.”

Bad:

“Unlimited extensibility.”

Good:

“Connect MCP servers, extensions, and reusable skills.”

Every meaningful technical claim should be traceable to the repository.

# Important accuracy constraints

Do NOT:

* fabricate benchmark results
* fabricate GitHub stars
* fabricate contributors
* fabricate companies using the project
* fabricate testimonials
* fabricate performance numbers
* imply stable APIs when the project is alpha
* imply sandboxing where there is none
* invent integrations
* invent subagent, preset, or Task DAG behavior that is not present in the tool schemas,
  `one/core/settings_manager.py` defaults, or `website/src/content/docs/`
* imply unlimited parallelism, unlimited subagent depth, or an always-on background worker pool
* present a hosted public FONE API, tier, or sign-up when the repository only ships a
  self-hosted service
* present a working-tree version bump as a released product version
* claim Windows support beyond what the current repository says
* use outdated commands
* guess which AI model generated the website
* derive the active model from README example commands
* expose secrets or credentials while detecting runtime metadata
* claim that `one` built an existing website if it only updated it
* replace an existing website without first understanding why

Read the current repository and use the latest documented CLI syntax.

# Design details

Use generous whitespace.

Use monospace typography selectively for:

* commands
* terminal output
* labels
* code
* small UI annotations

Use a strong sans-serif for body/headings.

Keep line lengths readable.

Use subtle separators instead of wrapping everything in cards.

Terminal components should look credible:

* sensible spacing
* realistic command prompts
* restrained syntax highlighting
* no fake macOS chrome unless it meaningfully improves presentation

Animations should be subtle:

* terminal sequence
* small fade/translate reveals
* hover transitions
* maybe a moving status indicator

Avoid scroll-jacking.

If the existing website already has established components and motion patterns, reuse them where suitable.

# Deliverable

Do not stop at a mockup or description.

Implement the complete landing page or update the existing landing page.

Before implementation:

1. Inspect the repository.
2. Determine whether a website already exists.
3. Identify the existing frontend stack.
4. Identify the deployment/build setup.
5. Decide whether the task requires:

   * updating the existing site, or
   * creating a new one.
6. Prefer updating an existing suitable site.

After implementation:

1. Serve the page locally with a temporary static server and open it in a real browser. There is no build step for this page.
2. Validate the HTML mechanically: balanced tags, no orphaned or unclosed sections, one `<h1>`, and no leftover partial edits. Fix every error found.
3. Check the page at desktop and mobile widths, including 375px.
4. Click every navigation anchor and every copy button in the browser: anchors must resolve to existing sections and copy buttons must copy the visible code text.
5. Check accessibility basics: contrast, visible focus states, keyboard access, and `prefers-reduced-motion`.
6. Verify all commands and technical claims against the repository.
7. Determine the actual provider/model used by the current `one` execution using reliable runtime metadata.
8. Add safe provider/model metadata to the “Built by one” or “Updated by one” section.
9. Verify that no credentials, tokens, paths, or private runtime data were exposed.
10. Remove placeholder content.
11. Remove unused CSS rules, dead markup, and orphaned helper functions.
12. Confirm the displayed version matches the version rule above and is identical in every place it appears.
13. Run the repository checks that protect this page: `bash -n landing_page/deploy.sh`, `.venv/bin/python -m pytest -q tests/test_landing_deploy.py`, and `git diff --check`.
14. Preserve existing deployment configuration unless modification is required.
15. Verify that existing routes and important links still work: each published link must return HTTP 200 and contain the expected article; preconnect origins are connection hints, not links.
16. Summarize the files created or changed.

In the final task report, explicitly state:

* whether an existing website was found,
* whether you updated an existing website or created a new one,
* which existing sections/components were preserved,
* which sections/components were changed,
* which AI provider was detected,
* which AI model was detected,
* where that information came from,
* whether the model/provider information was embedded into the landing page,
* whether the page displays `Built by one` or `Updated by one`,
* which version string is displayed and why that value is the defensible one,
* whether the local static page renders without any build step and without browser console errors.

The finished result should look ready to publish, not like an AI-generated prototype.

Before completing, perform one final visual and technical pass and ask:

* Does the hero explain `one` in under 10 seconds?
* Does this look like a serious developer tool?
* Are terminal examples believable?
* Is the page visually distinctive without becoming noisy?
* Does every technical claim match the actual repository?
* Is the primary path to installation obvious?
* If a website already existed, was it improved rather than unnecessarily replaced?
* Were existing working components preserved where appropriate?
* Does the page clearly and tastefully communicate that it was built or updated by `one`?
* Is the displayed model/provider actually the one used for this task?
* Is runtime metadata shown without exposing sensitive information?
* Does the page still work well at 375px width?
* Does the page render correctly from the static file alone, with no build step and no console errors?

If any answer is “no”, improve it before finishing.

# Deployment

After implementation is complete and all changes are verified:

1. For a landing-only update, run the deployment script from the repository root:

   ```bash
   ./landing_page/deploy.sh --landing
   ```

2. The script reads credentials from ignored `landing_page/.env` and uploads only
   the selected static landing assets. Never print credentials or include `.env`
   in uploads. See `website/README.md` and `landing_page/deploy.env.example` for
   configuration and transport requirements. Do not silently disable TLS
   certificate verification or downgrade transport.

   Only when documentation content also changed and its publication is requested,
   use `--docs` (documentation only) or `--all` (both). Those options build the
   portal locally, check links, then upload static `website/dist/` files.
   `--dry-run` prepares and lists files without contacting the deployment server,
   but a docs build may still reach npm.

   Be explicit about what publishing does and does not do: it uploads only the selected files,
   it is not atomic, it keeps no backup, and it does not remove stale remote files, so a failed
   run can leave a partial site. It also does not regenerate the generated documentation
   inventories: run `scripts/generate_docs_reference.py` separately when CLI, settings, or tool
   inventories must change. Publishing uploads whatever the working tree currently contains, so
   before a real publish review `git diff --stat` for unrelated edits from other sessions and
   confirm the version and date strings. A real deployment requires the human’s authorization
   for that specific publish.

3. Verify the deployed page loads correctly at `https://one.noxgle.com/`:

   ```bash
   curl -sI https://one.noxgle.com/
   ```

4. Confirm an HTTP 200 response (HTTP/1.1, HTTP/2 or HTTP/3) and prove the published bytes are
   the bytes you produced by comparing size and checksum:

   ```bash
   curl -s https://one.noxgle.com/index.html | md5sum
   md5sum landing_page/index.html
   ```

   Then verify the deployed content reflects the update and check the landing's documentation
   links: `https://one.noxgle.com/docs/` and
   `https://one.noxgle.com/docs/library/quickstart/`. Do not rely solely on a
   `Last-Modified` header to prove the correct content was deployed.

5. Report whether the deployment was successful in the final task report, including the verified
   size and checksum and the version string that is now live.
