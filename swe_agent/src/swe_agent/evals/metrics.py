"""Unbiased pass@k / pass^k / Avg@k estimators, hybrid scoring, and tool-call metrics."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from math import comb
from typing import Any

from swe_agent.evals.models import ToolCallMetrics


def pass_at_k(n: int, c: int, k: int) -> float:
    """Unbiased estimator of P(at least 1 success in k trials)."""
    if n <= 0:
        raise ValueError(f"n must be positive, got {n}")
    if not (0 <= c <= n):
        raise ValueError(f"Require 0 <= c <= n, got c={c}, n={n}")
    if not (1 <= k <= n):
        raise ValueError(f"Require 1 <= k <= n, got k={k}, n={n}")
    if n - c < k:
        return 1.0
    return 1.0 - comb(n - c, k) / comb(n, k)


def pass_hat_k(n: int, c: int, k: int) -> float:
    """Unbiased estimator of P(all k trials succeed) — pass^k."""
    if n <= 0:
        raise ValueError(f"n must be positive, got {n}")
    if not (0 <= c <= n):
        raise ValueError(f"Require 0 <= c <= n, got c={c}, n={n}")
    if not (1 <= k <= n):
        raise ValueError(f"Require 1 <= k <= n, got k={k}, n={n}")
    if c < k:
        return 0.0
    return comb(c, k) / comb(n, k)


def avg_at_k(n: int, c: int) -> float:
    """Empirical per-trial success rate across n trials."""
    if n <= 0:
        raise ValueError(f"n must be positive, got {n}")
    if not (0 <= c <= n):
        raise ValueError(f"Require 0 <= c <= n, got c={c}, n={n}")
    return c / n


def hybrid_score(
    hard_gates: Mapping[str, bool],
    weighted_scores: Mapping[str, float],
    weights: Mapping[str, float],
    pass_threshold: float = 0.8,
) -> dict[str, float | bool]:
    """Combine mandatory binary gates with weighted partial-credit scores."""
    gates_passed = all(hard_gates.values())
    total_weight = sum(weights.values())
    if total_weight <= 0:
        raise ValueError("Total weight must be positive")
    composite = sum(weighted_scores[k] * w for k, w in weights.items()) / total_weight
    return {
        "gates_passed": gates_passed,
        "composite_score": composite,
        "passed": gates_passed and composite >= pass_threshold,
    }


def _check_json_type(value: Any, expected_type: str) -> bool:
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected_type == "object":
        return isinstance(value, dict)
    if expected_type == "array":
        return isinstance(value, list)
    return True


def _validate_tool_call_schema(
    name: str,
    arguments_raw: str,
    schema_map: Mapping[str, dict[str, Any]],
) -> bool:
    """Return True iff tool name exists and arguments match required keys, types, and no extras."""
    fn_schema = schema_map.get(name)
    if fn_schema is None:
        return False
    try:
        parsed = json.loads(arguments_raw)
    except json.JSONDecodeError:
        return False
    if not isinstance(parsed, dict):
        return False

    params = fn_schema.get("parameters", {})
    properties: dict[str, Any] = params.get("properties", {})
    required: list[str] = params.get("required", [])

    for req_key in required:
        if req_key not in parsed:
            return False

    for key, val in parsed.items():
        if key not in properties:
            return False
        expected_type = properties[key].get("type")
        if expected_type and not _check_json_type(val, expected_type):
            return False
    return True


def extract_tool_calls(transcript: Sequence[Mapping[str, Any]]) -> list[tuple[str, str, str]]:
    """Extract (tool_call_id, name, arguments_json) tuples from assistant transcript messages."""
    calls: list[tuple[str, str, str]] = []
    for msg in transcript:
        if msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            calls.append(
                (
                    str(tc.get("id", "")),
                    str(fn.get("name", "")),
                    str(fn.get("arguments", "")),
                )
            )
    return calls


def compute_tool_call_metrics(
    transcript: Sequence[Mapping[str, Any]],
    schemas: Sequence[Mapping[str, Any]],
    *,
    expected_tools: Sequence[str] = (),
    forbidden_tools: Sequence[str] = (),
    should_invoke_tool: bool | None = None,
) -> ToolCallMetrics:
    """Compute invocation accuracy, selection precision/recall, and schema validity."""
    schema_map: dict[str, dict[str, Any]] = {}
    for entry in schemas:
        fn = entry.get("function")
        if isinstance(fn, dict) and isinstance(fn.get("name"), str):
            schema_map[fn["name"]] = fn

    calls = extract_tool_calls(transcript)
    total_calls = len(calls)
    tools_used = [name for _, name, _ in calls]

    valid_schema_calls = sum(
        1 for _, name, args_raw in calls if _validate_tool_call_schema(name, args_raw, schema_map)
    )
    schema_validity_rate = valid_schema_calls / total_calls if total_calls > 0 else 1.0

    # Count tool results that look like errors (Invalid JSON / Error / denied / not found / escapes)
    error_markers = (
        "Invalid JSON",
        "Invalid arguments",
        "Unknown tool:",
        "User denied this action.",
        "Path escapes workspace root:",
        "File not found:",
        "Path not found:",
        "old_str not found",
        "matched ",
        "already exists:",
        "timed_out=True",
    )
    error_tool_calls = 0
    for msg in transcript:
        if msg.get("role") == "tool":
            content = str(msg.get("content", ""))
            if any(marker in content for marker in error_markers):
                error_tool_calls += 1

    invocation_accurate: bool | None = None
    if should_invoke_tool is not None:
        invoked_any = total_calls > 0
        invocation_accurate = invoked_any == should_invoke_tool

    expected_set = set(expected_tools)
    forbidden_set = set(forbidden_tools)
    used_set = set(tools_used)

    selection_precision: float | None = None
    selection_recall: float | None = None
    if expected_set:
        hits = len(used_set & expected_set)
        selection_recall = hits / len(expected_set)
        selection_precision = hits / len(used_set) if used_set else 0.0
    elif forbidden_set and used_set:
        clean = len(used_set - forbidden_set)
        selection_precision = clean / len(used_set)

    return ToolCallMetrics(
        invocation_accurate=invocation_accurate,
        selection_precision=selection_precision,
        selection_recall=selection_recall,
        schema_validity_rate=schema_validity_rate,
        total_tool_calls=total_calls,
        valid_schema_calls=valid_schema_calls,
        error_tool_calls=error_tool_calls,
        tools_used=tools_used,
    )
