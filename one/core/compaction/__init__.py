"""Pure compaction policy and retention planning; no session mutation."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one

from one.core.compaction.retention import TruncationPlan, force_truncate

__all__ = ["TruncationPlan", "force_truncate"]
