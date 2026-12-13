# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Environment variables: TRIODITIS_<NAME>. (The pre-rename SWITCHBOARD_* names were dropped in 0.5.)"""

from __future__ import annotations

import os


def env(name: str, default: str | None = None) -> str | None:
    return os.environ.get("TRIODITIS_" + name) or default


def env_flag(name: str) -> bool:
    """TRIODITIS_<NAME> as a yes/no: "1", "true", "yes" and "on" (any case) mean yes; unset, "0", "false" or anything
    else mean no, so `TRIODITIS_QUIET=0` written out to be explicit keeps the lines on."""
    return (env(name) or "").strip().lower() in ("1", "true", "yes", "on")
