"""Tests for ToolExecutor and ContainerToolExecutor."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from swe_agent.models import BudgetConfig, ContainerLostError
from swe_agent.runtime.docker_runtime import DockerRuntime
from swe_agent.runtime.protocol import ExecResult
from swe_agent.tools.container_tools import ContainerToolExecutor, truncate_head_tail
from swe_agent.tools.protocol import ToolExecutor


@dataclass
class RecordedExec:
    cmd: list[str]
    stdin: bytes | None
    timeout_sec: float
    workdir: str | None
    env: dict[str, str] | None


class FakeContainerSession:
    """In-memory/tmp_path ContainerSession that executes python3 -c helpers for real."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._container_id = "fake-container-1"
        self.calls: list[RecordedExec] = []
        self.canned_results: list[ExecResult] = []
        self.raise_on_exec: Exception | None = None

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
        self.calls.append(
            RecordedExec(
                cmd=cmd,
                stdin=stdin,
                timeout_sec=timeout_sec,
                workdir=workdir,
                env=env,
            )
        )
        if self.raise_on_exec is not None:
            raise self.raise_on_exec
        if self.canned_results:
            return self.canned_results.pop(0)

        proc = subprocess.run(
            cmd,
            input=stdin,
            capture_output=True,
            timeout=timeout_sec,
            cwd=str(self._root),
            env=env,
            check=False,
        )
        return ExecResult(
            exit_code=proc.returncode,
            stdout=proc.stdout.decode("utf-8", errors="replace"),
            stderr=proc.stderr.decode("utf-8", errors="replace"),
            timed_out=False,
        )

    def is_running(self) -> bool:
        return True

    def close(self) -> None:
        pass


def test_openai_schemas_returns_all_five_valid_function_tools(tmp_path: Path) -> None:
    session = FakeContainerSession(tmp_path)
    executor: ToolExecutor = ContainerToolExecutor(session)
    schemas = executor.openai_schemas()

    assert len(schemas) == 5
    names = [s["function"]["name"] for s in schemas]
    assert names == ["read_file", "edit_file", "write_file", "bash", "finish"]
    for schema in schemas:
        assert schema["type"] == "function"
        fn = schema["function"]
        assert isinstance(fn["description"], str) and fn["description"]
        params = fn["parameters"]
        assert params["type"] == "object"
        assert isinstance(params["properties"], dict)
        assert isinstance(params["required"], list)


def test_read_file_line_numbers_and_navigation_header(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("alpha\nbeta\ngamma\ndelta\n", encoding="utf-8")

    session = FakeContainerSession(tmp_path)
    executor = ContainerToolExecutor(session)

    res = executor.execute("tc-1", "read_file", {"path": "app.py", "start_line": 2, "end_line": 3})
    assert res.is_error is False
    assert res.tool_call_id == "tc-1"
    assert res.name == "read_file"
    assert "[File: app.py — showing lines 2-3 of 4 total" in res.content
    assert "2: beta" in res.content
    assert "3: gamma" in res.content
    assert "1: alpha" not in res.content
    assert "4: delta" not in res.content


def test_read_file_clamps_to_budget_max_read_lines_and_16kb(tmp_path: Path) -> None:
    lines = [f"line-{i}" for i in range(1, 501)]
    (tmp_path / "big.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")

    session = FakeContainerSession(tmp_path)
    budget = BudgetConfig(max_read_lines=10)
    executor = ContainerToolExecutor(session, budget=budget)

    res = executor.execute("tc-2", "read_file", {"path": "big.txt", "start_line": 1, "end_line": 9999})
    assert res.is_error is False
    assert "[File: big.txt — showing lines 1-10 of 500 total" in res.content
    assert "1: line-1" in res.content
    assert "10: line-10" in res.content
    assert "11: line-11" not in res.content

    # Also verify 16 KB cap when lines are huge
    huge_lines = [("x" * 4000) for _ in range(10)]
    (tmp_path / "wide.txt").write_text("\n".join(huge_lines) + "\n", encoding="utf-8")
    executor_default = ContainerToolExecutor(session, budget=BudgetConfig(max_read_lines=250))
    res_wide = executor_default.execute("tc-3", "read_file", {"path": "wide.txt", "start_line": 1, "end_line": 10})
    assert res_wide.is_error is False
    assert len(res_wide.content.encode("utf-8")) <= 16 * 1024 + 256


def test_read_file_errors_on_missing_file_or_invalid_range(tmp_path: Path) -> None:
    (tmp_path / "exists.txt").write_text("hello\n", encoding="utf-8")
    session = FakeContainerSession(tmp_path)
    executor = ContainerToolExecutor(session)

    missing = executor.execute("tc-1", "read_file", {"path": "nope.txt"})
    assert missing.is_error is True

    bad_start = executor.execute("tc-2", "read_file", {"path": "exists.txt", "start_line": 0})
    assert bad_start.is_error is True

    bad_end = executor.execute("tc-3", "read_file", {"path": "exists.txt", "start_line": 5, "end_line": 2})
    assert bad_end.is_error is True


def test_read_file_pagination_with_omitted_or_none_end_line(tmp_path: Path) -> None:
    lines = [f"line-{i}" for i in range(1, 301)]
    (tmp_path / "long.py").write_text("\n".join(lines) + "\n", encoding="utf-8")

    session = FakeContainerSession(tmp_path)
    executor = ContainerToolExecutor(session, budget=BudgetConfig(max_read_lines=10))

    res_omitted = executor.execute("tc-1", "read_file", {"path": "long.py", "start_line": 251})
    assert res_omitted.is_error is False
    assert "[File: long.py — showing lines 251-260 of 300 total" in res_omitted.content
    assert "251: line-251" in res_omitted.content
    assert "260: line-260" in res_omitted.content

    res_none = executor.execute("tc-2", "read_file", {"path": "long.py", "start_line": 251, "end_line": None})
    assert res_none.is_error is False
    assert "[File: long.py — showing lines 251-260 of 300 total" in res_none.content


def test_edit_file_handles_special_chars_and_requires_unique_match(tmp_path: Path) -> None:
    target = tmp_path / "script.sh"
    original = "echo 'hello'\necho \"$HOME\" `uname`\n"
    target.write_text(original, encoding="utf-8")

    session = FakeContainerSession(tmp_path)
    executor = ContainerToolExecutor(session)

    # 0 matches -> error, no mutation
    res_zero = executor.execute(
        "tc-1",
        "edit_file",
        {"path": "script.sh", "old_str": "not-present", "new_str": "x"},
    )
    assert res_zero.is_error is True
    assert target.read_text(encoding="utf-8") == original

    # Empty old_str -> error
    res_empty = executor.execute(
        "tc-2",
        "edit_file",
        {"path": "script.sh", "old_str": "", "new_str": "x"},
    )
    assert res_empty.is_error is True

    # Multiple matches -> error, no mutation
    res_multi = executor.execute(
        "tc-3",
        "edit_file",
        {"path": "script.sh", "old_str": "echo", "new_str": "printf"},
    )
    assert res_multi.is_error is True
    assert "2" in res_multi.content
    assert target.read_text(encoding="utf-8") == original

    # Exact unique match with quotes, backticks, $HOME, newlines
    res_ok = executor.execute(
        "tc-4",
        "edit_file",
        {
            "path": "script.sh",
            "old_str": "echo \"$HOME\" `uname`\n",
            "new_str": "echo '$HOME' `id`\necho \"done\"\n",
        },
    )
    assert res_ok.is_error is False
    assert target.read_text(encoding="utf-8") == "echo 'hello'\necho '$HOME' `id`\necho \"done\"\n"


def test_edit_file_warns_on_python_syntax_error(tmp_path: Path) -> None:
    py_file = tmp_path / "mod.py"
    py_file.write_text("def foo():\n    return 1\n", encoding="utf-8")

    session = FakeContainerSession(tmp_path)
    executor = ContainerToolExecutor(session)

    res = executor.execute(
        "tc-1",
        "edit_file",
        {"path": "mod.py", "old_str": "def foo():\n    return 1", "new_str": "def foo(:\n    return 1"},
    )
    assert res.is_error is False
    assert "SyntaxError" in res.content
    assert "def foo(:" in py_file.read_text(encoding="utf-8")


def test_write_file_creates_parents_and_respects_overwrite(tmp_path: Path) -> None:
    session = FakeContainerSession(tmp_path)
    executor = ContainerToolExecutor(session)

    res_new = executor.execute(
        "tc-1",
        "write_file",
        {"path": "nested/dir/hello.txt", "content": "line1\n$HOME `test`\n"},
    )
    assert res_new.is_error is False
    written = tmp_path / "nested/dir/hello.txt"
    assert written.read_text(encoding="utf-8") == "line1\n$HOME `test`\n"

    # Refuse overwrite when overwrite=False (default)
    res_refuse = executor.execute(
        "tc-2",
        "write_file",
        {"path": "nested/dir/hello.txt", "content": "replaced"},
    )
    assert res_refuse.is_error is True
    assert written.read_text(encoding="utf-8") == "line1\n$HOME `test`\n"

    # Allow overwrite when overwrite=True
    res_overwrite = executor.execute(
        "tc-3",
        "write_file",
        {"path": "nested/dir/hello.txt", "content": "replaced", "overwrite": True},
    )
    assert res_overwrite.is_error is False
    assert written.read_text(encoding="utf-8") == "replaced"


def test_truncate_head_tail_preserves_25_head_and_75_tail() -> None:
    head = "H" * 1000
    middle = "M" * 5000
    tail = "T" * 1000
    text = head + middle + tail

    truncated = truncate_head_tail(text, max_bytes=1000, head_ratio=0.25)
    assert len(truncated.encode("utf-8")) <= 1000
    assert "omitted" in truncated.lower()
    # Roughly 25% head (~230 chars) and 75% tail (~700 chars)
    assert truncated.startswith("H" * 150)
    assert truncated.endswith("T" * 500)


def test_bash_wraps_conda_timeout_env_truncates_and_reports_timeout(tmp_path: Path) -> None:
    session = FakeContainerSession(tmp_path)
    executor = ContainerToolExecutor(session, budget=BudgetConfig(bash_output_max_bytes=512))

    # Huge output -> truncated
    big_out = "A" * 400 + "B" * 2000 + "C" * 400
    session.canned_results.append(ExecResult(exit_code=0, stdout=big_out, stderr="", timed_out=False))
    res = executor.execute("tc-1", "bash", {"command": "echo hi", "timeout_sec": 30})
    assert res.is_error is False
    assert len(session.calls) == 1
    call = session.calls[0]
    assert call.cmd[:2] == ["bash", "-lc"]
    assert "source /opt/miniconda3/bin/activate testbed >/dev/null 2>&1 || true" in call.cmd[2]
    assert "timeout -k 5 30" in call.cmd[2]
    assert call.env == {"PAGER": "cat", "GIT_PAGER": "cat", "CI": "true"}
    assert len(res.content.encode("utf-8")) <= 512 + 128
    assert "omitted" in res.content.lower()

    # Timed out -> clearly reported
    session.canned_results.append(ExecResult(exit_code=-1, stdout="partial", stderr="", timed_out=True))
    res_to = executor.execute("tc-2", "bash", {"command": "sleep 100", "timeout_sec": 5})
    assert res_to.is_error is True
    assert "timed out" in res_to.content.lower() or "timed_out=True" in res_to.content

    # Inner GNU timeout exit code 124 -> also reported as timed out
    session.canned_results.append(ExecResult(exit_code=124, stdout="", stderr="", timed_out=False))
    res_124 = executor.execute("tc-3", "bash", {"command": "sleep 100", "timeout_sec": 5})
    assert res_124.is_error is True
    assert "timed_out=True" in res_124.content
    assert "else bash -c" in session.calls[-1].cmd[2]


def test_finish_returns_finished_without_calling_session_exec(tmp_path: Path) -> None:
    session = FakeContainerSession(tmp_path)
    executor = ContainerToolExecutor(session)

    res = executor.execute("tc-fin", "finish", {"summary": "Fixed bug in parser."})
    assert res.finished is True
    assert res.is_error is False
    assert res.finish_summary == "Fixed bug in parser."
    assert res.content == "Fixed bug in parser."
    assert session.calls == []


def test_export_patch_runs_git_diff_with_filemode_false(tmp_path: Path) -> None:
    session = FakeContainerSession(tmp_path)
    session.canned_results.append(ExecResult(exit_code=0, stdout="diff --git a/x b/x\n", stderr=""))
    executor = ContainerToolExecutor(session)

    patch = executor.export_patch()
    assert patch == "diff --git a/x b/x\n"
    assert session.calls[0].cmd == ["git", "-c", "core.fileMode=false", "diff"]


def test_invalid_tool_or_bad_arguments_return_error_and_container_lost_propagates(tmp_path: Path) -> None:
    session = FakeContainerSession(tmp_path)
    executor = ContainerToolExecutor(session)

    unknown = executor.execute("tc-1", "nonexistent_tool", {})
    assert unknown.is_error is True

    missing_arg = executor.execute("tc-2", "read_file", {})
    assert missing_arg.is_error is True

    wrong_type = executor.execute("tc-3", "read_file", {"path": "a.py", "start_line": True})
    assert wrong_type.is_error is True

    wrong_args_type = executor.execute("tc-4", "bash", "echo hi")  # type: ignore[arg-type]
    assert wrong_args_type.is_error is True

    session.raise_on_exec = ContainerLostError("container died")
    with pytest.raises(ContainerLostError):
        executor.execute("tc-5", "bash", {"command": "ls"})


@pytest.mark.docker
def test_docker_container_tools_round_trip() -> None:
    runtime = DockerRuntime()
    runtime.check_available()

    with runtime.session(
        "python:3.10-slim",
        run_id="test-tools-roundtrip",
        task_id="roundtrip",
        workdir="/tmp",
    ) as session:
        executor = ContainerToolExecutor(session)

        w = executor.execute("1", "write_file", {"path": "sub/demo.py", "content": "x = 1\n"})
        assert w.is_error is False

        r = executor.execute("2", "read_file", {"path": "sub/demo.py"})
        assert r.is_error is False
        assert "1: x = 1" in r.content

        e = executor.execute("3", "edit_file", {"path": "sub/demo.py", "old_str": "x = 1", "new_str": "x = 42"})
        assert e.is_error is False

        b = executor.execute("4", "bash", {"command": "python3 sub/demo.py && python3 -c 'import os; print(os.environ.get(\"CI\"))'"})
        assert b.is_error is False
        assert "true" in b.content

        f = executor.execute("5", "finish", {"summary": "done"})
        assert f.finished is True
