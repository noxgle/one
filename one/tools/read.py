# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import hashlib
import io
import os
import stat
import time
from pathlib import Path

from .common import resolve_to_cwd, truncate_head


def _read_tool(
    cwd: str,
    path: str,
    offset: int | None,
    limit: int | None,
    *,
    max_snapshot_bytes: int | None,
) -> tuple[dict, dict | None]:
    p = resolve_to_cwd(path, cwd)
    if not p.exists() or not p.is_file():
        raise FileNotFoundError(f"File not found: {path}")

    # Read and fingerprint from one descriptor. If a sibling atomically
    # replaces the path after open(), this read continues to see the original
    # inode and the manifest digest still matches the bytes returned below.
    with p.open("rb") as f:
        info_before = os.fstat(f.fileno())
        head = f.read(12)
        if head.startswith(b"\x89PNG\r\n\x1a\n") or head.startswith(b"\xff\xd8\xff") or (
            head.startswith(b"RIFF") and len(head) >= 12 and head[8:12] == b"WEBP"
        ):
            raise ValueError(
                f"File is an image ({path}). Use the 'read_image' tool with the same path to load it for vision inspection."
            )
        f.seek(0)
        observed_at = time.time()
        raw = f.read()
        info_after = os.fstat(f.fileno())

    # Match Path.read_text's UTF-8/ignore and universal-newline behavior.
    content = io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8", errors="ignore").read()
    lines = content.split("\n")
    start = max((offset or 1) - 1, 0)
    if start >= len(lines):
        raise ValueError(f"Offset {offset} is beyond end of file ({len(lines)} lines total)")

    selected = lines[start : start + limit] if limit is not None else lines[start:]
    # Prefixes are presentation metadata, not part of the file contents.
    # Number before truncating so prefixes count towards output limits.
    selected_text = "\n".join(
        f"{number}: {line}" for number, line in enumerate(selected, start=start + 1)
    ) if content else ""
    trunc = truncate_head(selected_text)
    output = trunc["content"]

    if trunc["truncated"]:
        end_line = start + trunc["outputLines"]
        output += f"\n\n[Showing lines {start+1}-{end_line} of {len(lines)}. Use offset={end_line+1} to continue.]"
    elif limit is not None and start + len(selected) < len(lines):
        next_offset = start + len(selected) + 1
        output += f"\n\n[{len(lines) - (start + len(selected))} more lines in file. Use offset={next_offset} to continue.]"

    result = {
        "content": [{"type": "text", "text": output}],
        "details": {"truncation": trunc if trunc["truncated"] else None},
    }

    snapshot = None
    if (
        max_snapshot_bytes is not None
        and stat.S_ISREG(info_before.st_mode)
        and stat.S_ISREG(info_after.st_mode)
        and info_before.st_size <= max_snapshot_bytes
        and info_after.st_size <= max_snapshot_bytes
        and len(raw) <= max_snapshot_bytes
    ):
        display = str(p)
        try:
            display = str(p.resolve().relative_to(Path(cwd).resolve()))
        except (OSError, ValueError):
            pass
        snapshot = {
            "kind": "read",
            "ref": display,
            "label": p.name,
            "mediaType": "",
            "sizeBytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "mtime": float(info_after.st_mtime),
            "observedAt": observed_at,
            "taskId": None,
            "attemptId": None,
        }

    return result, snapshot


def read_tool(cwd: str, path: str, offset: int | None = None, limit: int | None = None) -> dict:
    result, _ = _read_tool(cwd, path, offset, limit, max_snapshot_bytes=None)
    return result


def read_tool_with_snapshot(
    cwd: str,
    path: str,
    offset: int | None = None,
    limit: int | None = None,
    *,
    max_snapshot_bytes: int,
) -> tuple[dict, dict | None]:
    """Read a text file and fingerprint the exact bytes used for its response."""
    return _read_tool(cwd, path, offset, limit, max_snapshot_bytes=max_snapshot_bytes)
