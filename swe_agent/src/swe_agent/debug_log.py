"""Temporary color-coded lifecycle logger for debugging live runs (safe to remove later)."""

from __future__ import annotations

import os
import sys

_ENABLED = False
_RESET = "\033[0m"
_BOLD = "\033[1m"
_DIM = "\033[2m"

_STAGE_COLORS = {
    "DATASET": "\033[34m",     # blue
    "DOCKER": "\033[35m",      # magenta
    "LLM_REQ": "\033[36m",     # cyan
    "LLM_RES": "\033[32m",     # green
    "LLM_WARN": "\033[33m",    # yellow
    "TOOL": "\033[93m",        # bright yellow
    "TOOL_ERR": "\033[31m",    # red
    "TASK": "\033[96m",        # bright cyan
    "EVAL": "\033[95m",        # bright magenta
    "ERROR": "\033[91m",       # bright red
}


def _use_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    return sys.stderr.isatty()


def preview(text: str, limit: int = 180) -> str:
    """Collapse whitespace and truncate text for single-line log previews."""
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 3] + "..."


def set_enabled(enabled: bool) -> None:
    """Enable or disable debug lifecycle logging."""
    global _ENABLED
    _ENABLED = enabled


def emit(stage: str, message: str, *, detail: str | None = None) -> None:
    """Print a color-coded lifecycle event to stderr when enabled."""
    if not _ENABLED:
        return
    if _use_color():
        color = _STAGE_COLORS.get(stage, "\033[37m")
        tag = f"{_BOLD}{color}[{stage:<8}]{_RESET}"
        line = f"{tag} {message}"
        if detail:
            line += f"\n           {_DIM}{detail}{_RESET}"
    else:
        line = f"[{stage:<8}] {message}"
        if detail:
            line += f"\n           {detail}"
    print(line, file=sys.stderr, flush=True)
