---
title: "Built-in tools reference"
---

Generated from `one/tools/index.py` and `one/resources/resource_loader.py`.
Schemas below are provider-facing native JSON schemas; prompt syntax is listed
separately and is not a substitute for execution validation. Availability depends
on policy, mode and configuration. MCP and extension tools are dynamic and are
not included. Defaults mark `DEFAULT_TOOL_NAMES`, not guaranteed availability.
`Execution policy` is the declared concurrency safety of one native tool batch:
`parallel_safe` may overlap with other calls of the same batch, `serial` may not,
and `control` marks the tools that end or pause the turn. See
[tool execution](../library/tool-execution.md).
Consult `one/core/agent_session.py` and each implementation for execution semantics.

## read

Read a text file with original 1-based line numbers. The 'N: ' prefixes are not file content; omit them from edits. Args: 'path' (absolute or workspace-relative); optional 'offset' (1-based starting line) and 'limit' (maximum lines). Output may be bounded or truncated. Use the separate read_image tool instead for image files.

Default list: yes.

Execution policy: `parallel_safe`.

Prompt syntax: `{path, offset?, limit?, progress_summary?} # Read text with original 1-based line numbers; offset=1-based line. 'N: ' prefixes are not file content; omit them from edits. May truncate. Images: read_image.`

```json
{
  "type": "object",
  "properties": {
    "path": {
      "type": "string"
    },
    "offset": {
      "type": "integer"
    },
    "limit": {
      "type": "integer"
    }
  },
  "required": [
    "path"
  ],
  "additionalProperties": false
}
```

## read_image

Load a local PNG/JPEG/WebP image for vision inspection. Args: 'path' (absolute or workspace-relative). Returns metadata; the image is sent to the vision model on the next step.

Default list: yes.

Execution policy: `parallel_safe`.

Prompt syntax: `{path}  # read an image file and return its content as a base64-encoded blob with metadata`

```json
{
  "type": "object",
  "properties": {
    "path": {
      "type": "string",
      "minLength": 1
    }
  },
  "required": [
    "path"
  ],
  "additionalProperties": false
}
```

## bash

Execute bash commands. Default: bounded wait for the command. background:true = tracked background process group: returns at once with its PID and log path, and ONE terminates that group at the session boundary.

Default list: yes.

Execution policy: `serial`.

Prompt syntax: `{command, timeout?, background?, progress_summary?}  # timeout in seconds; default if omitted; background:true = tracked background launch (PID and log path reported; group terminated at the session boundary)`

```json
{
  "type": "object",
  "properties": {
    "command": {
      "type": "string",
      "minLength": 1
    },
    "timeout": {
      "type": "integer",
      "minimum": 1
    },
    "background": {
      "type": "boolean",
      "description": "Start a tracked background process group."
    }
  },
  "required": [
    "command"
  ],
  "additionalProperties": false
}
```

## edit

Replace a short unique block in an existing file. path is top-level; oldString must be non-empty and unique; newString may be empty to delete. For literal JSON tool calls, escape newlines as JSON newline escapes, quotes as JSON quote escapes and backslashes as JSON backslash escapes. If a long replacement is hard to encode, prefer apply_patch, not write (which overwrites the file).

Default list: yes.

Execution policy: `serial`.

Prompt syntax: `{path, edits: [{oldString, newString}], progress_summary?}  # path is TOP-LEVEL; match a short, non-empty, unique oldString; newString may be empty to delete. In literal JSON escape newlines, quotes and backslashes according to JSON rules. For long/hard-to-escape edits prefer apply_patch over overwriting the whole file with write. Example JSON: {"path":"a.txt","edits":[{"oldString":"a\n","newString":"b\n"}]}`

```json
{
  "type": "object",
  "properties": {
    "path": {
      "type": "string",
      "minLength": 1
    },
    "edits": {
      "type": "array",
      "minItems": 1,
      "items": {
        "type": "object",
        "properties": {
          "oldString": {
            "type": "string"
          },
          "newString": {
            "type": "string"
          },
          "oldText": {
            "type": "string"
          },
          "newText": {
            "type": "string"
          }
        },
        "additionalProperties": false,
        "anyOf": [
          {
            "required": [
              "oldString",
              "newString"
            ]
          },
          {
            "required": [
              "oldText",
              "newText"
            ]
          }
        ]
      }
    }
  },
  "required": [
    "path",
    "edits"
  ],
  "additionalProperties": false
}
```

## write

Overwrite one complete file. path and content must be explicit strings; content:'' deliberately empties the file. Never use writeContentOmitted or '[omitted from model context]' history metadata as arguments. Prefer edit or apply_patch for localized changes when available. If bash is available and JSON serialization is difficult, use <<'ONE_EOF' with a delimiter absent as a standalone body line, quote the destination, preserve literal $/backticks/backslashes, and verify the file; the JSON command string must still be valid.

Default list: yes.

Execution policy: `serial`.

Prompt syntax: `{path, content, progress_summary?}  # content must be an explicit string; overwrites the file and content:'' deliberately empties it. Never pass writeContentOmitted or '[omitted from model context]' as arguments. Prefer write for complete files; use edit/apply_patch for localized changes when available. In bash, <<'ONE_EOF' with a unique delimiter preserves literal text; verify the file.`

```json
{
  "type": "object",
  "properties": {
    "path": {
      "type": "string",
      "minLength": 1
    },
    "content": {
      "type": "string"
    }
  },
  "required": [
    "path",
    "content"
  ],
  "additionalProperties": false
}
```

## grep

Search file contents

Default list: yes.

Execution policy: `parallel_safe`.

Prompt syntax: `{pattern, path?, progress_summary?}`

```json
{
  "type": "object",
  "properties": {
    "pattern": {
      "type": "string"
    },
    "path": {
      "type": "string"
    }
  },
  "required": [
    "pattern"
  ],
  "additionalProperties": false
}
```

## find

Find files by glob pattern with bounded output. Args: pattern (glob relative to path: `*` and `?` stay inside one name, `**` crosses directories; a pattern containing '/' is matched against the root-relative path at any depth, like rglob; a leading '/' is rejected); path (traversal root, absolute or workspace-relative); type: file|dir|any (default any; 'any' also reports symlink entries, 'file'/'dir' match real files/directories only); maxDepth (default 8, hard max 32; 1 = direct children of path, 0 = no descendants); exclude (array of globs matched against the basename or the root-relative path; an excluded directory prunes its whole subtree); maxResults (default 200, hard max 1000). Returned paths stay absolute. Directory symlinks are reported and never followed. details carries resultCount, truncated, truncationReasons (max_results, max_depth, scan_budget, output_bytes), scanComplete and scanErrors, so a bounded answer is never mistaken for a complete scan. Prefer this over bash find: it is bounded, cheaper in context, parallel-safe, and available in read-only presets.

Default list: yes.

Execution policy: `parallel_safe`.

Prompt syntax: `{pattern?, path?, type?, maxDepth?, exclude?, maxResults?, progress_summary?}  # glob relative to path (* and ? stay inside one name, ** crosses directories; a pattern with '/' matches the root-relative path at any depth); type file|dir|any (default any); maxDepth default 8, hard max 32; exclude globs prune whole directories; maxResults default 200, hard max 1000; read details.resultCount/truncated/truncationReasons before treating the search as complete; use this instead of bash find`

```json
{
  "type": "object",
  "properties": {
    "pattern": {
      "type": "string"
    },
    "path": {
      "type": "string"
    },
    "type": {
      "type": "string",
      "enum": [
        "file",
        "dir",
        "any"
      ],
      "description": "Default any: files, directories and symlink entries"
    },
    "maxDepth": {
      "type": "integer",
      "minimum": 0,
      "maximum": 32,
      "description": "Default 8; 1 lists direct children only, 0 visits no descendants"
    },
    "exclude": {
      "type": "array",
      "items": {
        "type": "string"
      },
      "description": "Globs matched against the basename or the root-relative path relative to path; a matching directory is pruned with its subtree"
    },
    "maxResults": {
      "type": "integer",
      "minimum": 1,
      "maximum": 1000,
      "description": "Default 200"
    }
  },
  "additionalProperties": false
}
```

## ls

List directory contents with bounded output. Args: path; long (adds entry type, size in bytes, permission mode and UTC modifiedAt); sort: name (ascending, default) | mtime | size (descending, name as tie-breaker); recursive (bounded recursion, entries rendered as root-relative paths); maxResults (default 200, hard max 1000); maxDepth (recursive only, default 8, hard max 32). Metadata rows are also bounded by a 64 KiB output budget, so long=true can show fewer rows than maxResults. Hidden entries are included, directories keep the '/' suffix, and directory symlinks are reported as links and never descended into. details carries resultCount, truncated, truncationReasons (max_results, max_depth, scan_budget, output_bytes), scanComplete and scanErrors. Prefer this over bash ls / ls -la: it is bounded, cheaper in context, parallel-safe, and available in read-only presets.

Default list: yes.

Execution policy: `parallel_safe`.

Prompt syntax: `{path?, long?, sort?, recursive?, maxResults?, maxDepth?}  # long adds type/size/mode/UTC modifiedAt; sort name|mtime|size; recursive renders root-relative paths; maxResults default 200, hard max 1000; maxDepth requires recursive=true; read details.resultCount/truncated/truncationReasons before treating the listing as complete; use this instead of bash ls`

```json
{
  "type": "object",
  "properties": {
    "path": {
      "type": "string"
    },
    "long": {
      "type": "boolean",
      "description": "Include type, size in bytes, permission mode and UTC modifiedAt"
    },
    "sort": {
      "type": "string",
      "enum": [
        "name",
        "mtime",
        "size"
      ],
      "description": "name ascending (default); mtime and size descending with name tie-break"
    },
    "recursive": {
      "type": "boolean"
    },
    "maxResults": {
      "type": "integer",
      "minimum": 1,
      "maximum": 1000,
      "description": "Default 200"
    },
    "maxDepth": {
      "type": "integer",
      "minimum": 0,
      "maximum": 32,
      "description": "Requires recursive=true; default 8"
    }
  },
  "additionalProperties": false
}
```

## evidence_read

Read a bounded chunk of durable tool evidence by evidenceId; never re-runs the original tool

Default list: yes.

Execution policy: `parallel_safe`.

Prompt syntax: `{evidenceId, offset?, maxChars?}  # retrieve a bounded chunk of prior durable tool evidence; use nextOffset to continue`

```json
{
  "type": "object",
  "properties": {
    "evidenceId": {
      "type": "string"
    },
    "offset": {
      "type": "integer"
    },
    "maxChars": {
      "type": "integer"
    }
  },
  "required": [
    "evidenceId"
  ],
  "additionalProperties": false
}
```

## finish

End the task with a terminal summary and success flag. When ask_user is available and agent autonomy is off, do not use finish to ask for missing information or escalate a question. Optional report is a structured JSON object (e.g. {findings:[...], findingsCount:N}); counters must match list lengths.

Default list: yes.

Execution policy: `control`.

Prompt syntax: `{summary, goal_success, report?}  # terminal task result; report is optional JSON with matching counters; do not ask if ask_user is available`

```json
{
  "type": "object",
  "properties": {
    "summary": {
      "type": "string"
    },
    "goal_success": {
      "type": "boolean"
    },
    "report": {
      "type": "object"
    }
  },
  "required": [
    "summary",
    "goal_success"
  ],
  "additionalProperties": false
}
```

## plan

Store an execution plan for the current task; visible on every step

Default list: yes.

Execution policy: `serial`.

Prompt syntax: `{plan: [{step, status}]}  # status is pending|in_progress|completed|blocked; send the complete plan on every update`

```json
{
  "type": "object",
  "properties": {
    "plan": {
      "type": "array",
      "items": {
        "type": "object"
      }
    }
  },
  "required": [
    "plan"
  ],
  "additionalProperties": false
}
```

## ask_user

Ask the human necessary decisions and wait for their answer, then continue the same task. Use for preferences, materially ambiguous requirements after available context is read, or unapproved destructive, security, account, or authorization decisions; not routine details or approvals handled elsewhere. Args: either the legacy open 'question' (str) with optional 'timeoutSec' (int), or 'questions' (1-8). Each question needs 'id', 'question', exactly 3 distinct 'options' ({id,label}), one 'recommended_option' id and 'recommendation_reason'. Give concrete context-specific choices, never generic Yes/No for design decisions. The runtime adds a fourth 'custom' free-text choice per question and optional shared 'additional_text'.

Default list: yes.

Execution policy: `control`.

Prompt syntax: `{question} or {questions:[{id, question, options:[{id,label}]x3, recommended_option, recommendation_reason}], timeoutSec?}  # 1-8 grouped decisions; runtime adds a 'custom' choice and shared additional_text; questions never approve tools`

```json
{
  "type": "object",
  "properties": {
    "question": {
      "type": "string"
    },
    "timeoutSec": {
      "type": "integer"
    },
    "questions": {
      "type": "array",
      "minItems": 1,
      "maxItems": 8,
      "items": {
        "type": "object",
        "properties": {
          "id": {
            "type": "string",
            "minLength": 1
          },
          "question": {
            "type": "string",
            "minLength": 1
          },
          "options": {
            "type": "array",
            "minItems": 3,
            "maxItems": 3,
            "items": {
              "type": "object",
              "properties": {
                "id": {
                  "type": "string",
                  "minLength": 1
                },
                "label": {
                  "type": "string",
                  "minLength": 1
                }
              },
              "required": [
                "id",
                "label"
              ],
              "additionalProperties": false
            }
          },
          "recommended_option": {
            "type": "string",
            "minLength": 1
          },
          "recommendation_reason": {
            "type": "string",
            "minLength": 1
          },
          "recommendation": {
            "type": "string",
            "enum": [
              "yes",
              "no"
            ]
          }
        },
        "required": [
          "question",
          "recommendation_reason"
        ],
        "anyOf": [
          {
            "required": [
              "id",
              "options",
              "recommended_option"
            ]
          },
          {
            "required": [
              "recommendation"
            ]
          }
        ],
        "additionalProperties": false
      }
    }
  },
  "anyOf": [
    {
      "required": [
        "question"
      ]
    },
    {
      "required": [
        "questions"
      ]
    }
  ],
  "additionalProperties": false
}
```

## request_parent_input

Subagent-only internal channel: ask your parent chain for missing context or a task decision instead of calling ask_user. Describe the question, reason, whether it blocks progress, optional recommendation and alternatives. Does not approve tools and never opens a human UI channel directly.

Default list: no.

Execution policy: `control`.

Prompt syntax: `{question, reason?, blocking?, recommendation?, alternatives?}  # Subagent-only internal channel to the parent chain (never the human UI). Ask your parent for missing context or a task decision; does not approve tools and does not open ask_user`

```json
{
  "type": "object",
  "properties": {
    "question": {
      "type": "string",
      "minLength": 1
    },
    "reason": {
      "type": "string"
    },
    "blocking": {
      "type": "boolean"
    },
    "recommendation": {
      "type": "string"
    },
    "alternatives": {
      "type": "array",
      "maxItems": 8,
      "items": {
        "type": "string"
      }
    }
  },
  "required": [
    "question"
  ],
  "additionalProperties": false
}
```

## spawn_subagent

Delegate a subtask to an isolated subagent. For smaller/less capable models, prefer one child with exactly one non-empty 'task' string. Use non-empty 'tasks' (list[str]) only when multiple independent parallel subtasks are explicitly requested. Provide exactly one of 'task' or 'tasks'; never both. Examples: {"task":"inspect X"}; {"tasks":["inspect X","inspect Y"]}. Optional 'model' ('provider/model'); optional 'tools' (non-empty list of tool names; 'finish' is added automatically if omitted); optional 'mcp_servers' is a list of known server names: omit to inherit, [] denies MCP, and named servers restrict access within the parent ceiling and tool policy; optional 'preset' selects a named child configuration, while explicit model/tools override it; optional 'timeout' (seconds, overrides the child idle timeout; 0 selects the configured idle timeout rather than disabling it). Returns the subagent summary, success flag and session id.

Default list: yes.

Execution policy: `serial`.

Prompt syntax: `{task, tasks?, model?, tools?, mcp_servers?, preset?, temperature?, temperatureMode?, timeout?}  # For smaller/less capable models, prefer one child with exactly one non-empty task string. Use tasks as a non-empty list only when multiple independent parallel subtasks are explicitly requested. Provide exactly one of task or tasks; never both. Examples: {"task":"inspect X"}; {"tasks":["inspect X","inspect Y"]}. mcp_servers: omit to inherit, [] denies MCP, and named servers restrict access within the parent ceiling and tool policy. A preset supplies child configuration; model and temperature overrides take precedence. timeout overrides child idle timeout (0=configured idle timeout, never disables); temperature overrides temperatureMode, else inherits parent`

```json
{
  "type": "object",
  "properties": {
    "task": {
      "type": "string",
      "minLength": 1
    },
    "tasks": {
      "type": "array",
      "minItems": 1,
      "items": {
        "type": "string",
        "minLength": 1
      }
    },
    "model": {
      "type": "string",
      "minLength": 1
    },
    "tools": {
      "type": "array",
      "minItems": 1,
      "items": {
        "type": "string",
        "minLength": 1
      }
    },
    "mcp_servers": {
      "type": "array",
      "items": {
        "type": "string",
        "minLength": 1
      },
      "description": "Known MCP server names; omit to inherit, [] denies MCP. Access is intersected with parent restrictions and tool policy."
    },
    "preset": {
      "type": "string",
      "minLength": 1
    },
    "timeout": {
      "type": "integer",
      "minimum": 0,
      "description": "Child idle timeout in seconds; 0 selects the configured subagents.idleTimeoutSec"
    }
  },
  "additionalProperties": false,
  "oneOf": [
    {
      "required": [
        "task"
      ]
    },
    {
      "required": [
        "tasks"
      ]
    }
  ]
}
```

## apply_patch

Apply an OpenCode patch-format patch, NOT a standard ---/+++ unified diff. patchText must be a non-empty string, for example: *** Begin Patch
*** Update File: file.txt
@@
-old
+new
*** End Patch. For updates, prefix unchanged context lines with a space; read the current file first. Matches are exact and ambiguous hunks fail (no fuzzy matching); on mismatch read again and rebuild the patch. Supports Add/Update/Delete/Move; staged, backup/rollback-protected; Add/Move targets must be absent; conflicts and symlinks rejected.

Default list: yes.

Execution policy: `serial`.

Prompt syntax: `{patchText, progress_summary?}  # OpenCode patch format, NOT ---/+++ unified diff. Example: *** Begin Patch
*** Update File: file.txt
@@
-old
+new
*** End Patch. For updates, prefix unchanged context lines with a space; read the file first. Matches are exact; ambiguous hunks fail, no fuzzy matching; On mismatch re-read and rebuild the patch. Add/Update/Delete/Move; conflicts and symlinks rejected`

```json
{
  "type": "object",
  "properties": {
    "patchText": {
      "type": "string",
      "minLength": 1
    }
  },
  "required": [
    "patchText"
  ],
  "additionalProperties": false
}
```

## web_connect

Fetch one HTTP(S) URL with GET. Args: required 'url'; optional mode 'auto', 'raw', or 'text'.

Default list: yes.

Execution policy: `serial`.

Prompt syntax: `{url, mode?}  # GET one HTTP(S) URL; mode is auto, raw, or text`

```json
{
  "type": "object",
  "properties": {
    "url": {
      "type": "string",
      "minLength": 1
    },
    "mode": {
      "type": "string",
      "enum": [
        "auto",
        "raw",
        "text"
      ]
    }
  },
  "required": [
    "url"
  ],
  "additionalProperties": false
}
```

## task_graph_create

Create a durable Task DAG plan (tasks with dependencies) and schedule it through the existing subagent lifecycle. Main Agent only. Args: tasks (1-64 objects: id, title, description (non-empty subagent prompt naming the goal and target paths), dependsOn?, maxAttempts?, preset?, model?, tools?, mcpServers?, timeoutSec?), optional title, optional dependencies, optional execute (default true), optional maxConcurrent, optional worktree (default false: create an isolated git worktree for this graph). With execute=true, returns after the graph run is scheduled (not after all tasks finish); use task_graph_status with the returned graphId to inspect progress. With execute=false, persists only.

Default list: yes.

Execution policy: `serial`.

Prompt syntax: `{title?, execute?, maxConcurrent?, worktree?, tasks:[{id, title, description, dependsOn?, maxAttempts?, preset?, model?, tools?, mcpServers?, timeoutSec?, retryBackoffSec?}], dependencies?:[{taskId, dependsOn, condition?}]} # condition is success|completed|failed; dependsOn is one id or a list # Create and run a durable Task DAG (Main Agent only); execute=false only persists it. Use for multi-step work with dependencies, unrelated to the session parent/child tree`

```json
{
  "type": "object",
  "properties": {
    "title": {
      "type": "string"
    },
    "execute": {
      "type": "boolean"
    },
    "maxConcurrent": {
      "type": "integer",
      "minimum": 1
    },
    "worktree": {
      "type": "boolean"
    },
    "tasks": {
      "type": "array",
      "minItems": 1,
      "maxItems": 64,
      "items": {
        "type": "object",
        "properties": {
          "id": {
            "type": "string",
            "minLength": 1
          },
          "title": {
            "type": "string",
            "minLength": 1
          },
          "description": {
            "type": "string",
            "minLength": 1
          },
          "dependsOn": {
            "oneOf": [
              {
                "type": "string",
                "minLength": 1
              },
              {
                "type": "array",
                "minItems": 1,
                "items": {
                  "type": "string",
                  "minLength": 1
                }
              }
            ]
          },
          "priority": {
            "type": "integer"
          },
          "maxAttempts": {
            "type": "integer",
            "minimum": 1,
            "maximum": 5
          },
          "preset": {
            "type": "string"
          },
          "model": {
            "type": "string"
          },
          "tools": {
            "type": "array",
            "minItems": 1,
            "items": {
              "type": "string"
            }
          },
          "mcpServers": {
            "type": "array",
            "items": {
              "type": "string"
            }
          },
          "timeoutSec": {
            "type": "integer",
            "minimum": 0,
            "maximum": 86400
          },
          "retryBackoffSec": {
            "type": "integer",
            "minimum": 0,
            "maximum": 3600
          }
        },
        "required": [
          "id",
          "title",
          "description"
        ],
        "additionalProperties": false
      }
    },
    "dependencies": {
      "type": "array",
      "items": {
        "type": "object",
        "properties": {
          "taskId": {
            "type": "string",
            "minLength": 1
          },
          "dependsOn": {
            "oneOf": [
              {
                "type": "string",
                "minLength": 1
              },
              {
                "type": "array",
                "minItems": 1,
                "items": {
                  "type": "string",
                  "minLength": 1
                }
              }
            ]
          },
          "condition": {
            "type": "string",
            "enum": [
              "success",
              "completed",
              "failed"
            ]
          }
        },
        "required": [
          "taskId",
          "dependsOn"
        ],
        "additionalProperties": false
      }
    }
  },
  "required": [
    "tasks"
  ],
  "additionalProperties": false
}
```

## task_graph_status

Read the persisted Task DAG status (tasks with attemptsUsed/attemptsRemaining/maxAttempts/retryDisposition and derived ready/blocked_flags states, attempts, dependencies). Paged: the response carries hasMore/truncated/nextOffset and a pageInstruction when another page exists. Args: optional graphId, offset, limit.

Default list: yes.

Execution policy: `serial`.

Prompt syntax: `{graphId?, offset?, limit?}  # Read persisted Task DAG status: derived states, attempts (retryDisposition, counters), dependencies; paged response carries hasMore/nextOffset`

```json
{
  "type": "object",
  "properties": {
    "graphId": {
      "type": "string",
      "minLength": 1
    },
    "offset": {
      "type": "integer",
      "minimum": 0
    },
    "limit": {
      "type": "integer",
      "minimum": 1,
      "maximum": 50
    }
  },
  "additionalProperties": false
}
```

## task_graph_resolve

Durably resolve a task attempt whose external_state is unknown (Main Agent only). Closed decisions: confirmed_no_effects, effects_verified, compensated, still_unknown. Arguments: graphId, taskId, attemptId, decision; optional evidence, resolutionId. It never dispatches a new attempt or consumes maxAttempts; resume/retry is a separate operation.

Default list: yes.

Execution policy: `serial`.

Prompt syntax: `{graphId, taskId, attemptId, decision: confirmed_no_effects|effects_verified|compensated|still_unknown, evidence?, resolutionId?}  # resolve an unknown external_state attempt (Main Agent only); no dispatch, no retry budget`

```json
{
  "type": "object",
  "properties": {
    "graphId": {
      "type": "string",
      "minLength": 1
    },
    "taskId": {
      "type": "string",
      "minLength": 1
    },
    "attemptId": {
      "type": "string",
      "minLength": 1
    },
    "decision": {
      "type": "string",
      "enum": [
        "confirmed_no_effects",
        "effects_verified",
        "compensated",
        "still_unknown"
      ]
    },
    "evidence": {
      "type": "string"
    },
    "resolutionId": {
      "type": "string",
      "minLength": 1,
      "maxLength": 128
    }
  },
  "required": [
    "graphId",
    "taskId",
    "attemptId",
    "decision"
  ],
  "additionalProperties": false
}
```

## task_graph_resume

Idempotently resume a safely-terminated Task DAG task (failed/interrupted with known external state) through the same service as RPC resume_task (Main Agent only). Arguments: graphId, taskId, optional resumeId (runtime generates one when omitted). A repeated resumeId never starts a second attempt; a task with external_state=unknown is refused.

Default list: yes.

Execution policy: `serial`.

Prompt syntax: `{graphId, taskId, resumeId?}  # idempotent resume of a safely-terminated task (Main Agent only)`

```json
{
  "type": "object",
  "properties": {
    "graphId": {
      "type": "string",
      "minLength": 1
    },
    "taskId": {
      "type": "string",
      "minLength": 1
    },
    "resumeId": {
      "type": "string",
      "minLength": 1,
      "maxLength": 128
    }
  },
  "required": [
    "graphId",
    "taskId"
  ],
  "additionalProperties": false
}
```

## task_graph_replan

Controlled replan of a durable Task DAG: add/update/remove pending tasks and dependencies with DAG validation and incrementing revision. Active (running) and completed tasks are immutable. Main Agent only. Args: graphId, execute? (omitted = inherit the graph execute mode; false = persist without dispatch; true = allow dispatch), maxConcurrent? (optional lower per-graph concurrency limit), addTasks?, updateTasks? (one entry per task id; dependsOn replaces that task's predecessors), removeTasks?, dependencies? (dependsOn accepts one id or a list of ids and expands to one edge per id).

Default list: yes.

Execution policy: `serial`.

Prompt syntax: `{graphId, execute?, maxConcurrent?, addTasks?, updateTasks?, removeTasks?, dependencies?}  # Controlled replan; active/completed tasks are immutable (Main Agent only); execute omitted inherits graph mode`

```json
{
  "type": "object",
  "properties": {
    "graphId": {
      "type": "string",
      "minLength": 1
    },
    "execute": {
      "type": "boolean"
    },
    "maxConcurrent": {
      "type": "integer",
      "minimum": 1
    },
    "addTasks": {
      "type": "array",
      "items": {
        "type": "object",
        "properties": {
          "id": {
            "type": "string",
            "minLength": 1
          },
          "title": {
            "type": "string",
            "minLength": 1
          },
          "description": {
            "type": "string",
            "minLength": 1
          },
          "dependsOn": {
            "oneOf": [
              {
                "type": "string",
                "minLength": 1
              },
              {
                "type": "array",
                "minItems": 1,
                "items": {
                  "type": "string",
                  "minLength": 1
                }
              }
            ]
          },
          "priority": {
            "type": "integer"
          },
          "maxAttempts": {
            "type": "integer",
            "minimum": 1,
            "maximum": 5
          },
          "preset": {
            "type": "string"
          },
          "model": {
            "type": "string"
          },
          "tools": {
            "type": "array",
            "minItems": 1,
            "items": {
              "type": "string"
            }
          },
          "mcpServers": {
            "type": "array",
            "items": {
              "type": "string"
            }
          },
          "timeoutSec": {
            "type": "integer",
            "minimum": 0,
            "maximum": 86400
          },
          "retryBackoffSec": {
            "type": "integer",
            "minimum": 0,
            "maximum": 3600
          }
        },
        "required": [
          "id",
          "title",
          "description"
        ],
        "additionalProperties": false
      }
    },
    "updateTasks": {
      "type": "array",
      "items": {
        "type": "object",
        "properties": {
          "id": {
            "type": "string",
            "minLength": 1
          },
          "taskId": {
            "type": "string",
            "minLength": 1
          },
          "title": {
            "type": "string",
            "minLength": 1
          },
          "description": {
            "type": "string",
            "minLength": 1
          },
          "dependsOn": {
            "oneOf": [
              {
                "type": "string",
                "minLength": 1
              },
              {
                "type": "array",
                "items": {
                  "type": "string",
                  "minLength": 1
                }
              }
            ]
          },
          "priority": {
            "type": "integer"
          },
          "maxAttempts": {
            "type": "integer",
            "minimum": 1,
            "maximum": 5
          },
          "preset": {
            "type": "string"
          },
          "model": {
            "type": "string"
          },
          "tools": {
            "type": "array",
            "minItems": 1,
            "items": {
              "type": "string"
            }
          },
          "mcpServers": {
            "type": "array",
            "items": {
              "type": "string"
            }
          },
          "timeoutSec": {
            "type": "integer",
            "minimum": 0,
            "maximum": 86400
          },
          "retryBackoffSec": {
            "type": "integer",
            "minimum": 0,
            "maximum": 3600
          }
        },
        "additionalProperties": false
      }
    },
    "removeTasks": {
      "type": "array",
      "items": {
        "type": "string",
        "minLength": 1
      }
    },
    "dependencies": {
      "type": "array",
      "items": {
        "type": "object",
        "properties": {
          "taskId": {
            "type": "string",
            "minLength": 1
          },
          "dependsOn": {
            "oneOf": [
              {
                "type": "string",
                "minLength": 1
              },
              {
                "type": "array",
                "minItems": 1,
                "items": {
                  "type": "string",
                  "minLength": 1
                }
              }
            ]
          },
          "condition": {
            "type": "string",
            "enum": [
              "success",
              "completed",
              "failed"
            ]
          }
        },
        "required": [
          "taskId",
          "dependsOn"
        ],
        "additionalProperties": false
      }
    }
  },
  "required": [
    "graphId"
  ],
  "additionalProperties": false
}
```
