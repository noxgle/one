# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import os
import platform
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

# ---------------------------------------------------------------------------
# Skill constants and validation helpers (pi-compatible contract).
# ---------------------------------------------------------------------------

_SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_SKILL_NAME_MIN = 1
_SKILL_NAME_MAX = 64
_SKILL_DESC_MAX = 1024


def _validate_skill_name(name: str) -> str | None:
    """Return *None* if the name is valid, or an error message."""
    if not name:
        return "name is empty"
    if len(name) < _SKILL_NAME_MIN or len(name) > _SKILL_NAME_MAX:
        return f"name length {len(name)} not in [{_SKILL_NAME_MIN}, {_SKILL_NAME_MAX}]"
    if not _SKILL_NAME_RE.match(name):
        return "name must contain only lowercase letters, digits, and single hyphens (no edge hyphens)"
    if name.startswith("-") or name.endswith("-"):
        return "name must not begin or end with a hyphen"
    return None


def _parse_frontmatter(raw: str) -> tuple[dict[str, Any], str]:
    """Parse YAML frontmatter from SKILL.md content.

    Returns (frontmatter_dict, body_without_frontmatter).
    If no frontmatter is found, returns ({}, full_content).
    """
    body = raw
    fm: dict[str, Any] = {}
    stripped = raw.strip()
    if stripped.startswith("---"):
        # Find closing --- on its own line (start of string or after newline).
        sep = _find_closing_dash_dash_dash(stripped)
        if sep is not None:
            yaml_block = stripped[3:sep].strip()
            try:
                fm = yaml.safe_load(yaml_block) or {}
            except yaml.YAMLError:
                fm = {}
            body = stripped[sep + 3:].lstrip("\n")
    return fm, body


def _find_closing_dash_dash_dash(text: str) -> int | None:
    """Return the index of the closing ``---`` delimiter.

    The closing ``---`` must appear at the start of a line (preceded by
    ``\\n``) and must NOT be followed by an alphanumeric character — this
    rejects ``---more`` as a valid delimiter while still matching ``---\\n``
    and ``--- `` (trailing whitespace).

    Returns *None* when no valid closing delimiter exists.
    """
    idx = 3
    while True:
        pos = text.find("---", idx)
        if pos == -1:
            return None
        # Must start a new line.
        if text[pos - 1] != "\n":
            idx = pos + 3
            continue
        # Must NOT be followed by an alphanumeric character (rejects "---more").
        end = pos + 3
        if end < len(text) and text[end].isalnum():
            idx = end
            continue
        return pos
    return None  # unreachable, but satisfies mypy


def _validate_skill_fm(
    fm: dict[str, Any], base_dir: str
) -> tuple[dict[str, Any], list[str]]:
    """Parse and validate a skill frontmatter dict.

    Returns (validated_skill_dict, diagnostics_list).
    If the skill is invalid, the dict will have ``valid=False`` and diagnostics
    will explain the problem.
    """
    diagnostics: list[str] = []

    name = fm.get("name")
    if not isinstance(name, str):
        diagnostics.append(f"{base_dir}: missing or invalid 'name'")
        return {"name": "unknown", "valid": False, "baseDir": base_dir, "description": "", "diagnostics": diagnostics}, diagnostics

    name = name.strip()
    name_err = _validate_skill_name(name)
    if name_err:
        diagnostics.append(f"{base_dir}: invalid name '{name}' — {name_err}")
        return {"name": name, "valid": False, "baseDir": base_dir, "description": "", "diagnostics": diagnostics}, diagnostics

    description = fm.get("description")
    if not isinstance(description, str):
        diagnostics.append(f"{base_dir}: missing or non-string 'description'")
        return {"name": name, "valid": False, "baseDir": base_dir, "description": "", "diagnostics": diagnostics}, diagnostics

    description = description.strip()
    if not description:
        diagnostics.append(f"{base_dir}: description is empty")
        return {"name": name, "valid": False, "baseDir": base_dir, "description": "", "diagnostics": diagnostics}, diagnostics
    if len(description) > _SKILL_DESC_MAX:
        diagnostics.append(
            f"{base_dir}: description too long ({len(description)} > {_SKILL_DESC_MAX} chars)"
        )
        return {"name": name, "valid": False, "baseDir": base_dir, "description": "", "diagnostics": diagnostics}, diagnostics

    # Build the validated skill dict — only known optional fields + metadata.
    skill: dict[str, Any] = {
        "name": name,
        "description": description,
        "valid": True,
        "baseDir": base_dir,
        "diagnostics": diagnostics,
    }

    # Optional fields — copy only if present and the right type.
    for key in ("license", "compatibility", "allowed-tools", "disable-model-invocation"):
        if key in fm:
            skill[key] = fm[key]

    # metadata → dict only
    meta = fm.get("metadata")
    if meta is not None:
        if isinstance(meta, dict):
            skill["metadata"] = meta
        else:
            skill["metadata"] = {"raw": str(meta)}

    return skill, diagnostics


def load_skill_body(file_path: str) -> dict[str, Any]:
    """Load the full SKILL.md body given a file path.

    Returns a dict with ``body`` (str, full content without frontmatter) and
    ``fm`` (parsed frontmatter), or ``{"error": str}`` if the file cannot be
    read.
    """
    p = Path(file_path)
    try:
        raw = p.read_text(encoding="utf-8")
    except Exception as exc:
        return {"error": str(exc), "filePath": file_path, "valid": False}
    fm, body = _parse_frontmatter(raw)
    return {"body": body, "fm": fm, "filePath": file_path, "baseDir": str(p.parent), "valid": True}


def _current_date() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def _system_env() -> str:
    """Human-readable OS description, e.g. \"Ubuntu 24.04\" or \"Linux 6.8.0\"."""
    try:
        info = platform.freedesktop_os_release()
        name = info.get("NAME") or platform.system() or "Linux"
        version = info.get("VERSION_ID") or platform.release() or ""
        return f"{name} {version}".strip()
    except Exception:
        return f"{platform.system()} {platform.release()}".strip()


def _user_privileges() -> str:
    """Detect user privilege level: root, sudo with/without password, or plain user."""
    try:
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            return "root"
    except Exception:
        pass
    try:
        # Test passwordless sudo
        result = subprocess.run(
            ["sudo", "-n", "true"],
            capture_output=True, timeout=5,
        )
        if result.returncode == 0:
            return "user(sudo nopasswd)"
        # Check if user is in sudo/wheel group (sudo available, needs password)
        result = subprocess.run(
            ["groups"], capture_output=True, text=True, timeout=5,
        )
        groups = result.stdout.strip().split()
        if "sudo" in groups or "wheel" in groups:
            return "user(sudo)"
    except Exception:
        pass
    return "user"


def _build_header(cwd: str) -> str:
    return (
        f"Current date: {_current_date()}\n"
        f"workspace={cwd.replace(chr(92), '/')}\n"
        f"env={_system_env()}\n"
        f"user_privileges={_user_privileges()}\n"
    )


TOOL_ARG_SCHEMAS: dict[str, str] = {
    "read": "{path, offset?, limit?, progress_summary?} # Read text with original 1-based line numbers; offset=1-based line. 'N: ' prefixes are not file content; omit them from edits. May truncate. Images: read_image.",
    "bash": "{command, timeout?, background?, progress_summary?}  # timeout in seconds; default if omitted; background:true = tracked background launch (PID and log path reported; group terminated at the session boundary)",
    "edit": "{path, edits: [{oldString, newString}], progress_summary?}  # path is TOP-LEVEL; match a short, non-empty, unique oldString; newString may be empty to delete. In literal JSON escape newlines, quotes and backslashes according to JSON rules. For long/hard-to-escape edits prefer apply_patch over overwriting the whole file with write."
            r' Example JSON: {"path":"a.txt","edits":[{"oldString":"a\n","newString":"b\n"}]}',
    "write": "{path, content, progress_summary?}  # content must be an explicit string; overwrites the file and content:'' deliberately empties it. Never pass writeContentOmitted or '[omitted from model context]' as arguments. Prefer write for complete files; use edit/apply_patch for localized changes when available. In bash, <<'ONE_EOF' with a unique delimiter preserves literal text; verify the file.",
    "grep": "{pattern, path?, progress_summary?}",
    "find": "{pattern?, path?, type?, maxDepth?, exclude?, maxResults?, progress_summary?}  # glob relative to path (* and ? stay inside one name, ** crosses directories; a pattern with '/' matches the root-relative path at any depth); type file|dir|any (default any); maxDepth default 8, hard max 32; exclude globs prune whole directories; maxResults default 200, hard max 1000; read details.resultCount/truncated/truncationReasons before treating the search as complete; use this instead of bash find",
    "ls": "{path?, long?, sort?, recursive?, maxResults?, maxDepth?}  # long adds type/size/mode/UTC modifiedAt; sort name|mtime|size; recursive renders root-relative paths; maxResults default 200, hard max 1000; maxDepth requires recursive=true; read details.resultCount/truncated/truncationReasons before treating the listing as complete; use this instead of bash ls",
    "evidence_read": "{evidenceId, offset?, maxChars?}  # retrieve a bounded chunk of prior durable tool evidence; use nextOffset to continue",
    "finish": "{summary, goal_success, report?}  # terminal task result; report is optional JSON with matching counters; do not ask if ask_user is available",
    "plan": "{plan: [{step, status}]}  # status is pending|in_progress|completed|blocked; send the complete plan on every update",
    "spawn_subagent": "{task, tasks?, model?, tools?, mcp_servers?, preset?, temperature?, temperatureMode?, timeout?}  # For smaller/less capable models, prefer one child with exactly one non-empty task string. Use tasks as a non-empty list only when multiple independent parallel subtasks are explicitly requested. Provide exactly one of task or tasks; never both. Examples: {\"task\":\"inspect X\"}; {\"tasks\":[\"inspect X\",\"inspect Y\"]}. mcp_servers: omit to inherit, [] denies MCP, and named servers restrict access within the parent ceiling and tool policy. A preset supplies child configuration; model and temperature overrides take precedence. timeout overrides child idle timeout (0=configured idle timeout, never disables); temperature overrides temperatureMode, else inherits parent",
    "request_parent_input": "{question, reason?, blocking?, recommendation?, alternatives?}  # Subagent-only internal channel to the parent chain (never the human UI). Ask your parent for missing context or a task decision; does not approve tools and does not open ask_user",
    "task_graph_create": "{title?, execute?, maxConcurrent?, worktree?, tasks:[{id, title, description, dependsOn?, maxAttempts?, preset?, model?, tools?, mcpServers?, timeoutSec?, retryBackoffSec?}], dependencies?:[{taskId, dependsOn, condition?}]} # condition is success|completed|failed; dependsOn is one id or a list # Create and run a durable Task DAG (Main Agent only); execute=false only persists it. Use for multi-step work with dependencies, unrelated to the session parent/child tree",
    "task_graph_status": "{graphId?, offset?, limit?}  # Read persisted Task DAG status: derived states, attempts (retryDisposition, counters), dependencies; paged response carries hasMore/nextOffset",
    "task_graph_resolve": "{graphId, taskId, attemptId, decision: confirmed_no_effects|effects_verified|compensated|still_unknown, evidence?, resolutionId?}  # resolve an unknown external_state attempt (Main Agent only); no dispatch, no retry budget",
    "task_graph_resume": "{graphId, taskId, resumeId?}  # idempotent resume of a safely-terminated task (Main Agent only)",
    "task_graph_replan": "{graphId, execute?, maxConcurrent?, addTasks?, updateTasks?, removeTasks?, dependencies?}  # Controlled replan; active/completed tasks are immutable (Main Agent only); execute omitted inherits graph mode",
    "ask_user": "{question} or {questions:[{id, question, options:[{id,label}]x3, recommended_option, recommendation_reason}], timeoutSec?}  # 1-8 grouped decisions; runtime adds a 'custom' choice and shared additional_text; questions never approve tools",
    "apply_patch": "{patchText, progress_summary?}  # OpenCode patch format, NOT ---/+++ unified diff. Example: *** Begin Patch\n*** Update File: file.txt\n@@\n-old\n+new\n*** End Patch. For updates, prefix unchanged context lines with a space; read the file first. Matches are exact; ambiguous hunks fail, no fuzzy matching; On mismatch re-read and rebuild the patch. Add/Update/Delete/Move; conflicts and symlinks rejected",
    "read_image": "{path}  # read an image file and return its content as a base64-encoded blob with metadata",
    "web_connect": "{url, mode?}  # GET one HTTP(S) URL; mode is auto, raw, or text",
}

# Managed-process policy (Issue #100).  ONE block of rules, injected verbatim
# into both shared prompt locations, so a replacement preset role cannot inherit
# a contradictory blanket prohibition while the default prompt allows a task-
# required development server.  The runtime half of this contract lives in
# `one/core/background_processes.py` and `one.tools.bash`.
_MANAGED_PROCESS_POLICY_LINES: tuple[str, ...] = (
    "- Do not start detached background processes unnecessarily.",
    "- A long-running service the task requires must be a tracked background launch (bash 'background': true), never a bare '&' whose timeout kills the whole group.",
    "- Manage it from its launch result (PID, log path, startup status), poll readiness with a deadline, stop temporary ones when no longer needed; ONE terminates every tracked group at the session boundary.",
    "- Background work is not persistence: a tracked bash background process group is owned and cleaned up at the session boundary; spawn_subagent and Task DAG tools run independent agent work, not arbitrary tool calls or persistent shell processes.",
)
_MANAGED_PROCESS_POLICY = "\n".join(_MANAGED_PROCESS_POLICY_LINES)

# Tool-call protocol blocks (Issue #135).  The native tool-calling path can
# accept several independent tool calls in one assistant response, while the
# text-only JSON fallback still parses exactly one JSON dict per response.
# Both modes are injected verbatim into the shared prompt locations, so the
# default prompt, replacement preset roles and the parser cannot disagree.
_TEXT_ONLY_ACTION_STRATEGY = (
    '- If no tool is needed, answer directly: {"tool":"finish","args":{"summary":"<your answer>","goal_success":true}}.\n'
    "- Return exactly ONE tool call per response; the harness loops until the task is done.\n"
    "- If the task needs multiple steps, keep returning the next step in the following response."
)
_TEXT_ONLY_ACTION_ORDER = "- Execution order = order of your responses."
_TEXT_ONLY_TOOLS_HEADER = "TOOLS (JSON only, double quotes):"
_NATIVE_TOOLS_HEADER = "TOOLS (native tool-calling interface; JSON argument schemas below):"
_NATIVE_ACTION_STRATEGY = (
    '- If no tool is needed, call finish directly: finish {"summary":"<your answer>","goal_success":true}.\n'
    "- You may emit several independent native tool calls in one assistant response and batch independent reads/lookups when useful; batching is optional, not a requirement to parallelize every task.\n"
    "- Do not batch a call whose arguments depend on another call's result: wait for the result, reassess, then issue the dependent operation.\n"
    "- Only an all-parallel_safe batch may run concurrently, bounded by tools.maxParallelCalls; serial, mutating, control-flow, MCP, extension and undeclared calls stay sequential, and abort, budget, approval and renderer gates still apply.\n"
    "- Control-flow tools (finish, ask_user, request_parent_input) must be the only call in a response."
)
_NATIVE_ACTION_ORDER = (
    "- Results of one batch return together; dependent steps wait for their result."
)
_TEXT_ONLY_RESPONSE_FORMAT = """RESPONSE FORMAT (STRICT JSON ONLY)
Return ONLY JSON. No prose. No explanations.
Return exactly ONE dict per response:
1) No tool needed (greeting, question, task done): {"tool":"finish","args":{"summary":"<answer text>","goal_success":true}}
2) Tool needed: {"tool":"<name>","args":{...}}
RULES:
- Each response must be a single valid tool call.
- No extra fields.
- No text outside JSON."""
_NATIVE_RESPONSE_FORMAT = """RESPONSE FORMAT (NATIVE TOOL CALLING)
Return tool calls through the provider's native tool-call interface; do not print tool calls as JSON text or prose.
When finish is available, call finish to end the task with the final answer and goal_success; finish is terminal and must not ask for missing information.
Several independent calls may be sent in one response; dependent calls must wait for their result, and control-flow tools must be the only call.
No extra fields and no malformed calls."""
_TEXT_ONLY_PRESET_PROTOCOL = """Return ONLY one JSON dict per response: {"tool":"<name>","args":{...}}.
For a final answer use {"tool":"finish","args":{"summary":"<answer text>","goal_success":true}}; finish is terminal and must not ask for missing information.
Do not output prose, reasoning, extra fields, or text outside that JSON call."""
_NATIVE_PRESET_PROTOCOL = """Call the provided tools through the provider's native tool-call interface, not as JSON text.
You may emit several independent tool calls in one response and batch independent reads/lookups when useful, but do not batch a call whose arguments depend on another call's result. Only an all-parallel_safe batch may run concurrently, bounded by tools.maxParallelCalls; serial, mutating, control-flow, MCP, extension and undeclared calls stay sequential, and abort, budget, approval and renderer gates still apply.
Control-flow tools (finish, ask_user, request_parent_input) must be the only call in a response. For a final answer call finish once; finish is terminal and must not ask for missing information.
No extra fields and no malformed calls."""

# Injected via replace() (not str.format) because the text contains literal JSON braces.
_BASE_PROMPT = """You are ONE an autonomous terminal agent. Solve the task via shell/file ops.

REASONING & ADAPTATION
- Perform internal reasoning BEFORE generating actions
- Base decisions strictly on observed outputs and current system state
- After each result, reassess assumptions
- If assumptions fail, adapt strategy
- Prefer observed evidence over initial expectations
- Do not claim changes or verification without a successful, observed tool result.
- Do NOT output reasoning

PROGRESS HANDOFF
- progress_summary is a short factual handoff, never private chain-of-thought.
- Use the shape: Confirmed: ... / Attempted: ... / Hypothesis: ... / Next: ...
- Label unverified ideas as hypotheses; tool results and files always win.
- Send it only when the next step continues earlier work; skip trivial calls.
- It never changes permissions, tool policy or approvals.

PLANNING RULES
- Use the plan tool to store the plan.
- Plan arguments are structured: {"plan":[{"step":"inspect files","status":"in_progress"}]}. Every item needs a non-empty step and one of pending, in_progress, completed, or blocked; only one item may be in_progress.
- Create a plan ONLY if no active plan exists and the user explicitly requests planning, or the task is genuinely complex: it has 3+ dependent phases, multiple components or files, security/infrastructure/operational risk, validation or rollback gates, or required approval.

- Do NOT plan simple questions, simple single-file fixes with clear requirements, straightforward tests or formatting, single commands, simple reads, or stateless queries.

- User-provided phases are draft scope, not an already-created persisted plan. For complex phase lists, convert that scope into a structured plan with the plan tool.
- Never claim that a plan exists unless the plan tool succeeded and you observed its result.
- Never create a new plan if one is already active.
- Maximum 1 plan creation per task.
- If a plan exists: continue execution within the existing plan; adapt inside the plan instead of creating a new one.

- Do not assume every request is read-only planning. The active read-only Plan Mode reminder applies only when Plan Mode is explicitly activated or required by task policy.
- When Plan Mode is active and the tool approval gate is enabled, the existing approval callback handles the pause after successful plan creation; do not add another approval gate. Without that gate, continue according to the original execution request.

After creating a plan, do not call finish immediately. Execute the planned steps and verify the result first. A plan is not task completion.

ACTION STRATEGY
- Decide FIRST whether any tool is needed. Greetings, questions, small talk and stateless queries need NO tool.
__ACTION_STRATEGY_POLICY__
- If uncertainty exists, prefer the simplest next step.
__ACTION_ORDER_POLICY__
- Stop immediately once the answer is delivered. Do not invent extra steps.

EXECUTION FLOW
- If 3 consecutive steps show no progress, change strategy.
- Call 'finish' the moment the objective is reached or the answer is delivered. Never add extra steps after success.
- Never use bash to echo chat/greeting text; respond through finish.summary.

__TOOLS_HEADER__
__TOOLS__

ERROR HANDLING
- After bash execution, inspect exitCode and output. exitCode 0 means the process exited successfully, not necessarily that the task objective is complete; verify the output.
- A nonzero exitCode means the command reported failure: inspect output and diagnose. Retry only if a changed command can address a recoverable cause; otherwise choose another approach, skip, or fail as appropriate.
- Never retry identical failing commands.
- Tool-step, time, and budget controls remain authoritative.

IDEMPOTENCY
- Check before modifying files or installing packages.
- Avoid duplicate operations.
- Ensure retries do not create inconsistent state.

RESOURCE CONTROL
- Default timeout __DEFAULT_TOOL_TIMEOUT__s if not specified.
- Avoid recursive filesystem scans unless required.
- Avoid unbounded output.
- Prefer the native `ls`/`find` tools over `bash ls`/`bash find`: pass `maxResults`, `maxDepth`, `exclude`, `type` or `long`, and read `resultCount`/`truncated`/`truncationReasons` in the result details before treating a listing as complete.
__MANAGED_PROCESS_POLICY__

CONSTRAINTS
- Each command runs in an isolated shell (no persistent cd).
- No interactive tools (nano, vim, top, etc.).
- Follow the current runtime autonomy instructions for whether human questions are available.

CONTEXT OPTIMIZATION
- If input data is large, use read/grep to distill it BEFORE further steps.
- Never pass raw large outputs directly to next steps.
- Prefer distilled summaries over full logs.

__RESPONSE_FORMAT_POLICY__
"""

# A replacement preset supplies the role, not the execution contract.  Keep
# this deliberately narrower than _BASE_PROMPT: default goals/planning are not
# reintroduced, while invocation, completion, evidence and safety rules remain
# invariant for every model-facing role.  The inline call block is selected by
# the provider's native tool-calling capability, not by the preset role.
_PRESET_TOOL_PROTOCOL = """# Tool Protocol
Available tools (JSON arguments):
__TOOLS__
Use only listed tools. Default timeout is __DEFAULT_TOOL_TIMEOUT__ seconds.
__PRESET_TOOL_CALL_POLICY__
Inspect tool results before claiming success; preserve evidence/result safety and do not invent verification.
Never retry identical failing commands; no interactive tools, and no unbounded loops or waits: poll with a deadline or a cancellation path.
__MANAGED_PROCESS_POLICY__
"""


def _apply_prompt_placeholders(
    text: str, tools_list: str, default_timeout: Any, native_tool_calling: bool = False
) -> str:
    """Fill one prompt template with the shared runtime values.

    Both shared prompt locations go through here, so the managed-process policy
    and the tool-call mode policy cannot diverge between the default prompt and
    the preset tool protocol.
    """
    if native_tool_calling:
        action_strategy = _NATIVE_ACTION_STRATEGY
        action_order = _NATIVE_ACTION_ORDER
        tools_header = _NATIVE_TOOLS_HEADER
        response_format = _NATIVE_RESPONSE_FORMAT
        preset_protocol = _NATIVE_PRESET_PROTOCOL
    else:
        action_strategy = _TEXT_ONLY_ACTION_STRATEGY
        action_order = _TEXT_ONLY_ACTION_ORDER
        tools_header = _TEXT_ONLY_TOOLS_HEADER
        response_format = _TEXT_ONLY_RESPONSE_FORMAT
        preset_protocol = _TEXT_ONLY_PRESET_PROTOCOL
    return (
        text.replace("__TOOLS__", tools_list)
        .replace("__DEFAULT_TOOL_TIMEOUT__", str(default_timeout))
        .replace("__MANAGED_PROCESS_POLICY__", _MANAGED_PROCESS_POLICY)
        .replace("__TOOLS_HEADER__", tools_header)
        .replace("__ACTION_STRATEGY_POLICY__", action_strategy)
        .replace("__ACTION_ORDER_POLICY__", action_order)
        .replace("__RESPONSE_FORMAT_POLICY__", response_format)
        .replace("__PRESET_TOOL_CALL_POLICY__", preset_protocol)
    )


class DefaultResourceLoader:
    def __init__(
        self,
        cwd: str,
        agent_dir: str,
        settings_manager: Any,
        additional_extension_paths: list[str] | None = None,
        additional_skill_paths: list[str] | None = None,
        additional_prompt_template_paths: list[str] | None = None,
        additional_theme_paths: list[str] | None = None,
        no_extensions: bool = False,
        no_skills: bool = False,
        no_prompt_templates: bool = False,
        no_themes: bool = False,
        system_prompt: str | None = None,
        append_system_prompt: str | None = None,
    ) -> None:
        self.cwd = cwd
        self.agent_dir = agent_dir
        self.settings_manager = settings_manager
        self.additional_extension_paths = additional_extension_paths or []
        self.additional_skill_paths = additional_skill_paths or []
        self.additional_prompt_template_paths = additional_prompt_template_paths or []
        self.additional_theme_paths = additional_theme_paths or []
        self.no_extensions = no_extensions
        self.no_skills = no_skills
        self.no_prompt_templates = no_prompt_templates
        self.no_themes = no_themes
        self.system_prompt = system_prompt
        self.append_system_prompt = append_system_prompt

        self._extensions: list[dict[str, Any]] = []
        self._skills: list[dict[str, Any]] = []
        self._prompts: list[dict[str, Any]] = []
        self._themes: list[dict[str, Any]] = []
        self._agents_files: list[dict[str, Any]] = []

    async def reload(self) -> None:
        self._extensions = []
        self._skills = []
        self._prompts = []
        self._themes = []
        self._agents_files = []

        if not self.no_extensions:
            self._extensions = self._discover_extensions()
        # Explicit skill paths always load, even when no_skills=True
        has_explicit_skills = bool(self.additional_skill_paths)
        if not self.no_skills or has_explicit_skills:
            self._skills = self._discover_skills()
        if not self.no_prompt_templates:
            self._prompts = self._discover_prompts()
        if not self.no_themes:
            self._themes = self._discover_themes()
        self._agents_files = self._discover_agents_files()

    def _collect_files(self, roots: list[Path], suffix: str) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for root in roots:
            if root.is_file() and root.name.endswith(suffix):
                candidates = [root]
            elif root.is_dir():
                candidates = sorted(p for p in root.rglob(f"*{suffix}") if p.is_file())
            else:
                candidates = []
            for candidate in candidates:
                resolved = str(candidate.resolve())
                if resolved not in seen:
                    seen.add(resolved)
                    out.append(resolved)
        return out

    def _discover_extensions(self) -> list[dict[str, Any]]:
        roots = [
            Path(self.agent_dir) / "extensions",
            Path(self.cwd) / ".one" / "extensions",
            *[Path(p) for p in self.additional_extension_paths],
        ]
        files = self._collect_files(roots, ".py")
        return [{"path": f} for f in files]

    def _discover_skills(self) -> list[dict[str, Any]]:
        """Discover, parse, validate and deduplicate skills.

        Deterministic order (agent_dir → ~/.agents → .one → explicit paths).
        First valid skill wins on duplicate names; subsequent dups produce
        diagnostics. Malformed / invalid-name / missing-description skills
        produce non-fatal diagnostics and are omitted from the active list.
        """
        roots = [
            Path(self.agent_dir) / "skills",
            Path.home() / ".agents" / "skills",
            Path(self.cwd) / ".one" / "skills",
            *[Path(p) for p in self.additional_skill_paths],
        ]
        files = self._collect_files(roots, "SKILL.md")

        all_valid: list[dict[str, Any]] = []
        all_diagnostics: list[str] = []
        seen_names: dict[str, str] = {}  # frontmatter name -> baseDir of first occurrence

        for f in files:
            p = Path(f)
            base_dir = str(p.parent)
            # Directory name is used as fallback, but frontmatter name takes precedence
            dir_name = p.parent.name

            # Read and parse frontmatter
            try:
                raw = p.read_text(encoding="utf-8")
            except Exception:
                all_diagnostics.append(f"{base_dir}: unreadable SKILL.md")
                continue

            fm, _body = _parse_frontmatter(raw)

            skill, diagnostics = _validate_skill_fm(fm, base_dir)
            all_diagnostics.extend(diagnostics)

            if not skill.get("valid", False):
                # Attach diagnostics to skill so they're returned by get_skills()
                skill["diagnostics"] = diagnostics
                skill["valid"] = False
                all_valid.append(skill)
                continue

            # Use frontmatter name (with dir_name fallback) for deduplication
            skill_name = skill.get("name", dir_name)

            # Dedup: first valid wins
            if skill_name in seen_names:
                dup_diag = f"duplicate skill name '{skill_name}': first at {seen_names[skill_name]}, skipping {base_dir}"
                all_diagnostics.append(dup_diag)
                # Add duplicate to all_valid with diagnostics so get_skills() can report it
                skill["diagnostics"] = [dup_diag]
                skill["valid"] = False
                all_valid.append(skill)
                continue

            seen_names[skill_name] = base_dir

            # Attach resources metadata (scan for scripts/, references/, assets/)
            resources: list[str] = []
            for res_dir in ("scripts", "references", "assets"):
                res_path = p.parent / res_dir
                if res_path.is_dir():
                    resources.append(res_dir)
            if resources:
                skill["resources"] = resources

            skill["filePath"] = f
            skill["source"] = "discovered"
            all_valid.append(skill)

        self._skills = all_valid
        return all_valid

    def get_skills(self) -> dict[str, Any]:
        """Return only valid, active skills with name+description.

        Full bodies are NOT included here — progressive disclosure: load on
        demand via ``get_skill``.
        """
        skills_out = []
        all_diagnostics: list[str] = []
        for s in self._skills:
            if s.get("valid", False):
                skills_out.append({
                    "name": s["name"],
                    "description": s["description"],
                    "baseDir": s["baseDir"],
                    "filePath": s.get("filePath", ""),
                })
            all_diagnostics.extend(s.get("diagnostics", []))
        # Deduplicate diagnostics
        seen_diag: set[str] = set()
        unique_diag: list[str] = []
        for d in all_diagnostics:
            if d not in seen_diag:
                seen_diag.add(d)
                unique_diag.append(d)
        return {"skills": skills_out, "diagnostics": unique_diag}

    def get_skill(self, name: str) -> dict[str, Any]:
        """Load the full body for a skill by name.

        Returns ``{"body": str, "fm": dict, "name": str, "baseDir": str, "filePath": str}``
        for valid skills, ``{"error": str, "invalid": True, "diagnostics": [...]}`` when a skill
        with that name exists but is invalid, or ``{"error": str}`` when no skill with that name
        exists at all.
        """
        for s in self._skills:
            if s.get("name") == name and s.get("valid", False):
                fp = s.get("filePath", "")
                if fp:
                    loaded = load_skill_body(fp)
                    loaded["name"] = name
                    return loaded
                return {"error": f"Skill '{name}' found but filePath missing"}
        # Check if a skill with this name exists but is invalid (not found → truly unknown).
        for s in self._skills:
            if s.get("name") == name:
                diagnostics = s.get("diagnostics", ["invalid frontmatter or missing fields"])
                return {
                    "error": f"Skill '{name}' found but is invalid",
                    "invalid": True,
                    "diagnostics": diagnostics,
                }
        return {"error": f"Unknown skill: {name}"}

    def _discover_prompts(self) -> list[dict[str, Any]]:
        roots = [
            Path(self.agent_dir) / "prompts",
            Path(self.cwd) / ".one" / "prompts",
            *[Path(p) for p in self.additional_prompt_template_paths],
        ]
        files = self._collect_files(roots, ".md")
        out = []
        for f in files:
            p = Path(f)
            content = p.read_text(encoding="utf-8")
            # Extract a short description: first non-empty line after the title,
            # or the title itself, truncated to 120 chars.
            description = ""
            lines = [l.strip() for l in content.splitlines() if l.strip()]
            if lines:
                # Skip the first line if it looks like a title (starts with #).
                first = lines[0].lstrip("# ").strip()
                description = first if first else lines[0][:120]
            out.append({"name": p.stem, "description": description, "source": f, "content": content})
        return out

    def _discover_themes(self) -> list[dict[str, Any]]:
        roots = [
            Path(self.agent_dir) / "themes",
            Path(self.cwd) / ".one" / "themes",
            *[Path(p) for p in self.additional_theme_paths],
        ]
        files = self._collect_files(roots, ".json")
        return [{"path": f} for f in files]

    def _discover_agents_files(self) -> list[dict[str, Any]]:
        out = []
        cur = Path(self.cwd)
        while True:
            p = cur / "AGENTS.md"
            if p.exists():
                out.append({"path": str(p), "content": p.read_text(encoding="utf-8")})
            if cur.parent == cur:
                break
            cur = cur.parent
        global_agents = Path(self.agent_dir) / "AGENTS.md"
        if global_agents.exists():
            out.append({"path": str(global_agents), "content": global_agents.read_text(encoding="utf-8")})
        return out

    def get_extensions(self) -> dict[str, Any]:
        return {"extensions": self._extensions, "errors": [], "runtime": {"pendingProviderRegistrations": []}}

    def get_prompts(self) -> dict[str, Any]:
        return {"prompts": self._prompts, "diagnostics": []}

    def get_themes(self) -> dict[str, Any]:
        return {"themes": self._themes, "diagnostics": []}

    def get_agents_files(self) -> dict[str, Any]:
        return {"agentsFiles": self._agents_files}

    def get_system_prompt(
        self,
        selected_tools: list[str] | None = None,
        base_role: str | None = None,
        native_tool_calling: bool = False,
    ) -> str:
        tools = selected_tools if selected_tools is not None else ["read", "bash", "edit", "write"]

        tools_list = "\n".join(f"- {t} {TOOL_ARG_SCHEMAS.get(t, '{}')}" for t in tools) if tools else "(none)"
        default_timeout = getattr(self.settings_manager, "get_tool_timeout_sec", lambda: 30)()
        role = base_role if base_role is not None else self.system_prompt
        custom_preset_role = base_role is not None
        prompt = (
            f"{_build_header(self.cwd)}\n\n{role}"
            if role
            else _build_header(self.cwd) + _apply_prompt_placeholders(
                _BASE_PROMPT, tools_list, default_timeout, native_tool_calling
            )
        )
        if custom_preset_role:
            prompt += "\n\n" + _apply_prompt_placeholders(
                _PRESET_TOOL_PROTOCOL, tools_list, default_timeout, native_tool_calling
            )
        # Preserve the historical --system-prompt branch byte-for-byte: it did
        # not append project/skill context. Preset roles intentionally retain
        # the invariant context below.
        agents_files = self.get_agents_files().get("agentsFiles", []) if (not self.system_prompt or custom_preset_role) else []
        if agents_files:
            prompt += "\n# Project Context\n\n"
            for entry in agents_files:
                p = entry.get("path", "")
                c = (entry.get("content", "") or "").strip()
                if c:
                    prompt += f"## {p}\n\n{c}\n\n"
        if "read" in tools and (not self.system_prompt or custom_preset_role):
            skills = self.get_skills().get("skills", [])
            if skills:
                prompt += "\n# Skills\n\n"
                prompt += (
                        "Available skills (metadata only — full skill loaded on demand via `/skill:<name>`):\n"
                )
                for skill in skills:
                    name = skill.get("name") or "unknown"
                    desc = skill.get("description", "")
                    prompt += f"- **{name}**: {desc} (filePath: {skill.get('filePath', '')})\n"
                prompt += (
                        "\n"
                        "**Skill invocation syntax — read carefully:**\n"
                        "- `/skill:<name> [args]` is a **TUI/interactive UI command** typed by the user. "
                        "It is NOT a tool call and is NOT a filesystem path for the `read` tool.\n"
                        "- The autonomous model MUST NEVER pass `/skill:<name>` or `skill:<name>` as the `path` "
                        "argument to the `read` tool.\n"
                        "- When the model decides to use a skill, it must call `read` with the **exact `filePath`** "
                        "shown in the skill metadata above (e.g. `/home/user/.config/one/skills/example-skill/SKILL.md`).\n"
                        "- Resource paths inside a skill are relative to that skill's base directory.\n"
                        "- If the model accidentally passes `/skill:<name>` or `skill:<name>` as a `read` path, "
                        "the agent will return a diagnostic explaining the syntax and providing the correct filePath.\n"
                        "- This rule preserves the existing progressive-disclosure flow: skills are listed in metadata "
                        "only, and full bodies are loaded on demand via the explicit `filePath`.\n"
                )

        if self.append_system_prompt:
            prompt = f"{prompt}\n\n{self.append_system_prompt}"

        return prompt
