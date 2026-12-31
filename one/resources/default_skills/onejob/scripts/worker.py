#!/usr/bin/env python3
"""Run ONE headlessly and persist a concise, redacted text report."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TASK_FILE = Path(os.environ.get("ONEJOB_TASK_FILE", "/tmp/onejob-TODO.txt"))
REPORT_FILE = Path(os.environ.get("ONEJOB_REPORT_PATH", "/tmp/onejob-reports/unknown.txt"))


def _secret_values(value: Any, key: str = "") -> set[str]:
    secrets: set[str] = set()
    if isinstance(value, dict):
        for child_key, child in value.items():
            lowered = str(child_key).lower()
            if isinstance(child, str) and any(word in lowered for word in ("token", "secret", "password", "api_key", "apikey", "credential")):
                if len(child) >= 6:
                    secrets.add(child)
            else:
                secrets.update(_secret_values(child, lowered))
    elif isinstance(value, list):
        for child in value:
            secrets.update(_secret_values(child, key))
    return secrets


def _redact(text: str) -> str:
    candidates: set[str] = set()
    for secret_file in (Path("/config/auth.json"), Path("/config/provider-env.json")):
        if secret_file.is_file():
            try:
                candidates.update(_secret_values(json.loads(secret_file.read_text(encoding="utf-8"))))
            except (OSError, json.JSONDecodeError):
                pass
    candidates.update(value for key, value in os.environ.items() if any(part in key.lower() for part in ("token", "key", "secret")) and len(value) >= 8)
    for secret in sorted(candidates, key=len, reverse=True):
        text = text.replace(secret, "[REDACTED]")
    return re.sub(r"(gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{16,})", "[REDACTED]", text)


def _write_report(fields: dict[str, str]) -> None:
    REPORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = REPORT_FILE.with_suffix(REPORT_FILE.suffix + ".tmp")
    content = "\n".join(f"{key}: {value}" for key, value in fields.items()) + "\n"
    temporary.write_text(_redact(content), encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(REPORT_FILE)


def main() -> int:
    provider_env = Path("/config/provider-env.json")
    if provider_env.is_file():
        try:
            values = json.loads(provider_env.read_text(encoding="utf-8"))
            if isinstance(values, dict):
                os.environ.update({str(key): str(value) for key, value in values.items() if isinstance(value, str)})
        except (OSError, json.JSONDecodeError):
            pass
    started = datetime.now(timezone.utc).isoformat()
    job_id = os.environ.get("ONEJOB_ID", "unknown")
    try:
        prompt = TASK_FILE.read_text(encoding="utf-8").strip()
    except OSError as exc:
        _write_report({"Job ID": job_id, "Status": "failed", "Error": f"cannot read task: {exc}"})
        return 2

    policy = (
        "\n\nRemote onejob execution requirements:\n"
        "- Work only in /workspace.\n"
        "- Do not look for, print, copy, or transmit credentials.\n"
        "- Do not attempt to push to GitHub or create a pull request. A separate "
        "publisher handles that after this run.\n"
        "- Run relevant tests and checks.\n"
        "- Commit all intended changes on the current onejob branch before finishing. "
        "Do not commit credentials, local configuration, .env files, or generated secrets.\n"
    )
    task_path = Path("/tmp/onejob-task.txt")
    task_path.write_text(prompt + policy, encoding="utf-8")
    os.chmod(task_path, 0o600)

    command = ["one", "run", "--json", "--no-mcp", "--no-extensions", f"@{task_path}"]
    completed: subprocess.CompletedProcess[str] | None = None
    try:
        completed = subprocess.run(command, cwd="/workspace", capture_output=True, text=True, check=False)
        payload = json.loads(completed.stdout)
        summary = str(payload.get("summary") or "(no summary)")
        finished = bool(payload.get("finished"))
        success = bool(payload.get("goalSuccess")) and finished and completed.returncode == 0
        state = "succeeded" if success else "failed"
        fields = {
            "Job ID": job_id,
            "Status": state,
            "Started (UTC)": started,
            "Finished (UTC)": datetime.now(timezone.utc).isoformat(),
            "Goal success": str(bool(payload.get("goalSuccess"))).lower(),
            "ONE finished": str(finished).lower(),
            "Exit code": str(completed.returncode),
            "Summary": _redact(summary),
        }
        if completed.stderr.strip():
            fields["Diagnostics"] = _redact(completed.stderr.strip()[-3000:])
        _write_report(fields)
        return 0 if success else 1
    except (OSError, json.JSONDecodeError) as exc:
        fields = {
            "Job ID": job_id,
            "Status": "failed",
            "Started (UTC)": started,
            "Finished (UTC)": datetime.now(timezone.utc).isoformat(),
            "Error": _redact(f"ONE invocation failed: {type(exc).__name__}: {exc}"),
        }
        if completed is not None and completed.stderr.strip():
            fields["Diagnostics"] = _redact(completed.stderr.strip()[-3000:])
        _write_report(fields)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
