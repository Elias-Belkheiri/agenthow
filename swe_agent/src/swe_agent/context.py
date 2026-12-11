"""Context window management (observation masking) and budget tracking."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

from swe_agent.llm.protocol import LLMResponse
from swe_agent.models import BudgetConfig, StopReason

_COMPACT_THRESHOLD_RATIO = 0.75
_TOOL_OUTPUT_MASK_CHARS = 500


def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    """Return a conservative positive integer token estimate for serialized messages."""
    serialized = json.dumps(messages, default=str)
    return max(1, len(serialized) // 3)


def _group_turns(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group messages after the pinned prefix into turns.

    A turn starts at an ``assistant`` message and includes its following ``tool``
    messages, or is a standalone ``user`` (or other non-assistant/tool) message.
    """
    turns: list[list[dict[str, Any]]] = []
    current_turn: list[dict[str, Any]] = []

    for msg in messages:
        role = msg.get("role")
        if role == "assistant":
            if current_turn:
                turns.append(current_turn)
            current_turn = [msg]
        elif role == "tool":
            if not current_turn:
                current_turn = [msg]
            else:
                current_turn.append(msg)
        else:
            if current_turn:
                turns.append(current_turn)
                current_turn = []
            turns.append([msg])

    if current_turn:
        turns.append(current_turn)
    return turns


def _extract_tool_names(msg: dict[str, Any], tool_names: dict[str, str]) -> None:
    """Record ``tool_call_id -> tool_name`` mappings from an assistant message."""
    tool_calls = msg.get("tool_calls")
    if not isinstance(tool_calls, list):
        return
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        tc_id = tc.get("id")
        fn = tc.get("function")
        name = fn.get("name") if isinstance(fn, dict) else tc.get("name")
        if tc_id and name:
            tool_names[str(tc_id)] = str(name)


class ContextManager:
    """Applies observation masking to older tool outputs when context grows large."""

    def __init__(self, budget: BudgetConfig) -> None:
        self.budget = budget
        self.compacted_count: int = 0

    def prepare(
        self,
        messages: list[dict[str, Any]],
        *,
        keep_turns: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return a prepared copy of ``messages``, masking older large tool outputs if needed."""
        self.compacted_count = 0

        if keep_turns is None:
            threshold = self.budget.max_context_tokens * _COMPACT_THRESHOLD_RATIO
            if estimate_tokens(messages) <= threshold:
                return list(messages)

        if len(messages) <= 2:
            return list(messages)

        prefix = list(messages[:2])
        turns = _group_turns(messages[2:])
        turns_to_keep = max(
            0,
            self.budget.recent_turns_to_keep if keep_turns is None else keep_turns,
        )

        if turns_to_keep == 0:
            older_turns = turns
            recent_turns: list[list[dict[str, Any]]] = []
        else:
            older_turns = turns[:-turns_to_keep]
            recent_turns = turns[-turns_to_keep:]

        tool_names: dict[str, str] = {}
        prepared: list[dict[str, Any]] = prefix

        for turn in older_turns:
            for msg in turn:
                role = msg.get("role")
                if role == "assistant":
                    _extract_tool_names(msg, tool_names)
                    prepared.append(msg)
                elif role == "tool":
                    content = msg.get("content", "")
                    if isinstance(content, str) and len(content) > _TOOL_OUTPUT_MASK_CHARS:
                        call_id = str(msg.get("tool_call_id", ""))
                        tool_name = tool_names.get(call_id) or str(msg.get("name") or "tool")
                        stub = (
                            f"[omitted older tool output: {len(content)} chars "
                            f"from {tool_name} \u2014 re-read if needed]"
                        )
                        prepared.append({**msg, "content": stub})
                        self.compacted_count += 1
                    else:
                        prepared.append(msg)
                else:
                    prepared.append(msg)

        for turn in recent_turns:
            prepared.extend(turn)

        return prepared


class BudgetTracker:
    """Tracks step, token, retry, and wall-clock budgets across an agent run."""

    def __init__(
        self,
        budget: BudgetConfig,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.budget = budget
        self._clock = clock
        self._start = clock()
        self.steps_used: int = 0
        self.input_tokens: int = 0
        self.output_tokens: int = 0
        self.retries: int = 0

    @property
    def elapsed_seconds(self) -> float:
        """Elapsed wall-clock seconds since tracker initialization."""
        return self._clock() - self._start

    def check_before_step(self) -> StopReason | None:
        """Check whether any budget limit has been reached before starting a step."""
        if self.steps_used >= self.budget.max_steps:
            return StopReason.BUDGET_STEPS
        if (
            self.input_tokens >= self.budget.max_input_tokens
            or self.output_tokens >= self.budget.max_output_tokens
        ):
            return StopReason.BUDGET_TOKENS
        if self.elapsed_seconds >= self.budget.max_wall_seconds:
            return StopReason.BUDGET_TIME
        return None

    def record_response(self, resp: LLMResponse) -> StopReason | None:
        """Record usage from an LLM response and return a StopReason if token/time budget exceeded."""
        self.steps_used += 1
        self.input_tokens += resp.input_tokens
        self.output_tokens += resp.output_tokens + resp.reasoning_tokens
        self.retries += resp.retries

        if (
            self.input_tokens >= self.budget.max_input_tokens
            or self.output_tokens >= self.budget.max_output_tokens
        ):
            return StopReason.BUDGET_TOKENS
        if self.elapsed_seconds >= self.budget.max_wall_seconds:
            return StopReason.BUDGET_TIME
        return None
