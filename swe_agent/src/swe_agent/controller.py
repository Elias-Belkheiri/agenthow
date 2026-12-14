"""Main TaskController agent loop for solving SWE-bench tasks."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any

from swe_agent import debug_log
from swe_agent.context import BudgetTracker, ContextManager
from swe_agent.llm.protocol import LLMClient, LLMResponse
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
    TaskResult,
    TaskSpec,
    ToolCall,
    ToolResult,
)
from swe_agent.prompts import SYSTEM_PROMPT, build_user_prompt
from swe_agent.runtime.protocol import ContainerRuntime, ContainerSession
from swe_agent.tools.container_tools import ContainerToolExecutor
from swe_agent.tools.protocol import ToolExecutor

_EMERGENCY_KEEP_TURNS = (6, 3, 1)
_NUDGE_MESSAGE = (
    "Please call a tool to continue investigating or fixing the issue, "
    "or call `finish` with a summary if you are done."
)
_TRUNCATION_WARNING = (
    "WARNING: Your previous response was truncated due to the max_tokens limit "
    "(finish_reason='length'). Keep responses concise or split work into smaller steps."
)


def _serialize_assistant_message(resp: LLMResponse) -> dict[str, Any]:
    """Convert an LLMResponse into an OpenAI-compatible assistant message dict."""
    if not resp.tool_calls:
        return {"role": "assistant", "content": resp.content}
    serialized_calls: list[dict[str, Any]] = []
    for tc in resp.tool_calls:
        entry: dict[str, Any] = {
            "id": tc.id,
            "type": "function",
            "function": {
                "name": tc.name,
                "arguments": tc.arguments_json,
            },
        }
        if tc.extra_content is not None:
            entry["extra_content"] = tc.extra_content
        serialized_calls.append(entry)
    return {
        "role": "assistant",
        "content": resp.content or None,
        "tool_calls": serialized_calls,
    }


def _open_trace(trace_path: Path | None) -> IO[str] | None:
    """Open a JSONL trace file for appending, creating parent directories if needed."""
    if trace_path is None:
        return None
    trace_path.parent.mkdir(parents=True, exist_ok=True)
    return trace_path.open("a", encoding="utf-8")


def _write_step(trace_file: IO[str] | None, record: StepRecord) -> None:
    """Write and flush a single StepRecord to the JSONL trace file."""
    if trace_file is None:
        return
    trace_file.write(record.model_dump_json() + "\n")
    trace_file.flush()


class TaskController:
    """Orchestrates the LLM, container runtime, tools, context, and budgets."""

    def __init__(
        self,
        llm: LLMClient,
        runtime: ContainerRuntime,
        budget: BudgetConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        cancelled: Callable[[], bool] = lambda: False,
        tool_factory: Callable[[ContainerSession, BudgetConfig], ToolExecutor] | None = None,
        on_step: Callable[[TaskSpec, StepRecord], None] | None = None,
    ) -> None:
        self._llm = llm
        self._runtime = runtime
        self._budget = budget or BudgetConfig()
        self._clock = clock
        self._cancelled = cancelled
        self._tool_factory = tool_factory or ContainerToolExecutor
        self._on_step = on_step

    def solve(
        self,
        task: TaskSpec,
        *,
        run_id: str,
        trace_path: Path | None = None,
    ) -> TaskResult:
        """Run the agent loop on a single TaskSpec and return a TaskResult."""
        tracker = BudgetTracker(self._budget, clock=self._clock)
        debug_log.emit("TASK", f"Starting {task.instance_id} (image={task.docker_image})")
        try:
            with self._runtime.session(
                task.docker_image,
                run_id=run_id,
                task_id=task.instance_id,
            ) as session:
                tools = self._tool_factory(session, self._budget)
                trace_file = _open_trace(trace_path)
                try:
                    return self._run_loop(task, session, tools, tracker, trace_file)
                finally:
                    if trace_file is not None:
                        trace_file.close()
        except ContainerSpawnError as exc:
            return TaskResult(
                instance_id=task.instance_id,
                stop_reason=StopReason.CONTAINER_SPAWN_FAILED,
                patch="",
                steps_used=0,
                input_tokens=0,
                output_tokens=0,
                elapsed_seconds=tracker.elapsed_seconds,
                error=str(exc),
            )

    def _run_loop(
        self,
        task: TaskSpec,
        session: ContainerSession,
        tools: ToolExecutor,
        tracker: BudgetTracker,
        trace_file: IO[str] | None,
    ) -> TaskResult:
        context_manager = ContextManager(self._budget)
        schemas = tools.openai_schemas()
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_user_prompt(task)},
        ]

        consecutive_no_tool = 0
        has_edited = False
        stop_reason: StopReason = StopReason.FINISHED
        finish_summary: str | None = None
        error: str | None = None
        container_lost = False

        while True:
            if self._cancelled():
                stop_reason = StopReason.CANCELLED
                break

            budget_stop = tracker.check_before_step()
            if budget_stop is not None:
                stop_reason = budget_stop
                break

            try:
                resp, compacted_count = self._complete_with_recovery(
                    context_manager, messages, schemas
                )
            except ContextLengthExceededError as exc:
                stop_reason = StopReason.CONTEXT_OVERFLOW
                error = str(exc)
                break
            except (ProviderUnavailableError, RateLimitError) as exc:
                stop_reason = StopReason.PROVIDER_UNAVAILABLE
                error = str(exc)
                break
            except FatalProviderError as exc:
                stop_reason = StopReason.PROVIDER_FATAL
                error = str(exc)
                break

            budget_stop = tracker.record_response(resp)
            messages.append(_serialize_assistant_message(resp))
            tool_results: list[ToolResult] = []
            finished = False

            if resp.tool_calls:
                consecutive_no_tool = 0
                try:
                    for tc in resp.tool_calls:
                        debug_log.emit(
                            "TOOL",
                            f"{task.instance_id} step {tracker.steps_used}: {tc.name}",
                            detail=debug_log.preview(tc.arguments_json),
                        )
                        tr = self._execute_tool_call(tools, tc)
                        debug_log.emit(
                            "TOOL_ERR" if tr.is_error else "TOOL",
                            f"{tc.name} -> {'ERROR' if tr.is_error else 'ok'}",
                            detail=debug_log.preview(tr.content),
                        )
                        tool_results.append(tr)
                        if tc.name in ("edit_file", "write_file") and not tr.is_error:
                            has_edited = True
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tr.tool_call_id,
                                "content": tr.content,
                            }
                        )
                        if tr.finished:
                            finished = True
                            finish_summary = tr.finish_summary
                    if tool_results and not finished:
                        step = tracker.steps_used
                        max_steps = self._budget.max_steps
                        remaining = max_steps - step
                        if not has_edited and step >= max(1, max_steps // 2) and remaining > 0:
                            footer = (
                                f"\n[Step {step}/{max_steps} — {remaining} remaining; "
                                "no edits made yet — apply a minimal fix and run tests]"
                            )
                        else:
                            footer = f"\n[Step {step}/{max_steps} — {remaining} remaining]"
                        messages[-1]["content"] = f"{messages[-1]['content']}{footer}"
                except ContainerLostError as exc:
                    container_lost = True
                    stop_reason = StopReason.CONTAINER_LOST
                    error = str(exc)
            else:
                consecutive_no_tool += 1

            record = StepRecord(
                step=tracker.steps_used,
                timestamp=datetime.now(timezone.utc).isoformat(),
                input_tokens=resp.input_tokens,
                output_tokens=resp.output_tokens,
                reasoning_tokens=resp.reasoning_tokens,
                usage_estimated=resp.usage_estimated,
                latency_ms=resp.latency_ms,
                retries=resp.retries,
                finish_reason=resp.finish_reason,
                assistant_text=resp.content,
                tool_calls=list(resp.tool_calls),
                tool_results=tool_results,
                compacted_messages=compacted_count,
            )
            _write_step(trace_file, record)
            if self._on_step is not None:
                self._on_step(task, record)

            if container_lost:
                break
            if finished:
                stop_reason = StopReason.FINISHED
                break
            if not resp.tool_calls and consecutive_no_tool >= 2:
                stop_reason = StopReason.NO_TOOL_LIMIT
                break
            if budget_stop is not None:
                stop_reason = budget_stop
                break

            if not resp.tool_calls:
                messages.append({"role": "user", "content": _NUDGE_MESSAGE})
            elif resp.finish_reason == "length":
                messages.append({"role": "user", "content": _TRUNCATION_WARNING})

        patch = "" if container_lost else self._export_patch(session, tools)
        debug_log.emit(
            "TASK",
            f"Finished {task.instance_id}: stop_reason={stop_reason.value} "
            f"steps={tracker.steps_used} patch_bytes={len(patch)}",
        )
        return TaskResult(
            instance_id=task.instance_id,
            stop_reason=stop_reason,
            patch=patch,
            steps_used=tracker.steps_used,
            input_tokens=tracker.input_tokens,
            output_tokens=tracker.output_tokens,
            elapsed_seconds=tracker.elapsed_seconds,
            retries=tracker.retries,
            error=error,
            finish_summary=finish_summary,
        )

    def _complete_with_recovery(
        self,
        context_manager: ContextManager,
        messages: list[dict[str, Any]],
        schemas: list[dict[str, Any]],
    ) -> tuple[LLMResponse, int]:
        prepared, compacted = context_manager.prepare(messages)
        try:
            resp = self._llm.complete(
                prepared,
                tools=schemas,
                max_tokens=self._budget.max_output_tokens,
            )
            return resp, compacted
        except ContextLengthExceededError as first_exc:
            last_exc: ContextLengthExceededError = first_exc
            for keep_turns in _EMERGENCY_KEEP_TURNS:
                prepared, compacted = context_manager.prepare(
                    messages, keep_turns=keep_turns
                )
                try:
                    resp = self._llm.complete(
                        prepared,
                        tools=schemas,
                        max_tokens=self._budget.max_output_tokens,
                    )
                    return resp, compacted
                except ContextLengthExceededError as exc:
                    last_exc = exc
            raise last_exc

    def _execute_tool_call(self, tools: ToolExecutor, tc: ToolCall) -> ToolResult:
        try:
            parsed = json.loads(tc.arguments_json)
        except json.JSONDecodeError as exc:
            return ToolResult(
                tool_call_id=tc.id,
                name=tc.name,
                content=f"Invalid JSON arguments for {tc.name}: {exc}",
                is_error=True,
            )
        if not isinstance(parsed, dict):
            return ToolResult(
                tool_call_id=tc.id,
                name=tc.name,
                content=f"Invalid JSON arguments for {tc.name}: expected a JSON object.",
                is_error=True,
            )
        return tools.execute(tc.id, tc.name, parsed)

    def _export_patch(self, session: ContainerSession, tools: ToolExecutor) -> str:
        if not session.is_running():
            return ""
        try:
            if hasattr(tools, "export_patch"):
                return str(tools.export_patch())
            return session.exec(["git", "-c", "core.fileMode=false", "diff"]).stdout
        except ContainerLostError:
            return ""
