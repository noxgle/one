# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

from .apply_patch import apply_patch_tool
from .ask_user import ask_user_tool
from .bash import bash_tool
from .edit import edit_tool
from .find import find_tool
from .finish import finish_tool
from .grep import grep_tool
from .ls import ls_tool
from .plan import plan_tool
from .read import read_tool
from .read_image import read_image_tool
from .request_parent_input import request_parent_input_tool
from .spawn_subagent import spawn_subagent_tool
from .task_graph_create import task_graph_create_tool
from .task_graph_replan import task_graph_replan_tool
from .task_graph_resolve import task_graph_resolve_tool
from .task_graph_resume import task_graph_resume_tool
from .task_graph_status import task_graph_status_tool
from .web_connect import web_connect_tool
from .write import write_tool

ToolFunc = Callable[..., Any]

#: Advisory provider-schema ceiling for ``progress_summary``.  The runtime
#: enforces the effective limit from ``workingContext.summaryMaxChars``; this
#: default keeps the advertised schema and the default validation identical.
PROGRESS_SUMMARY_MAX_CHARS = 1000

#: Tools that accept the optional ``progress_summary`` orchestration metadata.
PROGRESS_SUMMARY_TOOL_NAMES: frozenset[str] = frozenset(
    {"read", "grep", "find", "bash", "edit", "write", "apply_patch"}
)

#: Execution policies for one native tool batch (Issue #98).  A model response
#: may return several tool calls at once.  The batch is dispatched concurrently
#: only when *every* call in it is declared ``parallel_safe``; anything else
#: keeps the whole batch sequential.  ``control`` names the control-flow tools
#: that end or pause the turn and are never mixed with other calls.
EXECUTION_SERIAL = "serial"
EXECUTION_PARALLEL_SAFE = "parallel_safe"
EXECUTION_CONTROL = "control"

#: Audited allowlist of built-in tools that are independent local reads.  A
#: tool is serial unless it is declared here: neither the tool name nor a
#: preset is evidence that a tool is side-effect free, and tools that are not
#: built-ins (MCP, extensions) have no declaration at all and stay serial.
PARALLEL_SAFE_TOOL_NAMES: frozenset[str] = frozenset(
    {"read", "read_image", "grep", "find", "ls", "evidence_read"}
)

#: Control-flow tools.  Classified separately from the concurrency policy: they
#: remain single-call batches: ``AgentSession._native_tool_calls`` rejects a native
#: batch that mixes one of these names with any other call, and it reads this exact
#: set so the declaration and the validator cannot drift apart.
CONTROL_TOOL_NAMES: frozenset[str] = frozenset({"finish", "ask_user", "request_parent_input"})


class ToolDef:
    def __init__(
        self,
        name: str,
        description: str,
        fn: ToolFunc,
        schema: dict[str, Any] | None = None,
        *,
        supports_progress_summary: bool = False,
        execution_policy: str = EXECUTION_SERIAL,
    ) -> None:
        self.name = name
        self.description = description
        self.fn = fn
        self.schema = schema or {"type": "object", "additionalProperties": False}
        # ``progress_summary`` is orchestration metadata, not a tool argument:
        # it is advertised here and stripped by AgentSession before execution.
        self.supports_progress_summary = supports_progress_summary
        # Concurrency safety of this tool inside a native batch.  The default is
        # the safe one; only the audited allowlist below may change it.
        self.execution_policy = execution_policy


def _with_progress_summary(schema: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """Return a copy of ``schema`` that advertises ``progress_summary``.

    The stored ``ToolDef.schema`` is never mutated: it is the execution
    contract shared by validation and documentation.
    """
    parameters = copy.deepcopy(schema)
    properties = parameters.setdefault("properties", {})
    properties["progress_summary"] = {
        "type": "string",
        "maxLength": max(1, int(max_chars)),
        "description": "Optional factual handoff: confirmed findings, attempts, next objective. No private reasoning.",
    }
    return parameters


def native_tool_definitions(
    names: list[str], *, progress_summary_max_chars: int = PROGRESS_SUMMARY_MAX_CHARS
) -> list[dict[str, Any]]:
    """Return strict provider-neutral JSON Schema definitions for built-ins."""
    definitions: list[dict[str, Any]] = []
    for name in names:
        tool = all_tools.get(name)
        if tool is None:
            continue
        schema = tool.schema
        if tool.supports_progress_summary:
            schema = _with_progress_summary(schema, progress_summary_max_chars)
        definitions.append({"name": tool.name, "description": tool.description, "parameters": schema})
    return definitions


DEFAULT_TOOL_NAMES: list[str] = [
    "read", "read_image", "bash", "edit", "write", "grep", "find", "ls", "web_connect", "evidence_read",
    "finish", "plan", "spawn_subagent", "task_graph_create",
    "task_graph_status", "task_graph_replan", "task_graph_resolve", "task_graph_resume", "ask_user", "apply_patch",
]

all_tools: dict[str, ToolDef] = {
    "read": ToolDef("read", "Read a text file with original 1-based line numbers. The 'N: ' prefixes are not file content; omit them from edits. Args: 'path' (absolute or workspace-relative); optional 'offset' (1-based starting line) and 'limit' (maximum lines). Output may be bounded or truncated. Use the separate read_image tool instead for image files.", read_tool, {"type":"object","properties":{"path":{"type":"string"},"offset":{"type":"integer"},"limit":{"type":"integer"}},"required":["path"],"additionalProperties":False}, supports_progress_summary=True),
    "read_image": ToolDef(
        "read_image",
        "Load a local PNG/JPEG/WebP image for vision inspection. Args: 'path' (absolute or workspace-relative). Returns metadata; the image is sent to the vision model on the next step.",
        read_image_tool,
        {"type": "object", "properties": {"path": {"type": "string", "minLength": 1}}, "required": ["path"], "additionalProperties": False},
    ),
    "bash": ToolDef("bash", "Execute bash commands. Default: bounded wait for the command. background:true = tracked background process group: returns at once with its PID and log path, and ONE terminates that group at the session boundary.", bash_tool, {"type":"object","properties":{"command":{"type":"string","minLength":1},"timeout":{"type":"integer","minimum":1},"background":{"type":"boolean","description":"Start a tracked background process group."}},"required":["command"],"additionalProperties":False}, supports_progress_summary=True),
    "edit": ToolDef("edit", "Replace a short unique block in an existing file. path is top-level; oldString must be non-empty and unique; newString may be empty to delete. For literal JSON tool calls, escape newlines as JSON newline escapes, quotes as JSON quote escapes and backslashes as JSON backslash escapes. If a long replacement is hard to encode, prefer apply_patch, not write (which overwrites the file).", edit_tool, {"type":"object","properties":{"path":{"type":"string","minLength":1},"edits":{"type":"array","minItems":1,"items":{"type":"object","properties":{"oldString":{"type":"string"},"newString":{"type":"string"},"oldText":{"type":"string"},"newText":{"type":"string"}},"additionalProperties":False,"anyOf":[{"required":["oldString","newString"]},{"required":["oldText","newText"]}]}}},"required":["path","edits"],"additionalProperties":False}, supports_progress_summary=True),
    "write": ToolDef("write", "Overwrite one complete file. path and content must be explicit strings; content:'' deliberately empties the file. Never use writeContentOmitted or '[omitted from model context]' history metadata as arguments. Prefer edit or apply_patch for localized changes when available. If bash is available and JSON serialization is difficult, use <<'ONE_EOF' with a delimiter absent as a standalone body line, quote the destination, preserve literal $/backticks/backslashes, and verify the file; the JSON command string must still be valid.", write_tool, {"type":"object","properties":{"path":{"type":"string","minLength":1},"content":{"type":"string"}},"required":["path","content"],"additionalProperties":False}, supports_progress_summary=True),
    "grep": ToolDef("grep", "Search file contents", grep_tool, {"type":"object","properties":{"pattern":{"type":"string"},"path":{"type":"string"}},"required":["pattern"],"additionalProperties":False}, supports_progress_summary=True),
    "find": ToolDef("find", "Find files by glob pattern with bounded output. Args: pattern (glob relative to path: `*` and `?` stay inside one name, `**` crosses directories; a pattern containing '/' is matched against the root-relative path at any depth, like rglob; a leading '/' is rejected); path (traversal root, absolute or workspace-relative); type: file|dir|any (default any; 'any' also reports symlink entries, 'file'/'dir' match real files/directories only); maxDepth (default 8, hard max 32; 1 = direct children of path, 0 = no descendants); exclude (array of globs matched against the basename or the root-relative path; an excluded directory prunes its whole subtree); maxResults (default 200, hard max 1000). Returned paths stay absolute. Directory symlinks are reported and never followed. details carries resultCount, truncated, truncationReasons (max_results, max_depth, scan_budget, output_bytes), scanComplete and scanErrors, so a bounded answer is never mistaken for a complete scan. Prefer this over bash find: it is bounded, cheaper in context, parallel-safe, and available in read-only presets.", find_tool, {"type":"object","properties":{"pattern":{"type":"string"},"path":{"type":"string"},"type":{"type":"string","enum":["file","dir","any"],"description":"Default any: files, directories and symlink entries"},"maxDepth":{"type":"integer","minimum":0,"maximum":32,"description":"Default 8; 1 lists direct children only, 0 visits no descendants"},"exclude":{"type":"array","items":{"type":"string"},"description":"Globs matched against the basename or the root-relative path relative to path; a matching directory is pruned with its subtree"},"maxResults":{"type":"integer","minimum":1,"maximum":1000,"description":"Default 200"}},"additionalProperties":False}, supports_progress_summary=True),
    "ls": ToolDef("ls", "List directory contents with bounded output. Args: path; long (adds entry type, size in bytes, permission mode and UTC modifiedAt); sort: name (ascending, default) | mtime | size (descending, name as tie-breaker); recursive (bounded recursion, entries rendered as root-relative paths); maxResults (default 200, hard max 1000); maxDepth (recursive only, default 8, hard max 32). Metadata rows are also bounded by a 64 KiB output budget, so long=true can show fewer rows than maxResults. Hidden entries are included, directories keep the '/' suffix, and directory symlinks are reported as links and never descended into. details carries resultCount, truncated, truncationReasons (max_results, max_depth, scan_budget, output_bytes), scanComplete and scanErrors. Prefer this over bash ls / ls -la: it is bounded, cheaper in context, parallel-safe, and available in read-only presets.", ls_tool, {"type":"object","properties":{"path":{"type":"string"},"long":{"type":"boolean","description":"Include type, size in bytes, permission mode and UTC modifiedAt"},"sort":{"type":"string","enum":["name","mtime","size"],"description":"name ascending (default); mtime and size descending with name tie-break"},"recursive":{"type":"boolean"},"maxResults":{"type":"integer","minimum":1,"maximum":1000,"description":"Default 200"},"maxDepth":{"type":"integer","minimum":0,"maximum":32,"description":"Requires recursive=true; default 8"}},"additionalProperties":False}),
    # Dispatched by AgentSession because evidence is scoped to the active session.
    "evidence_read": ToolDef("evidence_read", "Read a bounded chunk of durable tool evidence by evidenceId; never re-runs the original tool", lambda: {}, {"type":"object","properties":{"evidenceId":{"type":"string"},"offset":{"type":"integer"},"maxChars":{"type":"integer"}},"required":["evidenceId"],"additionalProperties":False}),
    "finish": ToolDef("finish", "End the task with a terminal summary and success flag. When ask_user is available and agent autonomy is off, do not use finish to ask for missing information or escalate a question. Optional report is a structured JSON object (e.g. {findings:[...], findingsCount:N}); counters must match list lengths.", finish_tool, {"type":"object","properties":{"summary":{"type":"string"},"goal_success":{"type":"boolean"},"report":{"type":"object"}},"required":["summary","goal_success"],"additionalProperties":False}),
    "plan": ToolDef("plan", "Store an execution plan for the current task; visible on every step", plan_tool, {"type":"object","properties":{"plan":{"type":"array","items":{"type":"object"}}},"required":["plan"],"additionalProperties":False}),
    "ask_user": ToolDef(
        "ask_user",
        "Ask the human necessary decisions and wait for their answer, then continue the same task. Use for preferences, materially ambiguous requirements after available context is read, or unapproved destructive, security, account, or authorization decisions; not routine details or approvals handled elsewhere. Args: either the legacy open 'question' (str) with optional 'timeoutSec' (int), or 'questions' (1-8). Each question needs 'id', 'question', exactly 3 distinct 'options' ({id,label}), one 'recommended_option' id and 'recommendation_reason'. Give concrete context-specific choices, never generic Yes/No for design decisions. The runtime adds a fourth 'custom' free-text choice per question and optional shared 'additional_text'.",
        ask_user_tool,
        {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "timeoutSec": {"type": "integer"},
                "questions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 8,
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "minLength": 1},
                            "question": {"type": "string", "minLength": 1},
                            "options": {
                                "type": "array",
                                "minItems": 3,
                                "maxItems": 3,
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "id": {"type": "string", "minLength": 1},
                                        "label": {"type": "string", "minLength": 1},
                                    },
                                    "required": ["id", "label"],
                                    "additionalProperties": False,
                                },
                            },
                            "recommended_option": {"type": "string", "minLength": 1},
                            "recommendation_reason": {"type": "string", "minLength": 1},
                            "recommendation": {"type": "string", "enum": ["yes", "no"]},
                        },
                        "required": ["question", "recommendation_reason"],
                        "anyOf": [
                            {"required": ["id", "options", "recommended_option"]},
                            {"required": ["recommendation"]},
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "anyOf": [{"required": ["question"]}, {"required": ["questions"]}],
            "additionalProperties": False,
        },
    ),
    "request_parent_input": ToolDef(
        "request_parent_input",
        "Subagent-only internal channel: ask your parent chain for missing context or a task decision instead of calling ask_user. Describe the question, reason, whether it blocks progress, optional recommendation and alternatives. Does not approve tools and never opens a human UI channel directly.",
        request_parent_input_tool,
        {
            "type": "object",
            "properties": {
                "question": {"type": "string", "minLength": 1},
                "reason": {"type": "string"},
                "blocking": {"type": "boolean"},
                "recommendation": {"type": "string"},
                "alternatives": {"type": "array", "maxItems": 8, "items": {"type": "string"}},
            },
            "required": ["question"],
            "additionalProperties": False,
        },
    ),
    "spawn_subagent": ToolDef(
        "spawn_subagent",
        "Delegate a subtask to an isolated subagent. For smaller/less capable models, prefer one child with exactly one non-empty 'task' string. Use non-empty 'tasks' (list[str]) only when multiple independent parallel subtasks are explicitly requested. Provide exactly one of 'task' or 'tasks'; never both. Examples: {\"task\":\"inspect X\"}; {\"tasks\":[\"inspect X\",\"inspect Y\"]}. Optional 'model' ('provider/model'); optional 'tools' (non-empty list of tool names; 'finish' is added automatically if omitted); optional 'mcp_servers' is a list of known server names: omit to inherit, [] denies MCP, and named servers restrict access within the parent ceiling and tool policy; optional 'preset' selects a named child configuration, while explicit model/tools override it; optional 'timeout' (seconds, overrides the child idle timeout; 0 selects the configured idle timeout rather than disabling it). Returns the subagent summary, success flag and session id.",
        spawn_subagent_tool, {"type":"object","properties":{"task":{"type":"string","minLength":1},"tasks":{"type":"array","minItems":1,"items":{"type":"string","minLength":1}},"model":{"type":"string","minLength":1},"tools":{"type":"array","minItems":1,"items":{"type":"string","minLength":1}},"mcp_servers":{"type":"array","items":{"type":"string","minLength":1},"description":"Known MCP server names; omit to inherit, [] denies MCP. Access is intersected with parent restrictions and tool policy."},"preset":{"type":"string","minLength":1},"timeout":{"type":"integer","minimum":0,"description":"Child idle timeout in seconds; 0 selects the configured subagents.idleTimeoutSec"}},"additionalProperties":False,"oneOf":[{"required":["task"]},{"required":["tasks"]}]},
    ),
    "apply_patch": ToolDef("apply_patch", "Apply an OpenCode patch-format patch, NOT a standard ---/+++ unified diff. patchText must be a non-empty string, for example: *** Begin Patch\n*** Update File: file.txt\n@@\n-old\n+new\n*** End Patch. For updates, prefix unchanged context lines with a space; read the current file first. Matches are exact and ambiguous hunks fail (no fuzzy matching); on mismatch read again and rebuild the patch. Supports Add/Update/Delete/Move; staged, backup/rollback-protected; Add/Move targets must be absent; conflicts and symlinks rejected.", apply_patch_tool, {"type":"object","properties":{"patchText":{"type":"string","minLength":1}},"required":["patchText"],"additionalProperties":False}, supports_progress_summary=True),
    "web_connect": ToolDef(
        "web_connect",
        "Fetch one HTTP(S) URL with GET. Args: required 'url'; optional mode 'auto', 'raw', or 'text'.",
        web_connect_tool,
        {"type": "object", "properties": {"url": {"type": "string", "minLength": 1}, "mode": {"type": "string", "enum": ["auto", "raw", "text"]}}, "required": ["url"], "additionalProperties": False},
    ),
    "task_graph_create": ToolDef(
        "task_graph_create",
        "Create a durable Task DAG plan (tasks with dependencies) and schedule it through the existing subagent lifecycle. Main Agent only. Args: tasks (1-64 objects: id, title, description (non-empty subagent prompt naming the goal and target paths), dependsOn?, maxAttempts?, preset?, model?, tools?, mcpServers?, timeoutSec?), optional title, optional dependencies, optional execute (default true), optional maxConcurrent, optional worktree (default false: create an isolated git worktree for this graph). With execute=true, returns after the graph run is scheduled (not after all tasks finish); use task_graph_status with the returned graphId to inspect progress. With execute=false, persists only.",
        task_graph_create_tool,
        {"type":"object","properties":{
            "title":{"type":"string"},
            "execute":{"type":"boolean"},
            "maxConcurrent":{"type":"integer","minimum":1},
            "worktree":{"type":"boolean"},
            "tasks":{"type":"array","minItems":1,"maxItems":64,"items":{"type":"object","properties":{
                "id":{"type":"string","minLength":1},"title":{"type":"string","minLength":1},
                "description":{"type":"string","minLength":1},
                "dependsOn":{"oneOf":[{"type":"string","minLength":1},
                    {"type":"array","minItems":1,"items":{"type":"string","minLength":1}}]},
                "priority":{"type":"integer"},"maxAttempts":{"type":"integer","minimum":1,"maximum":5},
                "preset":{"type":"string"},"model":{"type":"string"},
                "tools":{"type":"array","minItems":1,"items":{"type":"string"}},
                "mcpServers":{"type":"array","items":{"type":"string"}},
                "timeoutSec":{"type":"integer","minimum":0,"maximum":86400},
                "retryBackoffSec":{"type":"integer","minimum":0,"maximum":3600}
            },"required":["id","title","description"],"additionalProperties":False}},
            "dependencies":{"type":"array","items":{"type":"object","properties":{
                "taskId":{"type":"string","minLength":1},
                "dependsOn":{"oneOf":[{"type":"string","minLength":1},
                    {"type":"array","minItems":1,"items":{"type":"string","minLength":1}}]},
                "condition":{"type":"string","enum":["success","completed","failed"]}
            },"required":["taskId","dependsOn"],"additionalProperties":False}}
        },"required":["tasks"],"additionalProperties":False},
    ),
    "task_graph_status": ToolDef(
        "task_graph_status",
        "Read the persisted Task DAG status (tasks with attemptsUsed/attemptsRemaining/maxAttempts/retryDisposition and derived ready/blocked_flags states, attempts, dependencies). Paged: the response carries hasMore/truncated/nextOffset and a pageInstruction when another page exists. Args: optional graphId, offset, limit.",
        task_graph_status_tool,
        {"type":"object","properties":{
            "graphId":{"type":"string","minLength":1},
            "offset":{"type":"integer","minimum":0},
            "limit":{"type":"integer","minimum":1,"maximum":50}
        },"additionalProperties":False},
    ),
    "task_graph_resolve": ToolDef(
        "task_graph_resolve",
        "Durably resolve a task attempt whose external_state is unknown (Main Agent only). Closed decisions: confirmed_no_effects, effects_verified, compensated, still_unknown. Arguments: graphId, taskId, attemptId, decision; optional evidence, resolutionId. It never dispatches a new attempt or consumes maxAttempts; resume/retry is a separate operation.",
        task_graph_resolve_tool,
        {"type":"object","properties":{
            "graphId":{"type":"string","minLength":1},
            "taskId":{"type":"string","minLength":1},
            "attemptId":{"type":"string","minLength":1},
            "decision":{"type":"string","enum":["confirmed_no_effects","effects_verified","compensated","still_unknown"]},
            "evidence":{"type":"string"},
            "resolutionId":{"type":"string","minLength":1,"maxLength":128}
        },"required":["graphId","taskId","attemptId","decision"],"additionalProperties":False},
    ),
    "task_graph_resume": ToolDef(
        "task_graph_resume",
        "Idempotently resume a safely-terminated Task DAG task (failed/interrupted with known external state) through the same service as RPC resume_task (Main Agent only). Arguments: graphId, taskId, optional resumeId (runtime generates one when omitted). A repeated resumeId never starts a second attempt; a task with external_state=unknown is refused.",
        task_graph_resume_tool,
        {"type":"object","properties":{
            "graphId":{"type":"string","minLength":1},
            "taskId":{"type":"string","minLength":1},
            "resumeId":{"type":"string","minLength":1,"maxLength":128}
        },"required":["graphId","taskId"],"additionalProperties":False},
    ),
    "task_graph_replan": ToolDef(
        "task_graph_replan",
        "Controlled replan of a durable Task DAG: add/update/remove pending tasks and dependencies with DAG validation and incrementing revision. Active (running) and completed tasks are immutable. Main Agent only. Args: graphId, execute? (omitted = inherit the graph execute mode; false = persist without dispatch; true = allow dispatch), maxConcurrent? (optional lower per-graph concurrency limit), addTasks?, updateTasks? (one entry per task id; dependsOn replaces that task's predecessors), removeTasks?, dependencies? (dependsOn accepts one id or a list of ids and expands to one edge per id).",
        task_graph_replan_tool,
        {"type":"object","properties":{
            "graphId":{"type":"string","minLength":1},
            "execute":{"type":"boolean"},
            "maxConcurrent":{"type":"integer","minimum":1},
            "addTasks":{"type":"array","items":{"type":"object","properties":{
                "id":{"type":"string","minLength":1},"title":{"type":"string","minLength":1},
                "description":{"type":"string","minLength":1},
                "dependsOn":{"oneOf":[{"type":"string","minLength":1},
                    {"type":"array","minItems":1,"items":{"type":"string","minLength":1}}]},
                "priority":{"type":"integer"},"maxAttempts":{"type":"integer","minimum":1,"maximum":5},
                "preset":{"type":"string"},"model":{"type":"string"},
                "tools":{"type":"array","minItems":1,"items":{"type":"string"}},
                "mcpServers":{"type":"array","items":{"type":"string"}},
                "timeoutSec":{"type":"integer","minimum":0,"maximum":86400},
                "retryBackoffSec":{"type":"integer","minimum":0,"maximum":3600}
            },"required":["id","title","description"],"additionalProperties":False}},
            "updateTasks":{"type":"array","items":{"type":"object","properties":{
                "id":{"type":"string","minLength":1},"taskId":{"type":"string","minLength":1},
                "title":{"type":"string","minLength":1},
                "description":{"type":"string","minLength":1},
                "dependsOn":{"oneOf":[{"type":"string","minLength":1},
                    {"type":"array","items":{"type":"string","minLength":1}}]},
                "priority":{"type":"integer"},"maxAttempts":{"type":"integer","minimum":1,"maximum":5},
                "preset":{"type":"string"},"model":{"type":"string"},
                "tools":{"type":"array","minItems":1,"items":{"type":"string"}},
                "mcpServers":{"type":"array","items":{"type":"string"}},
                "timeoutSec":{"type":"integer","minimum":0,"maximum":86400},
                "retryBackoffSec":{"type":"integer","minimum":0,"maximum":3600}
            },"additionalProperties":False}},
            "removeTasks":{"type":"array","items":{"type":"string","minLength":1}},
            "dependencies":{"type":"array","items":{"type":"object","properties":{
                "taskId":{"type":"string","minLength":1},
                "dependsOn":{"oneOf":[{"type":"string","minLength":1},
                    {"type":"array","minItems":1,"items":{"type":"string","minLength":1}}]},
                "condition":{"type":"string","enum":["success","completed","failed"]}
            },"required":["taskId","dependsOn"],"additionalProperties":False}}
        },"required":["graphId"],"additionalProperties":False},
    ),
}

# Apply the declared policies to the tool definitions.  This is the only place
# a built-in tool becomes ``parallel_safe``: a name listed in the allowlist that
# has no tool definition fails here, at import time, rather than falling back to
# an inferred policy.
for _tool_name in sorted(PARALLEL_SAFE_TOOL_NAMES):
    all_tools[_tool_name].execution_policy = EXECUTION_PARALLEL_SAFE
for _tool_name in sorted(CONTROL_TOOL_NAMES):
    all_tools[_tool_name].execution_policy = EXECUTION_CONTROL


def tool_execution_policy(name: str) -> str:
    """Return the declared execution policy of a built-in tool.

    Unknown tools — MCP tools, extension tools, typos — have no declaration and
    are serial.  A declaration is never inferred from the name.
    """
    tool = all_tools.get(name)
    if tool is None:
        return EXECUTION_SERIAL
    return tool.execution_policy or EXECUTION_SERIAL


coding_tools = [all_tools["read"], all_tools["read_image"], all_tools["bash"], all_tools["edit"], all_tools["write"], all_tools["apply_patch"]]
read_only_tools = [all_tools["read"], all_tools["read_image"], all_tools["grep"], all_tools["find"], all_tools["ls"]]
