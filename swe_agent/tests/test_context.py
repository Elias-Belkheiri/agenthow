"""Tests for ContextManager, estimate_tokens, and BudgetTracker."""

from __future__ import annotations

import copy
import pytest

from swe_agent.context import BudgetTracker, ContextManager, estimate_tokens
from swe_agent.llm.protocol import LLMResponse
from swe_agent.models import BudgetConfig, StopReason


def _make_tool_call(call_id: str, name: str, args: str = "{}") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": args},
    }


def _make_assistant_msg(tool_calls: list[dict], content: str = "") -> dict:
    return {"role": "assistant", "content": content, "tool_calls": tool_calls}


def _make_tool_msg(call_id: str, content: str) -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


class TestEstimateTokens:
    def test_returns_positive_integer_for_messages(self) -> None:
        messages = [
            {"role": "system", "content": "You are a helpful coding agent."},
            {"role": "user", "content": "Fix the bug in foo.py"},
        ]
        est = estimate_tokens(messages)
        assert isinstance(est, int)
        assert est > 0

    def test_returns_positive_integer_for_empty_list(self) -> None:
        est = estimate_tokens([])
        assert isinstance(est, int)
        assert est >= 1

    def test_scales_with_message_length(self) -> None:
        short = [{"role": "user", "content": "hi"}]
        long = [{"role": "user", "content": "x" * 3000}]
        assert estimate_tokens(long) > estimate_tokens(short)
        assert estimate_tokens(long) >= 1000


class TestContextManager:
    def test_under_threshold_returns_shallow_copy_unchanged(self) -> None:
        budget = BudgetConfig(max_context_tokens=10_000, recent_turns_to_keep=2)
        cm = ContextManager(budget)
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "task"},
            _make_assistant_msg([_make_tool_call("c1", "read_file")]),
            _make_tool_msg("c1", "a" * 800),
        ]

        result, compacted = cm.prepare(messages)

        assert result == messages
        assert result is not messages
        assert compacted == 0

    def test_over_threshold_pins_prefix_and_keeps_recent_turns_and_masks_older_tools(
        self,
    ) -> None:
        # 75% of 1000 = 750 tokens (~2250 chars). Make messages well over 750 tokens.
        budget = BudgetConfig(max_context_tokens=1000, recent_turns_to_keep=2)
        cm = ContextManager(budget)

        messages = [
            {"role": "system", "content": "system prompt"},
            {"role": "user", "content": "initial problem statement"},
            # Turn 1 (older)
            _make_assistant_msg([_make_tool_call("c1", "read_file")]),
            _make_tool_msg("c1", "x" * 1200),
            # Turn 2 (older, standalone user nudge)
            {"role": "user", "content": "please keep going"},
            # Turn 3 (older, multi-tool turn: one >500, one <=500)
            _make_assistant_msg(
                [_make_tool_call("c2", "bash"), _make_tool_call("c3", "grep")]
            ),
            _make_tool_msg("c2", "y" * 900),
            _make_tool_msg("c3", "short output"),
            # Turn 4 (recent)
            _make_assistant_msg([_make_tool_call("c4", "read_file")]),
            _make_tool_msg("c4", "z" * 1000),
            # Turn 5 (recent)
            _make_assistant_msg([_make_tool_call("c5", "bash")]),
            _make_tool_msg("c5", "w" * 1000),
        ]
        original_snapshot = copy.deepcopy(messages)

        result, compacted = cm.prepare(messages)

        # Original messages must not be mutated
        assert messages == original_snapshot
        # Pinned system + initial user
        assert result[0] == messages[0]
        assert result[1] == messages[1]
        # Compacted count: c1 (1200) and c2 (900) -> 2
        assert compacted == 2
        # Turn 1 assistant intact, tool c1 masked
        assert result[2] == messages[2]
        assert (
            result[3]["content"]
            == "[omitted older tool output: 1200 chars from read_file \u2014 re-read if needed]"
        )
        # Turn 2 user nudge intact
        assert result[4] == messages[4]
        # Turn 3 assistant intact, c2 masked, c3 (<=500) intact
        assert result[5] == messages[5]
        assert (
            result[6]["content"]
            == "[omitted older tool output: 900 chars from bash \u2014 re-read if needed]"
        )
        assert result[7] == messages[7]
        # Turns 4 and 5 kept verbatim
        assert result[8:] == messages[8:]

    def test_unknown_tool_call_id_falls_back_to_tool_name(self) -> None:
        budget = BudgetConfig(max_context_tokens=500, recent_turns_to_keep=1)
        cm = ContextManager(budget)
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr"},
            _make_assistant_msg([]),
            _make_tool_msg("unknown_id", "q" * 2000),
            _make_assistant_msg([_make_tool_call("c2", "bash")]),
            _make_tool_msg("c2", "ok"),
        ]

        result, compacted = cm.prepare(messages)

        assert compacted == 1
        assert (
            result[3]["content"]
            == "[omitted older tool output: 2000 chars from tool \u2014 re-read if needed]"
        )

    def test_emergency_compaction_keep_turns_override(self) -> None:
        budget = BudgetConfig(max_context_tokens=100_000, recent_turns_to_keep=6)
        cm = ContextManager(budget)
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr"},
            _make_assistant_msg([_make_tool_call("c1", "read_file")]),
            _make_tool_msg("c1", "a" * 600),
            _make_assistant_msg([_make_tool_call("c2", "bash")]),
            _make_tool_msg("c2", "b" * 600),
            _make_assistant_msg([_make_tool_call("c3", "read_file")]),
            _make_tool_msg("c3", "c" * 600),
            _make_assistant_msg([_make_tool_call("c4", "bash")]),
            _make_tool_msg("c4", "d" * 600),
        ]

        res_3, compacted_3 = cm.prepare(messages, keep_turns=3)
        assert compacted_3 == 1
        assert res_3[3]["content"].startswith("[omitted older tool output: 600 chars from read_file")
        assert res_3[5]["content"] == "b" * 600

        res_1, compacted_1 = cm.prepare(messages, keep_turns=1)
        assert compacted_1 == 3
        assert res_1[3]["content"].startswith("[omitted older tool output:")
        assert res_1[5]["content"].startswith("[omitted older tool output:")
        assert res_1[7]["content"].startswith("[omitted older tool output:")
        assert res_1[9]["content"] == "d" * 600


class TestBudgetTracker:
    def test_within_limits_returns_none(self) -> None:
        now = 100.0
        budget = BudgetConfig(
            max_steps=5,
            max_input_tokens=1000,
            max_output_tokens=500,
            max_wall_seconds=60.0,
        )
        tracker = BudgetTracker(budget, clock=lambda: now)
        assert tracker.check_before_step() is None

        stop = tracker.record_response(
            LLMResponse(
                content="ok",
                input_tokens=200,
                output_tokens=50,
                reasoning_tokens=25,
                retries=1,
            )
        )
        assert stop is None
        assert tracker.steps_used == 1
        assert tracker.input_tokens == 200
        assert tracker.output_tokens == 75
        assert tracker.retries == 1
        assert tracker.check_before_step() is None

    def test_check_before_step_budget_steps(self) -> None:
        budget = BudgetConfig(max_steps=2)
        tracker = BudgetTracker(budget, clock=lambda: 0.0)
        tracker.record_response(LLMResponse(content="1", input_tokens=10, output_tokens=5))
        assert tracker.check_before_step() is None
        tracker.record_response(LLMResponse(content="2", input_tokens=10, output_tokens=5))
        assert tracker.check_before_step() == StopReason.BUDGET_STEPS

    def test_budget_tokens_input_and_output_with_reasoning(self) -> None:
        budget = BudgetConfig(max_input_tokens=500, max_output_tokens=100)
        tracker = BudgetTracker(budget, clock=lambda: 0.0)

        # Output + reasoning hits max_output_tokens (60 + 40 == 100)
        stop = tracker.record_response(
            LLMResponse(
                content="ok",
                input_tokens=100,
                output_tokens=60,
                reasoning_tokens=40,
            )
        )
        assert stop == StopReason.BUDGET_TOKENS
        assert tracker.check_before_step() == StopReason.BUDGET_TOKENS

        # Input hits max_input_tokens
        tracker2 = BudgetTracker(budget, clock=lambda: 0.0)
        stop2 = tracker2.record_response(
            LLMResponse(content="ok", input_tokens=500, output_tokens=10)
        )
        assert stop2 == StopReason.BUDGET_TOKENS
        assert tracker2.check_before_step() == StopReason.BUDGET_TOKENS

    def test_budget_time(self) -> None:
        clock_val = [10.0]
        budget = BudgetConfig(max_wall_seconds=30.0)
        tracker = BudgetTracker(budget, clock=lambda: clock_val[0])

        assert tracker.check_before_step() is None
        clock_val[0] = 40.0
        assert tracker.check_before_step() == StopReason.BUDGET_TIME
        stop = tracker.record_response(
            LLMResponse(content="ok", input_tokens=10, output_tokens=5)
        )
        assert stop == StopReason.BUDGET_TIME
