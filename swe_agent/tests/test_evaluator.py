"""Tests for SWE-bench dataset loader and standalone fresh-container evaluator."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator
from unittest.mock import patch

import pytest

from swe_agent.dataset import load_tasks
from swe_agent.evaluator import (
    SweEvaluator,
    build_test_command,
    extract_patch_files,
    parse_django_log,
    parse_pytest_log,
    parse_sympy_log,
    parse_test_output,
)
from swe_agent.models import ContainerLostError, ContainerSpawnError, TaskSpec
from swe_agent.runtime.docker_runtime import DockerRuntime
from swe_agent.runtime.protocol import ExecResult


class FakeContainerSession:
    """In-memory fake container session for evaluator unit tests."""

    def __init__(
        self,
        *,
        git_apply_model_ok: bool = True,
        patch_fuzz_ok: bool = True,
        git_apply_test_ok: bool = True,
        test_exec_result: ExecResult | None = None,
        fail_with_lost: bool = False,
    ) -> None:
        self._container_id = "fake-eval-container-1"
        self.git_apply_model_ok = git_apply_model_ok
        self.patch_fuzz_ok = patch_fuzz_ok
        self.git_apply_test_ok = git_apply_test_ok
        self.test_exec_result = test_exec_result or ExecResult(
            exit_code=0,
            stdout="",
            stderr="",
        )
        self.fail_with_lost = fail_with_lost
        self.closed = False
        self.running = True
        self.exec_calls: list[dict[str, Any]] = []
        self.written_files: dict[str, str] = {}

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
        self.exec_calls.append(
            {
                "cmd": list(cmd),
                "stdin": stdin,
                "timeout_sec": timeout_sec,
                "workdir": workdir,
                "env": env,
            }
        )
        if self.fail_with_lost:
            self.running = False
            raise ContainerLostError("container died during evaluation")

        cmd_str = " ".join(cmd)

        # File write via cat > /tmp/...
        if cmd[:2] == ["sh", "-c"] and ">" in cmd[2]:
            target = cmd[2].split(">", 1)[1].strip()
            self.written_files[target] = (stdin or b"").decode("utf-8")
            return ExecResult(exit_code=0, stdout="", stderr="")

        # git apply model patch
        if "git apply" in cmd_str and "/tmp/model.patch" in cmd_str:
            if self.git_apply_model_ok:
                return ExecResult(exit_code=0, stdout="Applied patch cleanly\n", stderr="")
            return ExecResult(exit_code=1, stdout="", stderr="error: patch failed\n")

        # patch --batch --fuzz=5 fallback
        if cmd[0] == "patch" and "/tmp/model.patch" in cmd:
            if self.patch_fuzz_ok:
                return ExecResult(exit_code=0, stdout="patching file a.py\n", stderr="")
            return ExecResult(exit_code=1, stdout="", stderr="Hunk #1 FAILED\n")

        # git checkout -- <test files>
        if "git checkout --" in cmd_str:
            return ExecResult(exit_code=0, stdout="", stderr="")

        # git apply test patch
        if "git apply" in cmd_str and "/tmp/test.patch" in cmd_str:
            if self.git_apply_test_ok:
                return ExecResult(exit_code=0, stdout="Applied test patch\n", stderr="")
            return ExecResult(exit_code=1, stdout="", stderr="error: test patch failed\n")

        # Test command via bash -lc
        if cmd[:2] == ["bash", "-lc"]:
            return self.test_exec_result

        return ExecResult(exit_code=0, stdout="", stderr="")

    def is_running(self) -> bool:
        return self.running

    def close(self) -> None:
        self.closed = True
        self.running = False


class FakeContainerRuntime:
    """Fake ContainerRuntime yielding a scripted FakeContainerSession."""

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


# ---------------------------------------------------------------------------
# Dataset loader tests
# ---------------------------------------------------------------------------


def _sample_rows() -> list[dict[str, Any]]:
    return [
        {
            "instance_id": "pallets__flask-4045",
            "repo": "pallets/flask",
            "problem_statement": "Fix blueprint name dots.",
            "hints_text": "",
            "test_patch": "diff --git a/tests/test_blueprints.py b/tests/test_blueprints.py\n",
            "base_commit": "abc123",
            "version": "2.0",
            "FAIL_TO_PASS": '["tests/test_blueprints.py::test_dotted_name"]',
            "PASS_TO_PASS": '["tests/test_blueprints.py::test_basic"]',
        },
        {
            "instance_id": "django__django-11001",
            "repo": "django/django",
            "problem_statement": "Fix SQLCompiler ordering.",
            "hints_text": "Check get_order_by",
            "test_patch": "diff --git a/tests/queries/tests.py b/tests/queries/tests.py\n",
            "base_commit": "def456",
            "version": "3.0",
            "FAIL_TO_PASS": ["test_order_by (queries.tests.QueryTests)"],
            "PASS_TO_PASS": ["test_basic (queries.tests.QueryTests)"],
        },
        {
            "instance_id": "sympy__sympy-20590",
            "repo": "sympy/sympy",
            "problem_statement": "Symbol __slots__.",
            "hints_text": None,
            "test_patch": "diff --git a/sympy/core/tests/test_symbol.py b/sympy/core/tests/test_symbol.py\n",
            "base_commit": "ghi789",
            "version": "1.7",
            "FAIL_TO_PASS": '["test_symbol_slots"]',
            "PASS_TO_PASS": '["test_symbol_basic"]',
        },
    ]


def test_load_tasks_parses_json_strings_and_lists() -> None:
    rows = _sample_rows()
    with patch("datasets.load_dataset", return_value=rows) as mock_ld:
        tasks = load_tasks()

    mock_ld.assert_called_once_with("SWE-bench/SWE-bench_Verified", split="test")
    assert len(tasks) == 3
    assert all(isinstance(t, TaskSpec) for t in tasks)
    assert tasks[0].fail_to_pass == ["tests/test_blueprints.py::test_dotted_name"]
    assert tasks[0].pass_to_pass == ["tests/test_blueprints.py::test_basic"]
    assert tasks[1].fail_to_pass == ["test_order_by (queries.tests.QueryTests)"]
    assert tasks[1].pass_to_pass == ["test_basic (queries.tests.QueryTests)"]
    assert tasks[2].hints_text == ""
    assert tasks[0].docker_image == "swebench/sweb.eval.x86_64.pallets_1776_flask-4045:latest"


def test_load_tasks_filters_by_instance_ids_repo_and_limit() -> None:
    rows = _sample_rows()

    by_id = load_tasks(
        instance_ids=["django__django-11001"],
        loader=lambda name, split: rows,
    )
    assert [t.instance_id for t in by_id] == ["django__django-11001"]

    by_repo = load_tasks(
        repo="sympy/sympy",
        loader=lambda name, split: rows,
    )
    assert [t.instance_id for t in by_repo] == ["sympy__sympy-20590"]

    by_limit = load_tasks(
        limit=2,
        loader=lambda name, split: rows,
    )
    assert [t.instance_id for t in by_limit] == [
        "pallets__flask-4045",
        "django__django-11001",
    ]


def test_load_tasks_falls_back_to_local_cache_on_os_error() -> None:
    rows = _sample_rows()[:1]
    fake_cfg = object()

    with (
        patch("datasets.DownloadConfig", return_value=fake_cfg) as mock_cfg,
        patch("datasets.load_dataset", side_effect=[OSError("offline"), rows]) as mock_ld,
        patch("swe_agent.dataset.debug_log.emit") as mock_emit,
    ):
        tasks = load_tasks()

    assert len(tasks) == 1
    assert tasks[0].instance_id == "pallets__flask-4045"
    mock_cfg.assert_called_once_with(local_files_only=True)
    assert mock_ld.call_count == 2
    assert mock_ld.call_args_list[0].args == ("SWE-bench/SWE-bench_Verified",)
    assert mock_ld.call_args_list[0].kwargs == {"split": "test"}
    assert mock_ld.call_args_list[1].args == ("SWE-bench/SWE-bench_Verified",)
    assert mock_ld.call_args_list[1].kwargs == {"split": "test", "download_config": fake_cfg}
    mock_emit.assert_any_call("DATASET", "HF Hub unreachable, retrying from local cache")


# ---------------------------------------------------------------------------
# Patch file extraction, command builder, and log parser tests
# ---------------------------------------------------------------------------


def test_extract_patch_files_parses_diff_git_headers() -> None:
    diff = (
        "diff --git a/tests/test_a.py b/tests/test_a.py\n"
        "--- a/tests/test_a.py\n"
        "+++ b/tests/test_a.py\n"
        "@@ -1 +1 @@\n"
        "-old\n+new\n"
        "diff --git a/tests/test_b.py b/tests/test_b.py\n"
        "--- a/tests/test_b.py\n"
        "+++ b/tests/test_b.py\n"
    )
    assert extract_patch_files(diff) == ["tests/test_a.py", "tests/test_b.py"]
    assert extract_patch_files("") == []


def test_build_test_command_for_sympy_django_and_pytest() -> None:
    sympy_task = TaskSpec(
        instance_id="sympy__sympy-20590",
        repo="sympy/sympy",
        problem_statement="fix",
        test_patch="diff --git a/sympy/core/tests/test_symbol.py b/sympy/core/tests/test_symbol.py\n",
        fail_to_pass=["test_symbol_slots"],
    )
    kind, cmd = build_test_command(sympy_task)
    assert kind == "sympy"
    assert "bin/test" in cmd
    assert "sympy/core/tests/test_symbol.py" in cmd

    django_task = TaskSpec(
        instance_id="django__django-11001",
        repo="django/django",
        problem_statement="fix",
        test_patch="diff --git a/tests/queries/tests.py b/tests/queries/tests.py\n",
        fail_to_pass=["test_order_by (queries.tests.QueryTests)"],
    )
    kind, cmd = build_test_command(django_task)
    assert kind == "django"
    assert "runtests.py" in cmd
    assert "queries.tests" in cmd

    pytest_task = TaskSpec(
        instance_id="pallets__flask-4045",
        repo="pallets/flask",
        problem_statement="fix",
        test_patch="diff --git a/tests/test_blueprints.py b/tests/test_blueprints.py\n",
        fail_to_pass=["tests/test_blueprints.py::test_dotted_name"],
    )
    kind, cmd = build_test_command(pytest_task)
    assert kind == "pytest"
    assert "pytest -rA" in cmd
    assert "tests/test_blueprints.py" in cmd


def test_parse_pytest_log_handles_passed_failed_error() -> None:
    log = (
        "tests/test_foo.py::test_bar PASSED                                     [ 50%]\n"
        "tests/test_foo.py::test_baz FAILED                                     [100%]\n"
        "=========================== short test summary info ============================\n"
        "PASSED tests/test_foo.py::test_bar\n"
        "FAILED tests/test_foo.py::test_baz - AssertionError: 1 != 2\n"
        "ERROR tests/test_foo.py::test_setup - RuntimeError: boom\n"
    )
    parsed = parse_pytest_log(log)
    assert parsed == {
        "tests/test_foo.py::test_bar": True,
        "tests/test_foo.py::test_baz": False,
        "tests/test_foo.py::test_setup": False,
    }
    assert parse_test_output("pytest", log) == parsed


def test_parse_sympy_log_handles_ok_f_e() -> None:
    log = (
        "sympy/core/tests/test_symbol.py[3] ...\n"
        "test_symbol_basic ok\n"
        "test_symbol_slots F\n"
        "test_symbol_crash E\n"
    )
    parsed = parse_sympy_log(log)
    assert parsed == {
        "test_symbol_basic": True,
        "test_symbol_slots": False,
        "test_symbol_crash": False,
    }
    assert parse_test_output("sympy", log) == parsed


def test_parse_django_log_handles_ok_fail_error() -> None:
    log = (
        "test_basic (queries.tests.QueryTests) ... ok\n"
        "test_order_by (queries.tests.QueryTests) ... FAIL\n"
        "test_broken (queries.tests.QueryTests) ... ERROR\n"
    )
    parsed = parse_django_log(log)
    assert parsed == {
        "test_basic (queries.tests.QueryTests)": True,
        "test_order_by (queries.tests.QueryTests)": False,
        "test_broken (queries.tests.QueryTests)": False,
    }
    assert parse_test_output("django", log) == parsed


# ---------------------------------------------------------------------------
# SweEvaluator tests with FakeContainerRuntime
# ---------------------------------------------------------------------------


def _make_pytest_task() -> TaskSpec:
    return TaskSpec(
        instance_id="pallets__flask-4045",
        repo="pallets/flask",
        problem_statement="Fix bug",
        test_patch="diff --git a/tests/test_foo.py b/tests/test_foo.py\n+def test_fix(): pass\n",
        fail_to_pass=["tests/test_foo.py::test_fix"],
        pass_to_pass=["tests/test_foo.py::test_existing"],
    )


def test_evaluator_empty_patch_skips_container() -> None:
    runtime = FakeContainerRuntime()
    evaluator = SweEvaluator(runtime)
    task = _make_pytest_task()

    result = evaluator.evaluate(task, "   \n\t ", run_id="run-1")
    assert result.resolved is False
    assert result.status == "empty_patch"
    assert result.instance_id == task.instance_id
    assert runtime.session_calls == []


def test_evaluator_patch_apply_failed_closes_container() -> None:
    session = FakeContainerSession(git_apply_model_ok=False, patch_fuzz_ok=False)
    runtime = FakeContainerRuntime(session)
    evaluator = SweEvaluator(runtime)
    task = _make_pytest_task()

    result = evaluator.evaluate(task, "diff --git a/a.py b/a.py\n+bad\n", run_id="run-2")
    assert result.resolved is False
    assert result.status == "patch_apply_failed"
    assert session.closed is True


def test_evaluator_passed_with_test_patch_checkout_and_apply() -> None:
    test_stdout = (
        "PASSED tests/test_foo.py::test_fix\n"
        "PASSED tests/test_foo.py::test_existing\n"
    )
    session = FakeContainerSession(
        test_exec_result=ExecResult(exit_code=0, stdout=test_stdout, stderr="")
    )
    runtime = FakeContainerRuntime(session)
    evaluator = SweEvaluator(runtime)
    task = _make_pytest_task()

    result = evaluator.evaluate(
        task,
        "diff --git a/src/app.py b/src/app.py\n+fixed\n",
        run_id="run-3",
    )
    assert result.resolved is True
    assert result.status == "passed"
    assert result.fail_to_pass_passed == ["tests/test_foo.py::test_fix"]
    assert result.fail_to_pass_failed == []
    assert result.pass_to_pass_passed == ["tests/test_foo.py::test_existing"]
    assert result.pass_to_pass_failed == []
    assert session.closed is True

    cmds = [" ".join(c["cmd"]) for c in session.exec_calls]
    assert any("git checkout -- tests/test_foo.py" in c for c in cmds)
    assert any("git apply" in c and "/tmp/test.patch" in c for c in cmds)


def test_evaluator_tests_failed_reports_exact_failed_lists() -> None:
    test_stdout = (
        "FAILED tests/test_foo.py::test_fix - AssertionError\n"
        "FAILED tests/test_foo.py::test_existing - RuntimeError\n"
    )
    session = FakeContainerSession(
        test_exec_result=ExecResult(exit_code=1, stdout=test_stdout, stderr="")
    )
    runtime = FakeContainerRuntime(session)
    evaluator = SweEvaluator(runtime)
    task = _make_pytest_task()

    result = evaluator.evaluate(
        task,
        "diff --git a/src/app.py b/src/app.py\n+attempt\n",
        run_id="run-4",
    )
    assert result.resolved is False
    assert result.status == "tests_failed"
    assert result.fail_to_pass_failed == ["tests/test_foo.py::test_fix"]
    assert result.pass_to_pass_failed == ["tests/test_foo.py::test_existing"]
    assert session.closed is True


def test_evaluator_timeout_and_container_error() -> None:
    timeout_session = FakeContainerSession(
        test_exec_result=ExecResult(exit_code=124, stdout="", stderr="timed out", timed_out=True)
    )
    evaluator_timeout = SweEvaluator(FakeContainerRuntime(timeout_session), timeout_sec=5.0)
    res_timeout = evaluator_timeout.evaluate(
        _make_pytest_task(),
        "diff --git a/a.py b/a.py\n+x\n",
        run_id="run-5",
    )
    assert res_timeout.resolved is False
    assert res_timeout.status == "timeout"
    assert timeout_session.closed is True

    evaluator_spawn = SweEvaluator(
        FakeContainerRuntime(spawn_error=ContainerSpawnError("no docker"))
    )
    res_err = evaluator_spawn.evaluate(
        _make_pytest_task(),
        "diff --git a/a.py b/a.py\n+x\n",
        run_id="run-6",
    )
    assert res_err.resolved is False
    assert res_err.status == "container_error"


# ---------------------------------------------------------------------------
# Docker end-to-end integration test
# ---------------------------------------------------------------------------


@pytest.mark.docker
def test_evaluator_docker_end_to_end_with_python_slim() -> None:
    runtime = DockerRuntime()
    runtime.check_available()

    # Build a tiny local image or use python:3.10-slim with a pre-seeded /tmp/repo
    # Since SweEvaluator opens a fresh session on task.docker_image, we test
    # against python:3.10-slim by wrapping runtime.session or using a setup script.
    # Here we verify real git + pytest -rA inside python:3.10-slim at /tmp/repo.
    fix_patch = (
        "diff --git a/calc.py b/calc.py\n"
        "--- a/calc.py\n"
        "+++ b/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a: int, b: int) -> int:\n"
        "-    return a - b\n"
        "+    return a + b\n"
    )
    test_patch = (
        "diff --git a/test_calc.py b/test_calc.py\n"
        "--- a/test_calc.py\n"
        "+++ b/test_calc.py\n"
        "@@ -1,3 +1,6 @@\n"
        " from calc import add\n"
        " def test_zero():\n"
        "     assert add(1, 0) == 1\n"
        "+\n"
        "+def test_positive():\n"
        "+    assert add(2, 3) == 5\n"
    )

    task = TaskSpec(
        instance_id="demo__calc-1",
        repo="demo/calc",
        problem_statement="Fix add()",
        test_patch=test_patch,
        fail_to_pass=["test_calc.py::test_positive"],
        pass_to_pass=["test_calc.py::test_zero"],
        docker_image="python:3.10-slim",
    )

    class PreseededDockerRuntime:
        def __init__(self, inner: DockerRuntime) -> None:
            self._inner = inner

        def check_available(self) -> None:
            self._inner.check_available()

        @contextmanager
        def session(
            self,
            image: str,
            *,
            run_id: str,
            task_id: str,
            workdir: str = "/tmp/repo",
            platform: str | None = None,
        ) -> Iterator[Any]:
            with self._inner.session(
                image,
                run_id=run_id,
                task_id=task_id,
                workdir="/tmp",
                platform=platform,
            ) as sess:
                setup_script = (
                    "apt-get update -qq && apt-get install -y -qq git >/dev/null && "
                    "pip install -q pytest && "
                    "mkdir -p /tmp/repo && cd /tmp/repo && git init -q && "
                    "git config user.email test@example.com && git config user.name Test && "
                    "printf 'def add(a: int, b: int) -> int:\\n    return a - b\\n' > calc.py && "
                    "printf 'from calc import add\\ndef test_zero():\\n    assert add(1, 0) == 1\\n' > test_calc.py && "
                    "git add calc.py test_calc.py && git commit -q -m init"
                )
                res = sess.exec(["bash", "-lc", setup_script], timeout_sec=120.0)
                assert res.exit_code == 0, res.stderr
                yield sess

        def cleanup_by_run_id(self, run_id: str | None = None) -> list[str]:
            return self._inner.cleanup_by_run_id(run_id)

    evaluator = SweEvaluator(PreseededDockerRuntime(runtime), timeout_sec=60.0)
    result = evaluator.evaluate(task, fix_patch, run_id="eval-docker-e2e", workdir="/tmp/repo")
    assert result.resolved is True
    assert result.status == "passed"
    assert result.fail_to_pass_passed == ["test_calc.py::test_positive"]
    assert result.pass_to_pass_passed == ["test_calc.py::test_zero"]
