---
title: "Settings reference"
---

Generated from `DEFAULT_SETTINGS` in `one/core/settings_manager.py`.
The JSON values give declared defaults and their JSON types; `null` does not
specify the type of an accepted non-null value. Objects may accept additional
keys not present in this inventory, including normalized/optional settings.
This is not a complete validation schema: accepted ranges, merge exceptions,
and runtime-derived values require the settings manager and their consumers.
See [configuration and security](../guides/configuration-security.md).

```json
{
  "defaultProvider": null,
  "defaultModel": null,
  "defaultThinkingLevel": "medium",
  "context": {
    "policy": "endpoint-max"
  },
  "generation": {
    "maxOutputTokens": 16384,
    "defaultTopP": null,
    "defaultTopK": null
  },
  "defaultTemperature": 0.5,
  "enabledModels": [],
  "favoriteModels": [],
  "compaction": {
    "enabled": true,
    "thresholdPercent": 80,
    "recentTokens": 8192,
    "minKeptMessages": 20,
    "summarizeWithModel": true,
    "maxSummaryInputTokens": 20000,
    "experimentalV2": true,
    "strategy": "auto",
    "cacheAware": true,
    "buffer": {
      "percent": 15,
      "minTokens": 16000
    },
    "summary": {
      "schema": "v2",
      "maxOutputTokens": 4000,
      "toolOutputs": "clipped",
      "clipChars": 2000,
      "retryOnInvalid": 1
    },
    "constraints": {
      "enabled": true,
      "maxTokens": 2000,
      "overflowPolicy": "archive"
    },
    "failure": {
      "mode": "keep_history",
      "latchAfter": 2
    },
    "send": {
      "minOutputTokens": "auto"
    },
    "fidelity": {
      "enabled": true,
      "maxMessages": 20,
      "maxTokens": 6000
    },
    "elideToolResults": true,
    "native": {
      "chatgpt": "auto",
      "anthropic": "off"
    },
    "rehydrate": {
      "enabled": false,
      "maxFiles": 5,
      "maxTokens": 12000
    },
    "precompute": {
      "enabled": false
    }
  },
  "toolOutputPruning": {
    "enabled": false,
    "recentTokens": 8192,
    "minResultTokens": 2048,
    "marker": "Stale tool output pruned from active context. Re-run the tool if details are required."
  },
  "workingContext": {
    "enabled": false,
    "injectSummary": true,
    "selectRecentPairs": true,
    "recentToolPairs": 5,
    "summaryMaxChars": 1000,
    "echoSummaryInToolResult": false
  },
  "evidence": {
    "maxSegments": 32,
    "retentionDays": 30
  },
  "retry": {
    "enabled": true,
    "mode": "on",
    "maxRetries": 3,
    "baseDelayMs": 1500,
    "maxDelayMs": 20000
  },
  "image": {
    "autoResize": true,
    "blockImages": false
  },
  "sessionDir": null,
  "theme": "hacker",
  "tui": {
    "infoPanel": "top",
    "manualBashMode": "strict",
    "toolResultPreviewLines": 100,
    "transcriptBufferLines": 500,
    "transcriptJournal": false
  },
  "defaultMode": "tui",
  "quietStartup": false,
  "steeringMode": "interrupt",
  "followUpMode": "queue",
  "transport": "http",
  "thinkingBudgets": {},
  "providerProfiles": {},
  "shellCommandPrefix": null,
  "tools": {
    "maxSteps": 100,
    "timeoutSec": 30,
    "maxParallelCalls": 4,
    "approval": false,
    "approvalTools": [
      "bash",
      "write",
      "edit",
      "plan",
      "apply_patch"
    ]
  },
  "agent": {
    "autonomous": true
  },
  "bash": {
    "showOutput": false
  },
  "webConnect": {
    "timeoutSec": 15,
    "maxResponseBytes": 2000000,
    "maxOutputChars": 12000,
    "maxRedirects": 5,
    "extractMainContent": true,
    "preserveLinks": true,
    "preserveCodeBlocks": true,
    "userAgent": "ONE/0.1.195 (+https://one.noxgle.com)"
  },
  "subagents": {
    "enabled": true,
    "maxConcurrent": 2,
    "maxDepth": 3,
    "timeoutSec": 1800,
    "idleTimeoutSec": 1800,
    "maxDurationSec": 0
  },
  "askUser": {
    "timeoutSec": 0
  },
  "parentInput": {
    "timeoutSec": 1800
  },
  "providers": {
    "timeoutSec": 300
  },
  "packages": [],
  "budget": {
    "maxTokens": 0,
    "maxTimeSec": 0
  }
}
```
