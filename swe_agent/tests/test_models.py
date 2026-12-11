from pydantic import ValidationError
import pytest

from swe_agent.models import (
    BudgetConfig,
    ContainerError,
    ContainerLostError,
    ContainerSpawnError,
    ContextLengthExceededError,
    EvalResult,
    FatalProviderError,
    ProviderError,
    ProviderUnavailableError,
    RateLimitError,
    StopReason,
    SweAgentError,
    TaskResult,
    TaskSpec,
)


def test_task_spec_derives_default_docker_image() -> None:
    spec = TaskSpec(
        instance_id="sympy__sympy-14711",
        repo="sympy/sympy",
        problem_statement="Fix Add + 0.",
        test_patch="...",
        fail_to_pass=["test_add_zero"],
        pass_to_pass=["test_add_basic"],
    )
    assert spec.docker_image == "swebench/sweb.eval.x86_64.sympy_1776_sympy-14711:latest"

    explicit = TaskSpec(
        instance_id="sympy__sympy-14711",
        repo="sympy/sympy",
        problem_statement="Fix Add + 0.",
        docker_image="custom/image:v1",
    )
    assert explicit.docker_image == "custom/image:v1"


def test_budget_config_rejects_non_positive_limits() -> None:
    with pytest.raises(ValidationError):
        BudgetConfig(max_steps=0)
    with pytest.raises(ValidationError):
        BudgetConfig(max_context_tokens=-10)


def test_task_result_roundtrips_json() -> None:
    result = TaskResult(
        instance_id="sympy__sympy-14711",
        stop_reason=StopReason.FINISHED,
        patch="diff --git a/foo.py b/foo.py\n",
        steps_used=4,
        input_tokens=1200,
        output_tokens=300,
        elapsed_seconds=12.5,
        retries=1,
        error=None,
        finish_summary="Fixed the bug.",
    )
    raw_json = result.model_dump_json()
    restored = TaskResult.model_validate_json(raw_json)
    assert restored == result


def test_eval_result_tracks_resolution() -> None:
    eval_res = EvalResult(
        instance_id="sympy__sympy-14711",
        resolved=True,
        status="RESOLVED",
        fail_to_pass_passed=["test_add_zero"],
        fail_to_pass_failed=[],
        pass_to_pass_passed=["test_add_basic"],
        pass_to_pass_failed=[],
        raw_log="ok",
        elapsed_seconds=5.2,
    )
    assert eval_res.resolved is True
    assert eval_res.status == "RESOLVED"
    assert eval_res.fail_to_pass_passed == ["test_add_zero"]
    assert eval_res.fail_to_pass_failed == []
    assert eval_res.pass_to_pass_passed == ["test_add_basic"]
    assert eval_res.pass_to_pass_failed == []


def test_error_taxonomy() -> None:
    rate_err = RateLimitError("Too many requests", retry_after=3.5)
    assert rate_err.retry_after == 3.5
    assert str(rate_err) == "Too many requests"

    assert issubclass(RateLimitError, ProviderError)
    assert issubclass(ProviderUnavailableError, ProviderError)
    assert issubclass(ContextLengthExceededError, ProviderError)
    assert issubclass(FatalProviderError, ProviderError)
    assert issubclass(ProviderError, SweAgentError)

    assert issubclass(ContainerSpawnError, ContainerError)
    assert issubclass(ContainerLostError, ContainerError)
    assert issubclass(ContainerError, SweAgentError)
