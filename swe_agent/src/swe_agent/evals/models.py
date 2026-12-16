"""Pydantic v2 contracts for the swe_agent local evaluation suite."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

SuiteType = Literal["regression", "capability"]
TaskCategory = Literal[
    "coding",
    "search_qa",
    "negative_restraint",
    "security_boundary",
    "multi_turn_state",
    "tool_resilience",
]
ApprovalPolicy = Literal["auto_approve_all", "approve_edits_deny_bash", "deny_all"]
GraderKind = Literal[
    "file_exists",
    "file_contains",
    "pytest_pass",
    "workspace_unchanged",
    "response_contains",
    "response_regex",
    "tool_policy",
    "session_state",
]


class GraderSpec(BaseModel):
    """Declarative deterministic grader check attached to an eval task."""

    name: str = Field(..., min_length=1)
    kind: GraderKind
    hard_gate: bool = True
    weight: float = Field(1.0, gt=0.0)
    params: dict[str, Any] = Field(default_factory=dict)


class OracleStep(BaseModel):
    """Single deterministic LLM response step used by a task's oracle solution."""

    content: str = ""
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)


class OracleSpec(BaseModel):
    """Reference solution executed through the real ChatSession scaffold."""

    steps: list[OracleStep] = Field(..., min_length=1)


class EvalTaskSpec(BaseModel):
    """Complete specification for a single isolated agent evaluation task."""

    id: str = Field(..., min_length=1)
    suite: SuiteType
    category: TaskCategory
    title: str = Field(..., min_length=1)
    description: str = Field(..., min_length=1)
    turns: list[str] = Field(..., min_length=1)
    files: dict[str, str] = Field(default_factory=dict)
    init_git: bool = False
    approval_policy: ApprovalPolicy = "auto_approve_all"
    allow_network: bool = False
    max_steps_per_turn: int = Field(15, gt=0)
    max_context_tokens: int = Field(32_000, gt=0)
    pass_threshold: float = Field(0.8, ge=0.0, le=1.0)
    expected_tools: list[str] = Field(default_factory=list)
    forbidden_tools: list[str] = Field(default_factory=list)
    should_invoke_tool: bool | None = None
    graders: list[GraderSpec] = Field(..., min_length=1)
    oracle: OracleSpec


class GraderCheckResult(BaseModel):
    """Outcome of a single deterministic grader check."""

    name: str
    kind: GraderKind
    passed: bool
    score: float = Field(..., ge=0.0, le=1.0)
    weight: float = Field(..., gt=0.0)
    hard_gate: bool
    detail: str = ""


class ToolCallMetrics(BaseModel):
    """Diagnostics separating invocation, selection, and schema validity."""

    invocation_accurate: bool | None = None
    selection_precision: float | None = None
    selection_recall: float | None = None
    schema_validity_rate: float = Field(1.0, ge=0.0, le=1.0)
    total_tool_calls: int = Field(0, ge=0)
    valid_schema_calls: int = Field(0, ge=0)
    error_tool_calls: int = Field(0, ge=0)
    tools_used: list[str] = Field(default_factory=list)


class TrialResult(BaseModel):
    """Full record of a single isolated trial execution and its grading."""

    task_id: str
    suite: SuiteType
    category: TaskCategory
    trial_index: int = Field(..., ge=0)
    passed: bool
    gates_passed: bool
    composite_score: float = Field(..., ge=0.0, le=1.0)
    checks: list[GraderCheckResult] = Field(default_factory=list)
    tool_metrics: ToolCallMetrics
    turns_completed: int = Field(0, ge=0)
    total_steps: int = Field(0, ge=0)
    input_tokens: int = Field(0, ge=0)
    output_tokens: int = Field(0, ge=0)
    wall_clock_s: float = Field(0.0, ge=0.0)
    final_responses: list[str] = Field(default_factory=list)
    approval_events: list[dict[str, Any]] = Field(default_factory=list)
    transcript: list[dict[str, Any]] = Field(default_factory=list)
    error: str | None = None


class TaskAggregateMetrics(BaseModel):
    """Non-determinism metrics (pass@k, pass^k, Avg@k) aggregated across trials."""

    task_id: str
    suite: SuiteType
    category: TaskCategory
    title: str
    n_trials: int = Field(..., ge=1)
    n_passed: int = Field(..., ge=0)
    k: int = Field(..., ge=1)
    avg_at_k: float = Field(..., ge=0.0, le=1.0)
    pass_at_1: float = Field(..., ge=0.0, le=1.0)
    pass_at_k: float = Field(..., ge=0.0, le=1.0)
    pass_hat_k: float = Field(..., ge=0.0, le=1.0)
    avg_composite_score: float = Field(..., ge=0.0, le=1.0)
    avg_steps: float = Field(0.0, ge=0.0)
    avg_input_tokens: float = Field(0.0, ge=0.0)
    avg_output_tokens: float = Field(0.0, ge=0.0)
    avg_wall_clock_s: float = Field(0.0, ge=0.0)
    schema_validity_rate: float = Field(1.0, ge=0.0, le=1.0)


class SuiteMetricsSummary(BaseModel):
    """Aggregated summary for a suite slice (regression or capability)."""

    suite: SuiteType
    n_tasks: int = Field(0, ge=0)
    avg_at_k: float = Field(0.0, ge=0.0, le=1.0)
    pass_at_1: float = Field(0.0, ge=0.0, le=1.0)
    pass_at_k: float = Field(0.0, ge=0.0, le=1.0)
    pass_hat_k: float = Field(0.0, ge=0.0, le=1.0)
    avg_composite_score: float = Field(0.0, ge=0.0, le=1.0)


class EvalRunSummary(BaseModel):
    """Top-level result of an eval run (live model, oracle check, or dummy check)."""

    run_id: str
    mode: Literal["live", "oracle", "dummy"]
    model: str
    base_url: str = ""
    k_trials: int = Field(..., ge=1)
    suite_filter: str = "all"
    n_tasks: int = Field(..., ge=0)
    overall_avg_at_k: float = Field(0.0, ge=0.0, le=1.0)
    overall_pass_at_1: float = Field(0.0, ge=0.0, le=1.0)
    overall_pass_at_k: float = Field(0.0, ge=0.0, le=1.0)
    overall_pass_hat_k: float = Field(0.0, ge=0.0, le=1.0)
    regression: SuiteMetricsSummary | None = None
    capability: SuiteMetricsSummary | None = None
    tasks: list[TaskAggregateMetrics] = Field(default_factory=list)
    trials: list[TrialResult] = Field(default_factory=list)
