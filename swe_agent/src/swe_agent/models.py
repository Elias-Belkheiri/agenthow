"""Core data models, configuration, and error taxonomy for swe_agent."""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, model_validator


class StopReason(str, Enum):
    """Reason the agent loop terminated."""

    FINISHED = "FINISHED"
    NO_TOOL_LIMIT = "NO_TOOL_LIMIT"
    BUDGET_STEPS = "BUDGET_STEPS"
    BUDGET_TOKENS = "BUDGET_TOKENS"
    BUDGET_TIME = "BUDGET_TIME"
    CONTEXT_OVERFLOW = "CONTEXT_OVERFLOW"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    PROVIDER_FATAL = "PROVIDER_FATAL"
    CONTAINER_SPAWN_FAILED = "CONTAINER_SPAWN_FAILED"
    CONTAINER_LOST = "CONTAINER_LOST"
    CANCELLED = "CANCELLED"


class TaskSpec(BaseModel):
    """Specification of a single SWE-bench task instance."""

    instance_id: str
    repo: str
    problem_statement: str
    hints_text: str = ""
    test_patch: str = ""
    base_commit: str = ""
    version: str = ""
    fail_to_pass: list[str] = Field(default_factory=list)
    pass_to_pass: list[str] = Field(default_factory=list)
    docker_image: str = ""

    @model_validator(mode="after")
    def _derive_docker_image(self) -> TaskSpec:
        if not self.docker_image:
            normalized = self.instance_id.lower().replace("__", "_1776_")
            self.docker_image = f"swebench/sweb.eval.x86_64.{normalized}:latest"
        return self


class BudgetConfig(BaseModel):
    """Execution, token, and context budget limits."""

    max_steps: int = Field(30, gt=0)
    max_input_tokens: int = Field(250_000, gt=0)
    max_output_tokens: int = Field(16_000, gt=0)
    max_wall_seconds: float = Field(900.0, gt=0)
    max_context_tokens: int = Field(64_000, gt=0)
    max_read_lines: int = Field(250, gt=0)
    bash_output_max_bytes: int = Field(8192, gt=0)
    recent_turns_to_keep: int = Field(6, gt=0)


class ToolCall(BaseModel):
    """A single tool invocation requested by the model."""

    id: str
    name: str
    arguments_json: str
    extra_content: dict[str, Any] | None = None


class ToolResult(BaseModel):
    """Result returned from executing a tool call."""

    tool_call_id: str
    name: str
    content: str
    is_error: bool = False
    finished: bool = False
    finish_summary: str | None = None


class StepRecord(BaseModel):
    """Telemetry and trace record for a single agent step."""

    step: int
    timestamp: str
    input_tokens: int
    output_tokens: int
    reasoning_tokens: int = 0
    usage_estimated: bool = False
    latency_ms: float
    retries: int = 0
    finish_reason: str = ""
    assistant_text: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_results: list[ToolResult] = Field(default_factory=list)
    compacted_messages: int = 0


class TaskResult(BaseModel):
    """Final outcome of running the agent on a task."""

    instance_id: str
    stop_reason: StopReason
    patch: str
    steps_used: int
    input_tokens: int
    output_tokens: int
    elapsed_seconds: float
    retries: int = 0
    error: str | None = None
    finish_summary: str | None = None


class EvalResult(BaseModel):
    """Evaluation outcome from running test suites against a generated patch."""

    instance_id: str
    resolved: bool
    status: str
    fail_to_pass_passed: list[str] = Field(default_factory=list)
    fail_to_pass_failed: list[str] = Field(default_factory=list)
    pass_to_pass_passed: list[str] = Field(default_factory=list)
    pass_to_pass_failed: list[str] = Field(default_factory=list)
    raw_log: str = ""
    elapsed_seconds: float = 0.0


class SweAgentError(Exception):
    """Base exception for all swe_agent errors."""


class ProviderError(SweAgentError):
    """Base exception for LLM provider failures."""


class RateLimitError(ProviderError):
    """Raised when the provider throttles requests."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class ProviderUnavailableError(ProviderError):
    """Raised when the provider is temporarily unreachable or overloaded."""


class ContextLengthExceededError(ProviderError):
    """Raised when the request exceeds the provider context window."""


class FatalProviderError(ProviderError):
    """Raised on non-retryable provider errors (auth, bad request, etc.)."""


class ContainerError(SweAgentError):
    """Base exception for Docker container lifecycle failures."""


class ContainerSpawnError(ContainerError):
    """Raised when a container fails to start."""


class ContainerLostError(ContainerError):
    """Raised when an active container dies or becomes unreachable."""
