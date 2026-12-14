"""Tests for TaskController agent loop and prompts."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from swe_agent.controller import TaskController
from swe_agent.llm.protocol import LLMResponse
from swe_agent.models import (
    BudgetConfig,
    ContainerLostError,
    ContainerSpawnError,
    ContextLengthExceededError,
    FatalProviderError,
    ProviderUnavailableError,
    RateLimitError,
    StepRecord,
    StopReason,
    TaskSpec,
    ToolCall,
)
from swe_agent.prompts import SYSTEM_PROMPT, build_user_prompt
from swe_agent.runtime.protocol import ExecResult


class FakeLLMClient:
    """Scripted fake LLM client recording every call."""

    def __init__(self, responses: list[LLMResponse | Exception]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int | None = None,
        timeout_sec: float = 120.0,
    ) -> LLMResponse:
        self.calls.append(
            {
                "messages": list(messages),
                "tools": tools,
                "max_tokens": max_tokens,
                "timeout_sec": timeout_sec,
            }
        )
        if not self._responses:
            raise AssertionError("FakeLLMClient ran out of scripted responses")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeContainerSession:
    """In-memory fake container session supporting exec and lifecycle tracking."""

    def __init__(
        self,
        *,
        diff_output: str = "diff --git a/foo.py b/foo.py\n+fixed\n",
        running: bool = True,
        fail_with_lost_on_exec: bool = False,
    ) -> None:
        self._container_id = "fake-container-123"
        self.diff_output = diff_output
        self.running = running
        self.fail_with_lost_on_exec = fail_with_lost_on_exec
        self.closed = False
        self.exec_calls: list[list[str]] = []

    @property
    def container_id(self) -> str:
        return self._container_id

    def exec(
        self,
        cmd: list[str],
        *,
        stdin: bytes | None = None,
        timeout_sec: float = 60.0,
        workdir: str | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecResult:
        self.exec_calls.append(list(cmd))
        if cmd[:3] == ["git", "-c", "core.fileMode=false"] and cmd[3:] == ["diff"]:
            return ExecResult(exit_code=0, stdout=self.diff_output, stderr="")
        if self.fail_with_lost_on_exec:
            self.running = False
            raise ContainerLostError("container died mid-exec")
        if cmd[:2] == ["python3", "-c"]:
            payload = json.loads((stdin or b"{}").decode("utf-8"))
            if "old_str" in payload:
                return ExecResult(exit_code=0, stdout=f"Edited {payload['path']}.\n", stderr="")
            if "content" in payload:
                return ExecResult(exit_code=0, stdout=f"Wrote bytes to {payload['path']}.\n", stderr="")
            return ExecResult(
                exit_code=0,
                stdout=f"[File: {payload['path']} — showing lines 1-1 of 1 total]\n1: code\n",
                stderr="",
            )
        if cmd[:2] == ["bash", "-lc"]:
            return ExecResult(exit_code=0, stdout="1 passed\n", stderr="")
        return ExecResult(exit_code=0, stdout="", stderr="")

    def is_running(self) -> bool:
        return self.running

    def close(self) -> None:
        self.closed = True
        self.running = False


class FakeContainerRuntime:
    """Fake ContainerRuntime yielding a scripted FakeContainerSession or raising on spawn."""

    def __init__(
        self,
        session: FakeContainerSession | None = None,
        *,
        spawn_error: Exception | None = None,
    ) -> None:
        self._session = session or FakeContainerSession()
        self._spawn_error = spawn_error
        self.session_calls: list[dict[str, Any]] = []

    def check_available(self) -> None:
        return None

    @contextmanager
    def session(
        self,
        image: str,
        *,
        run_id: str,
        task_id: str,
        workdir: str = "/testbed",
        platform: str | None = None,
    ) -> Iterator[FakeContainerSession]:
        self.session_calls.append(
            {
                "image": image,
                "run_id": run_id,
                "task_id": task_id,
                "workdir": workdir,
                "platform": platform,
            }
        )
        if self._spawn_error is not None:
            raise self._spawn_error
        try:
            yield self._session
        finally:
            self._session.close()

    def cleanup_by_run_id(self, run_id: str | None = None) -> list[str]:
        return []


def _sample_task(*, hints_text: str = "") -> TaskSpec:
    return TaskSpec(
        instance_id="django__django-12345",
        repo="django/django",
        problem_statement="QuerySet.filter() crashes on None.",
        hints_text=hints_text,
    )


def _read_trace(trace_path: Path) -> list[StepRecord]:
    lines = trace_path.read_text(encoding="utf-8").strip().splitlines()
    return [StepRecord.model_validate_json(line) for line in lines]


def test_prompts_contain_workflow_and_task_details() -> None:
    assert "edit_file" in SYSTEM_PROMPT
    assert "bash" in SYSTEM_PROMPT
    assert "finish" in SYSTEM_PROMPT
    assert "/testbed" in SYSTEM_PROMPT

    task = _sample_task(hints_text="Look at sql/query.py")
    user_prompt = build_user_prompt(task)
    assert "django/django" in user_prompt
    assert "django__django-12345" in user_prompt
    assert "QuerySet.filter() crashes on None." in user_prompt
    assert "Look at sql/query.py" in user_prompt


def test_happy_path_runs_tools_writes_trace_and_exports_patch(tmp_path: Path) -> None:
    trace_path = tmp_path / "traces" / "steps.jsonl"
    session = FakeContainerSession(diff_output="diff --git a/a.py b/a.py\n+fix\n")
    runtime = FakeContainerRuntime(session)
    llm = FakeLLMClient(
        [
            LLMResponse(
                content="Let me read the file.",
                tool_calls=(ToolCall(id="c1", name="read_file", arguments_json='{"path": "a.py"}'),),
                input_tokens=100,
                output_tokens=20,
            ),
            LLMResponse(
                content="",
                tool_calls=(
                    ToolCall(
                        id="c2",
                        name="edit_file",
                        arguments_json='{"path": "a.py", "old_str": "old", "new_str": "new"}',
                    ),
                ),
                input_tokens=150,
                output_tokens=30,
            ),
            LLMResponse(
                content="",
                tool_calls=(ToolCall(id="c3", name="bash", arguments_json='{"command": "pytest"}'),),
                input_tokens=200,
                output_tokens=25,
            ),
            LLMResponse(
                content="",
                tool_calls=(ToolCall(id="c4", name="finish", arguments_json='{"summary": "fixed"}'),),
                input_tokens=250,
                output_tokens=15,
            ),
        ]
    )

    controller = TaskController(llm, runtime)
    result = controller.solve(_sample_task(), run_id="run-1", trace_path=trace_path)

    assert result.stop_reason == StopReason.FINISHED
    assert result.finish_summary == "fixed"
    assert result.patch == "diff --git a/a.py b/a.py\n+fix\n"
    assert result.steps_used == 4
    assert result.input_tokens == 700
    assert result.output_tokens == 90
    assert session.closed is True

    records = _read_trace(trace_path)
    assert len(records) == 4
    assert [r.step for r in records] == [1, 2, 3, 4]
    assert records[0].tool_calls[0].name == "read_file"
    assert records[3].tool_results[0].finished is True

    # Verify OpenAI message serialization on the final LLM call
    final_messages = llm.calls[-1]["messages"]
    assistant_msgs = [m for m in final_messages if m["role"] == "assistant"]
    assert assistant_msgs[0]["tool_calls"][0]["type"] == "function"
    assert assistant_msgs[0]["tool_calls"][0]["function"]["name"] == "read_file"
    assert assistant_msgs[1]["content"] is None
    tool_msgs = [m for m in final_messages if m["role"] == "tool"]
    assert tool_msgs[0]["tool_call_id"] == "c1"


def test_plain_text_nudge_recovers_then_stops_on_two_consecutive() -> None:
    session = FakeContainerSession(diff_output="diff --git a/a.py b/a.py\n+x\n")
    runtime = FakeContainerRuntime(session)
    llm = FakeLLMClient(
        [
            LLMResponse(content="I think the bug is in a.py.", tool_calls=(), input_tokens=50, output_tokens=10),
            LLMResponse(
                content="",
                tool_calls=(ToolCall(id="c1", name="finish", arguments_json='{"summary": "done"}'),),
                input_tokens=60,
                output_tokens=10,
            ),
        ]
    )
    controller = TaskController(llm, runtime)
    result = controller.solve(_sample_task(), run_id="run-nudge")
    assert result.stop_reason == StopReason.FINISHED
    assert result.steps_used == 2
    # Second call should include the user nudge message
    second_msgs = llm.calls[1]["messages"]
    assert second_msgs[-1]["role"] == "user"
    assert "tool" in second_msgs[-1]["content"].lower()

    # Now test two consecutive text-only turns -> NO_TOOL_LIMIT + still exports diff
    session2 = FakeContainerSession(diff_output="diff --git a/b.py b/b.py\n+y\n")
    runtime2 = FakeContainerRuntime(session2)
    llm2 = FakeLLMClient(
        [
            LLMResponse(content="Thinking 1", tool_calls=(), input_tokens=10, output_tokens=5),
            LLMResponse(content="Thinking 2", tool_calls=(), input_tokens=10, output_tokens=5),
        ]
    )
    result2 = TaskController(llm2, runtime2).solve(_sample_task(), run_id="run-no-tool")
    assert result2.stop_reason == StopReason.NO_TOOL_LIMIT
    assert result2.steps_used == 2
    assert result2.patch == "diff --git a/b.py b/b.py\n+y\n"
    assert session2.closed is True


def test_malformed_tool_json_returns_tool_error_and_recovers() -> None:
    session = FakeContainerSession()
    runtime = FakeContainerRuntime(session)
    llm = FakeLLMClient(
        [
            LLMResponse(
                content="",
                tool_calls=(ToolCall(id="c1", name="read_file", arguments_json="{bad"),),
                input_tokens=40,
                output_tokens=10,
            ),
            LLMResponse(
                content="",
                tool_calls=(ToolCall(id="c2", name="finish", arguments_json='{"summary": "recovered"}'),),
                input_tokens=50,
                output_tokens=10,
            ),
        ]
    )
    result = TaskController(llm, runtime).solve(_sample_task(), run_id="run-bad-json")
    assert result.stop_reason == StopReason.FINISHED
    assert result.finish_summary == "recovered"
    tool_msg = [m for m in llm.calls[1]["messages"] if m["role"] == "tool"][0]
    assert tool_msg["tool_call_id"] == "c1"
    assert "json" in tool_msg["content"].lower()


def test_finish_reason_length_injects_truncation_warning_and_continues() -> None:
    session = FakeContainerSession()
    runtime = FakeContainerRuntime(session)
    llm = FakeLLMClient(
        [
            LLMResponse(
                content="Partial thought",
                tool_calls=(ToolCall(id="c1", name="read_file", arguments_json='{"path": "a.py"}'),),
                finish_reason="length",
                input_tokens=40,
                output_tokens=100,
            ),
            LLMResponse(
                content="",
                tool_calls=(ToolCall(id="c2", name="finish", arguments_json='{"summary": "ok"}'),),
                input_tokens=60,
                output_tokens=10,
            ),
        ]
    )
    result = TaskController(llm, runtime).solve(_sample_task(), run_id="run-len")
    assert result.stop_reason == StopReason.FINISHED
    second_msgs = llm.calls[1]["messages"]
    assert second_msgs[-1]["role"] == "user"
    assert "truncat" in second_msgs[-1]["content"].lower()


def test_context_length_exceeded_recovers_with_shrinking_keep_turns_and_stops_if_still_failing() -> None:
    session = FakeContainerSession(diff_output="diff --git a/c.py b/c.py\n+z\n")
    runtime = FakeContainerRuntime(session)
    # Fail first two attempts (initial + keep_turns=6), succeed on keep_turns=3
    llm = FakeLLMClient(
        [
            ContextLengthExceededError("too long 1"),
            ContextLengthExceededError("too long 2"),
            LLMResponse(
                content="",
                tool_calls=(ToolCall(id="c1", name="finish", arguments_json='{"summary": "compacted"}'),),
                input_tokens=80,
                output_tokens=10,
            ),
        ]
    )
    result = TaskController(llm, runtime).solve(_sample_task(), run_id="run-ctx-ok")
    assert result.stop_reason == StopReason.FINISHED
    assert result.finish_summary == "compacted"
    assert len(llm.calls) == 3

    # Now fail initial + all 3 fallback attempts (6, 3, 1) -> CONTEXT_OVERFLOW + exports diff
    session2 = FakeContainerSession(diff_output="diff --git a/d.py b/d.py\n+w\n")
    runtime2 = FakeContainerRuntime(session2)
    llm2 = FakeLLMClient(
        [
            ContextLengthExceededError("too long"),
            ContextLengthExceededError("still too long 6"),
            ContextLengthExceededError("still too long 3"),
            ContextLengthExceededError("still too long 1"),
        ]
    )
    result2 = TaskController(llm2, runtime2).solve(_sample_task(), run_id="run-ctx-fail")
    assert result2.stop_reason == StopReason.CONTEXT_OVERFLOW
    assert result2.patch == "diff --git a/d.py b/d.py\n+w\n"
    assert len(llm2.calls) == 4
    assert session2.closed is True


def test_budget_exhaustion_steps_and_tokens_export_patch() -> None:
    # max_steps = 2
    session = FakeContainerSession(diff_output="diff --git a/a.py b/a.py\n+step\n")
    runtime = FakeContainerRuntime(session)
    llm = FakeLLMClient(
        [
            LLMResponse(
                content="",
                tool_calls=(ToolCall(id="c1", name="read_file", arguments_json='{"path": "a.py"}'),),
                input_tokens=10,
                output_tokens=5,
            ),
            LLMResponse(
                content="",
                tool_calls=(ToolCall(id="c2", name="read_file", arguments_json='{"path": "b.py"}'),),
                input_tokens=10,
                output_tokens=5,
            ),
        ]
    )
    budget_steps = BudgetConfig(max_steps=2)
    result = TaskController(llm, runtime, budget=budget_steps).solve(_sample_task(), run_id="run-steps")
    assert result.stop_reason == StopReason.BUDGET_STEPS
    assert result.steps_used == 2
    assert result.patch == "diff --git a/a.py b/a.py\n+step\n"

    # max_input_tokens = 100
    session2 = FakeContainerSession(diff_output="diff --git a/a.py b/a.py\n+tok\n")
    runtime2 = FakeContainerRuntime(session2)
    llm2 = FakeLLMClient(
        [
            LLMResponse(
                content="",
                tool_calls=(ToolCall(id="c1", name="read_file", arguments_json='{"path": "a.py"}'),),
                input_tokens=120,
                output_tokens=5,
            ),
        ]
    )
    budget_tokens = BudgetConfig(max_input_tokens=100)
    result2 = TaskController(llm2, runtime2, budget=budget_tokens).solve(_sample_task(), run_id="run-tok")
    assert result2.stop_reason == StopReason.BUDGET_TOKENS
    assert result2.steps_used == 1
    assert result2.patch == "diff --git a/a.py b/a.py\n+tok\n"


def test_container_lost_mid_task_stops_immediately_and_records_trace(tmp_path: Path) -> None:
    trace_path = tmp_path / "steps.jsonl"
    session = FakeContainerSession(fail_with_lost_on_exec=True)
    runtime = FakeContainerRuntime(session)
    llm = FakeLLMClient(
        [
            LLMResponse(
                content="Reading file",
                tool_calls=(ToolCall(id="c1", name="read_file", arguments_json='{"path": "a.py"}'),),
                input_tokens=30,
                output_tokens=10,
            ),
        ]
    )
    result = TaskController(llm, runtime).solve(_sample_task(), run_id="run-lost", trace_path=trace_path)
    assert result.stop_reason == StopReason.CONTAINER_LOST
    assert result.patch == ""
    assert result.steps_used == 1
    assert session.closed is True
    records = _read_trace(trace_path)
    assert len(records) == 1
    assert records[0].step == 1


def test_container_spawn_error_returns_spawn_failed() -> None:
    runtime = FakeContainerRuntime(spawn_error=ContainerSpawnError("docker daemon down"))
    llm = FakeLLMClient([])
    result = TaskController(llm, runtime).solve(_sample_task(), run_id="run-spawn-fail")
    assert result.stop_reason == StopReason.CONTAINER_SPAWN_FAILED
    assert result.patch == ""
    assert result.steps_used == 0
    assert "docker daemon down" in (result.error or "")


def test_provider_errors_stop_cleanly_preserve_trace_and_export_patch(tmp_path: Path) -> None:
    for idx, (exc, expected_stop) in enumerate([
        (ProviderUnavailableError("503 down"), StopReason.PROVIDER_UNAVAILABLE),
        (RateLimitError("429 limited"), StopReason.PROVIDER_UNAVAILABLE),
        (FatalProviderError("401 bad key"), StopReason.PROVIDER_FATAL),
    ]):
        trace_path = tmp_path / f"{idx}_{expected_stop.value}.jsonl"
        session = FakeContainerSession(diff_output="diff --git a/p.py b/p.py\n+partial\n")
        runtime = FakeContainerRuntime(session)
        llm = FakeLLMClient(
            [
                LLMResponse(
                    content="",
                    tool_calls=(ToolCall(id="c1", name="read_file", arguments_json='{"path": "a.py"}'),),
                    input_tokens=20,
                    output_tokens=5,
                ),
                exc,
            ]
        )
        result = TaskController(llm, runtime).solve(_sample_task(), run_id="run-prov", trace_path=trace_path)
        assert result.stop_reason == expected_stop
        assert result.steps_used == 1
        assert result.patch == "diff --git a/p.py b/p.py\n+partial\n"
        assert session.closed is True
        assert len(_read_trace(trace_path)) == 1


def test_cancelled_stops_cleanly() -> None:
    session = FakeContainerSession(diff_output="diff --git a/c.py b/c.py\n+cancel\n")
    runtime = FakeContainerRuntime(session)
    llm = FakeLLMClient([])
    result = TaskController(llm, runtime, cancelled=lambda: True).solve(_sample_task(), run_id="run-cancel")
    assert result.stop_reason == StopReason.CANCELLED
    assert result.steps_used == 0
    assert result.patch == "diff --git a/c.py b/c.py\n+cancel\n"
    assert session.closed is True


def test_budget_time_stops_and_exports_patch() -> None:
    times = iter([0.0, 1.0, 15.0, 15.0])
    session = FakeContainerSession(diff_output="diff --git a/t.py b/t.py\n+time\n")
    runtime = FakeContainerRuntime(session)
    llm = FakeLLMClient(
        [
            LLMResponse(
                content="",
                tool_calls=(ToolCall(id="c1", name="read_file", arguments_json='{"path": "a.py"}'),),
                input_tokens=10,
                output_tokens=5,
            ),
        ]
    )
    budget = BudgetConfig(max_wall_seconds=10.0)
    result = TaskController(
        llm,
        runtime,
        budget=budget,
        clock=lambda: next(times, 15.0),
    ).solve(_sample_task(), run_id="run-time")
    assert result.stop_reason == StopReason.BUDGET_TIME
    assert result.steps_used == 1
    assert result.patch == "diff --git a/t.py b/t.py\n+time\n"
    assert session.closed is True


def test_step_budget_cue_and_post_half_no_edit_nudge(tmp_path: Path) -> None:
    trace_path = tmp_path / "budget_cue.jsonl"
    session = FakeContainerSession()
    runtime = FakeContainerRuntime(session)
    llm = FakeLLMClient(
        [
            LLMResponse(
                content="",
                tool_calls=(ToolCall(id="c1", name="read_file", arguments_json='{"path": "a.py"}'),),
                input_tokens=10,
                output_tokens=5,
            ),
            LLMResponse(
                content="",
                tool_calls=(ToolCall(id="c2", name="bash", arguments_json='{"command": "pytest"}'),),
                input_tokens=10,
                output_tokens=5,
            ),
            LLMResponse(
                content="",
                tool_calls=(
                    ToolCall(
                        id="c3",
                        name="edit_file",
                        arguments_json='{"path": "a.py", "old_str": "x", "new_str": "y"}',
                    ),
                ),
                input_tokens=10,
                output_tokens=5,
            ),
            LLMResponse(
                content="",
                tool_calls=(ToolCall(id="c4", name="finish", arguments_json='{"summary": "done"}'),),
                input_tokens=10,
                output_tokens=5,
            ),
        ]
    )
    budget = BudgetConfig(max_steps=4)
    result = TaskController(llm, runtime, budget=budget).solve(
        _sample_task(), run_id="run-cue", trace_path=trace_path
    )
    assert result.stop_reason == StopReason.FINISHED
    assert result.steps_used == 4

    # Step 2 LLM call sees Step 1/4 tool message (before 50% threshold -> no edit nudge)
    step2_tool_msgs = [m for m in llm.calls[1]["messages"] if m["role"] == "tool"]
    assert step2_tool_msgs[-1]["content"].endswith("\n[Step 1/4 — 3 remaining]")
    assert "no edits made yet" not in step2_tool_msgs[-1]["content"]

    # Step 3 LLM call sees Step 2/4 tool message (at 50% threshold and no edits -> nudge)
    step3_tool_msgs = [m for m in llm.calls[2]["messages"] if m["role"] == "tool"]
    assert step3_tool_msgs[-1]["content"].endswith(
        "\n[Step 2/4 — 2 remaining; no edits made yet — apply a minimal fix and run tests]"
    )

    # Step 4 LLM call sees Step 3/4 tool message (edit succeeded -> no nudge)
    step4_tool_msgs = [m for m in llm.calls[3]["messages"] if m["role"] == "tool"]
    assert step4_tool_msgs[-1]["content"].endswith("\n[Step 3/4 — 1 remaining]")
    assert "no edits made yet" not in step4_tool_msgs[-1]["content"]

    # Trace tool_results remain clean without budget footer
    records = _read_trace(trace_path)
    assert len(records) == 4
    for rec in records:
        for tr in rec.tool_results:
            assert "[Step " not in tr.content
