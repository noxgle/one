---
title: "Headless tasks with `one run`"
---

```bash
one run "fix the failing tests and summarize the changes"
one run "refactor the auth module" --provider openai --model gpt-4o --json
one run @task.txt --param component=auth
one run "implement feature X" --answer-file /tmp/answer.txt --steer-file /tmp/steer.txt
```

`one run <task>` runs the autonomy loop and prints its final summary. It is a
subcommand, not a `--mode` route. `@task.txt` expands the task from that file;
`--param name=value` substitutes `{{name}}` in the expanded task file. For this
subcommand, `--json` is a separate clean-output contract: it suppresses the
startup banner and instead prints exactly:

```json
{"summary":"...","goalSuccess":true,"finished":true}
```

The task command can cooperate with a human without an interactive UI:

- `--cooperation` is the legacy alias for `--confirm-tools --no-autonomous`:
  approval on, questions allowed. Approval prompts on stdin; EOF rejects.
- `--confirm-tools` / `--no-confirm-tools` and `--autonomous` /
  `--no-autonomous` control each axis for this run only.
- `--answer-file PATH` is the question channel. It does not enable approval.
  The question document is `{"kind":"question","id":"…","schemaVersion":2,
  "questions":[{"id":"…","question":"…","options":[{"id":"…","label":"…"}×3],
  "recommended_option":"…","recommendation_reason":"…"}],
  "additional_text_allowed":true}`; a legacy open question keeps
  `{"kind":"question","id":"…","question":"…"}`.
  Answer with `{"answers":[{"questionId":"…","selected_option":"…"}],
  "additional_text":"…"}`, using `"selected_option":"custom"` plus
  `"answer_text"` for a written answer; a plain string still answers an open
  question. `"cancelled":true` releases the form with the recommendations.
  Without the file, forms are released with their recommendations and open
  questions receive a deterministic “proceed with best judgment” answer;
  `--no-autonomous` without `--answer-file` is a usage error.
- `--steer-file PATH` polls for text, submits non-empty contents as steering,
  then clears the file. These channels are text-only.
- With `--json`, approval prompts go to stderr so stdout remains the result
  document.

Exit status is `0` only when the agent finishes with `goalSuccess`; `1` means a
failed, unfinished, aborted, or resumed-without-task result; `2` is usage or
validation failure. More generally, CLI validation errors use `2`; normal
subcommand failures use `1`. TUI and RPC processes normally exit `0` when
closed. `one run` writes a report to `reports.jsonl` when it has an agent dir.
