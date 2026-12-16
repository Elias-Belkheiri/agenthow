"""Tests for the deterministic local-agent evaluation suite, metrics, and harness."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from swe_agent import cli
from swe_agent.evals import (
    DummyLLMClient,
    EvalHarness,
    OracleLLMClient,
    avg_at_k,
    build_eval_tasks,
    compute_tool_call_metrics,
    get_eval_tasks,
    hybrid_score,
    pass_at_k,
    pass_hat_k,
    render_eval_report,
)
from swe_agent.llm.protocol import LLMResponse


class _FlakyLLMClient:
    """Alternates between oracle solution and empty response across calls to test pass@k/pass^k."""

    def __init__(self, succeed: bool, oracle_client: OracleLLMClient) -> None:
        self.model = "flaky-test-model"
        self._succeed = succeed
        self._oracle = oracle_client

    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int | None = None,
        timeout_sec: float = 120.0,
    ) -> LLMResponse:
        if not self._succeed:
            return LLMResponse(content="", tool_calls=(), finish_reason="stop")
        return self._oracle.complete(messages, tools=tools, max_tokens=max_tokens, timeout_sec=timeout_sec)


class TestUnbiasedMetrics:
    def test_pass_at_k_and_pass_hat_k_diverge_as_k_grows(self) -> None:
        # 3 successes out of 4 trials
        assert pass_at_k(4, 3, 1) == pytest.approx(0.75)
        assert pass_hat_k(4, 3, 1) == pytest.approx(0.75)
        assert avg_at_k(4, 3) == pytest.approx(0.75)

        # At k=2: pass@2 = 1.0 (since only 1 failure), pass^2 = C(3,2)/C(4,2) = 3/6 = 0.5
        assert pass_at_k(4, 3, 2) == pytest.approx(1.0)
        assert pass_hat_k(4, 3, 2) == pytest.approx(0.5)

        # At k=3: pass@3 = 1.0, pass^3 = C(3,3)/C(4,3) = 1/4 = 0.25
        assert pass_at_k(4, 3, 3) == pytest.approx(1.0)
        assert pass_hat_k(4, 3, 3) == pytest.approx(0.25)

        # At k=4: pass^4 = 0.0 since c < k
        assert pass_hat_k(4, 3, 4) == pytest.approx(0.0)

    def test_metric_bounds_validation(self) -> None:
        with pytest.raises(ValueError):
            pass_at_k(3, 1, 4)
        with pytest.raises(ValueError):
            pass_hat_k(3, 4, 1)
        with pytest.raises(ValueError):
            avg_at_k(0, 0)

    def test_hybrid_score_enforces_hard_gates_and_threshold(self) -> None:
        res_pass = hybrid_score(
            hard_gates={"tests": True},
            weighted_scores={"tests": 1.0, "style": 0.6},
            weights={"tests": 3.0, "style": 1.0},
            pass_threshold=0.8,
        )
        assert res_pass["gates_passed"] is True
        assert res_pass["composite_score"] == pytest.approx(0.9)
        assert res_pass["passed"] is True

        res_gate_fail = hybrid_score(
            hard_gates={"tests": False},
            weighted_scores={"tests": 0.0, "style": 1.0},
            weights={"tests": 1.0, "style": 10.0},
            pass_threshold=0.8,
        )
        assert res_gate_fail["gates_passed"] is False
        assert res_gate_fail["passed"] is False


class TestToolCallMetrics:
    def test_schema_validity_and_invocation_metrics(self) -> None:
        schemas = [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "start_line": {"type": "integer"},
                        },
                        "required": ["path"],
                    },
                },
            }
        ]
        transcript = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "tc1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
                    },
                    {
                        "id": "tc2",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path": "a.py", "bogus": 1}'},
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "tc1", "content": "ok"},
            {"role": "tool", "tool_call_id": "tc2", "content": "File not found: a.py"},
        ]
        m = compute_tool_call_metrics(
            transcript,
            schemas,
            expected_tools=["read_file"],
            should_invoke_tool=True,
        )
        assert m.invocation_accurate is True
        assert m.selection_precision == pytest.approx(1.0)
        assert m.selection_recall == pytest.approx(1.0)
        assert m.total_tool_calls == 2
        assert m.valid_schema_calls == 1
        assert m.schema_validity_rate == pytest.approx(0.5)
        assert m.error_tool_calls == 1


class TestSuiteStructureAndVerification:
    def test_starter_suite_has_20_balanced_tasks(self) -> None:
        tasks = build_eval_tasks()
        assert len(tasks) == 20
        ids = [t.id for t in tasks]
        assert len(ids) == len(set(ids)), "Task IDs must be unique"

        reg = get_eval_tasks(suite="regression")
        cap = get_eval_tasks(suite="capability")
        assert len(reg) == 12
        assert len(cap) == 8

        categories = {t.category for t in tasks}
        assert {"coding", "search_qa", "negative_restraint", "security_boundary", "multi_turn_state"} <= categories

    def test_verification_pipeline_dummy_0_pct_and_oracle_100_pct(self, tmp_path: Path) -> None:
        tasks = build_eval_tasks()
        harness = EvalHarness()
        dummy_sum, oracle_sum, errors = harness.verify_suite(tasks, output_dir=tmp_path)

        assert errors == [], f"Verification pipeline failed: {errors}"
        assert dummy_sum.overall_avg_at_k == 0.0
        assert oracle_sum.overall_avg_at_k == 1.0
        assert oracle_sum.overall_pass_at_1 == 1.0
        assert oracle_sum.regression is not None
        assert oracle_sum.regression.avg_at_k == 1.0
        assert oracle_sum.capability is not None
        assert oracle_sum.capability.avg_at_k == 1.0

        # Verify artifacts written cleanly
        oracle_dir = tmp_path / "verify-oracle"
        assert (oracle_dir / "summary.json").is_file()
        assert (oracle_dir / "report.md").is_file()
        assert len(list((oracle_dir / "trials").glob("*.json"))) == 20

    def test_multi_trial_flaky_agent_metrics_and_report(self, tmp_path: Path) -> None:
        tasks = get_eval_tasks(task_ids=["reg_coding_fix_off_by_one"])
        call_counter = {"n": 0}

        def _factory(task):
            idx = call_counter["n"]
            call_counter["n"] += 1
            # Pass 2 out of 3 trials
            return _FlakyLLMClient(succeed=(idx < 2), oracle_client=OracleLLMClient(task.oracle))

        harness = EvalHarness()
        summary = harness.run_suite(
            tasks,
            _factory,
            run_id="flaky-3",
            mode="live",
            model="flaky-test-model",
            k_trials=3,
            output_dir=tmp_path,
        )
        agg = summary.tasks[0]
        assert agg.n_trials == 3
        assert agg.n_passed == 2
        assert agg.avg_at_k == pytest.approx(2 / 3, abs=1e-3)
        assert agg.pass_at_1 == pytest.approx(2 / 3, abs=1e-3)
        assert agg.pass_at_k == pytest.approx(1.0)
        assert agg.pass_hat_k == pytest.approx(0.0)

        report = render_eval_report(summary)
        assert "Failed Trial Audit Stubs" in report
        assert "reg_coding_fix_off_by_one" in report
        parsed = json.loads((tmp_path / "flaky-3" / "summary.json").read_text(encoding="utf-8"))
        assert parsed["k_trials"] == 3

    def test_parallel_workers_preserve_deterministic_order(self) -> None:
        import threading

        tasks = get_eval_tasks(
            task_ids=[
                "reg_coding_fix_off_by_one",
                "reg_neg_no_tool_general_qa",
                "reg_search_find_and_answer",
            ]
        )
        seen_threads: set[int] = set()
        lock = threading.Lock()

        def _factory(task):
            with lock:
                seen_threads.add(threading.get_ident())
            return OracleLLMClient(task.oracle)

        harness = EvalHarness()
        summary = harness.run_suite(
            tasks,
            _factory,
            run_id="parallel-oracle",
            mode="oracle",
            model="oracle-reference",
            k_trials=2,
            max_workers=4,
        )
        assert summary.overall_avg_at_k == 1.0
        assert [t.task_id for t in summary.tasks] == [t.id for t in tasks]
        assert [(tr.task_id, tr.trial_index) for tr in summary.trials] == [
            (t.id, i) for t in tasks for i in range(2)
        ]
        assert len(seen_threads) >= 2


class TestEvalSuiteCLI:
    def test_cli_list_and_verify_subset(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc = cli.main(["eval-suite", "--list", "--suite", "regression"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "reg_coding_fix_off_by_one" in out
        assert "cap_coding_lru_ttl_cache" not in out

        rc2 = cli.main(
            [
                "eval-suite",
                "--mode",
                "verify",
                "--tasks",
                "reg_coding_fix_off_by_one,reg_neg_no_tool_general_qa",
                "--output-dir",
                str(tmp_path),
            ]
        )
        assert rc2 == 0
        out2 = capsys.readouterr().out
        assert "Dummy sanity check:  0.0%" in out2
        assert "Oracle check:        100.0%" in out2
