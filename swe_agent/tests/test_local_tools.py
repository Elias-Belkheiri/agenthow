"""Tests for path-confined local tools, diff previews, approval, and undo stack."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from swe_agent.models import BudgetConfig
from swe_agent.runtime.seatbelt import SeatbeltExecResult, SeatbeltRunner
from swe_agent.tools.local_tools import (
    ApprovalRequest,
    LocalSeatbeltToolExecutor,
    UndoEntry,
    format_colored_diff,
)


def _make_executor(
    workspace: Path,
    *,
    approval_handler=None,
    seatbelt: SeatbeltRunner | MagicMock | None = None,
    budget: BudgetConfig | None = None,
) -> LocalSeatbeltToolExecutor:
    if seatbelt is None:
        seatbelt = MagicMock(spec=SeatbeltRunner)
        seatbelt.run.return_value = SeatbeltExecResult(
            exit_code=0, stdout="ok\n", stderr="", timed_out=False, truncated=False
        )
    if approval_handler is None:
        approval_handler = lambda _req: "y"
    return LocalSeatbeltToolExecutor(
        workspace_root=workspace,
        seatbelt=seatbelt,
        approval_handler=approval_handler,
        budget=budget,
    )


def test_openai_schemas_returns_all_six_tools(tmp_path: Path) -> None:
    executor = _make_executor(tmp_path)
    schemas = executor.openai_schemas()
    names = [s["function"]["name"] for s in schemas]
    assert names == ["read_file", "edit_file", "write_file", "grep_search", "find_files", "bash"]


def test_path_confinement_rejects_traversal_absolute_and_symlinks(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("secret", encoding="utf-8")

    symlink_escape = workspace / "escape_link.txt"
    symlink_escape.symlink_to(outside_file)

    executor = _make_executor(workspace)

    for tool_name, args in [
        ("read_file", {"path": "../outside.txt"}),
        ("read_file", {"path": str(outside_file)}),
        ("read_file", {"path": "escape_link.txt"}),
        ("write_file", {"path": "../outside.txt", "content": "x", "overwrite": True}),
        ("edit_file", {"path": "escape_link.txt", "old_str": "secret", "new_str": "leak"}),
        ("grep_search", {"pattern": "secret", "path": "../"}),
        ("find_files", {"pattern": "*.txt", "path": str(tmp_path)}),
    ]:
        result = executor.execute("tc-1", tool_name, args)
        assert result.is_error is True, f"Expected confinement error for {tool_name} {args}"


def test_read_file_pagination_header_and_byte_cap(tmp_path: Path) -> None:
    target = tmp_path / "sample.py"
    lines = [f"line_{i} = {'x' * 40}" for i in range(1, 21)]
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")

    executor = _make_executor(tmp_path, budget=BudgetConfig(max_read_lines=5))
    res = executor.execute("tc-read", "read_file", {"path": "sample.py", "start_line": 3, "end_line": 10})
    assert res.is_error is False
    assert "showing lines 3-7 of 20 total" in res.content
    assert "use start_line=8 to read more" in res.content
    assert "3: line_3" in res.content
    assert "7: line_7" in res.content
    assert "8: line_8" not in res.content

    # Byte cap check (> 16 KB)
    big_file = tmp_path / "big.txt"
    big_file.write_text(("A" * 500 + "\n") * 100, encoding="utf-8")
    executor_big = _make_executor(tmp_path, budget=BudgetConfig(max_read_lines=250))
    big_res = executor_big.execute("tc-big", "read_file", {"path": "big.txt"})
    assert big_res.is_error is False
    assert len(big_res.content.encode("utf-8")) <= 17 * 1024
    assert "use start_line=" in big_res.content


def test_grep_search_matches_skips_ignored_dirs_and_respects_glob_and_max(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("def target_fn():\n    return 1\n", encoding="utf-8")
    (tmp_path / "notes.md").write_text("target_fn in docs\n", encoding="utf-8")
    for ignored in (".git", ".venv", "node_modules"):
        d = tmp_path / ignored
        d.mkdir()
        (d / "ignored.py").write_text("target_fn should be skipped\n", encoding="utf-8")

    executor = _make_executor(tmp_path)

    res = executor.execute("tc-grep", "grep_search", {"pattern": "target_fn", "glob": "*.py"})
    assert res.is_error is False
    assert "app.py:1:def target_fn():" in res.content
    assert "notes.md" not in res.content
    assert "ignored.py" not in res.content

    # Respects max_results
    (tmp_path / "extra.py").write_text("target_fn\ntarget_fn\n", encoding="utf-8")
    res_max = executor.execute(
        "tc-grep-max", "grep_search", {"pattern": "target_fn", "glob": "*.py", "max_results": 2}
    )
    assert res_max.is_error is False
    match_lines = [ln for ln in res_max.content.splitlines() if ":target_fn" in ln or "def target_fn" in ln]
    assert len(match_lines) == 2


def test_find_files_matches_patterns_and_skips_ignored_dirs(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("", encoding="utf-8")
    (tmp_path / "src" / "README.md").write_text("", encoding="utf-8")
    for ignored in (".git", ".venv", "node_modules"):
        d = tmp_path / ignored
        d.mkdir()
        (d / "hidden.py").write_text("", encoding="utf-8")

    executor = _make_executor(tmp_path)
    res = executor.execute("tc-find", "find_files", {"pattern": "*.py"})
    assert res.is_error is False
    assert "src/main.py" in res.content
    assert "README.md" not in res.content
    assert "hidden.py" not in res.content


def test_edit_file_match_count_errors(tmp_path: Path) -> None:
    target = tmp_path / "mod.py"
    target.write_text("x = 1\nx = 1\n", encoding="utf-8")
    executor = _make_executor(tmp_path)

    zero = executor.execute(
        "tc-0", "edit_file", {"path": "mod.py", "old_str": "missing", "new_str": "y = 2"}
    )
    assert zero.is_error is True

    multi = executor.execute(
        "tc-2", "edit_file", {"path": "mod.py", "old_str": "x = 1", "new_str": "y = 2"}
    )
    assert multi.is_error is True


def test_edit_file_approval_ast_warning_and_undo_recording(tmp_path: Path) -> None:
    target = tmp_path / "mod.py"
    target.write_text("def ok():\n    return 1\n", encoding="utf-8")
    seen_requests: list[ApprovalRequest] = []

    def handler(req: ApprovalRequest):
        seen_requests.append(req)
        return "y"

    executor = _make_executor(tmp_path, approval_handler=handler)
    res = executor.execute(
        "tc-edit",
        "edit_file",
        {"path": "mod.py", "old_str": "    return 1", "new_str": "    return ("},
    )
    assert res.is_error is False
    assert "WARNING: SyntaxError" in res.content
    assert len(seen_requests) == 1
    assert seen_requests[0].tool_name == "edit_file"
    assert seen_requests[0].diff is not None
    assert "-    return 1" in seen_requests[0].diff
    assert "+    return (" in seen_requests[0].diff
    assert executor.undo_depth == 1
    assert executor.undo_stack[-1] == UndoEntry(
        path=target.resolve(), previous_content="def ok():\n    return 1\n"
    )


def test_allow_all_edits_skips_edit_and_write_prompts_but_still_prompts_bash(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    prompts: list[str] = []

    def handler(req: ApprovalRequest):
        prompts.append(req.tool_name)
        if req.tool_name == "edit_file":
            return "a"
        return "y"

    executor = _make_executor(tmp_path, approval_handler=handler)

    r1 = executor.execute("tc-1", "edit_file", {"path": "a.txt", "old_str": "hello", "new_str": "hi"})
    r2 = executor.execute("tc-2", "write_file", {"path": "b.txt", "content": "new\n"})
    r3 = executor.execute("tc-3", "bash", {"command": "echo hi"})
    r4 = executor.execute("tc-4", "bash", {"command": "echo again"})

    assert not r1.is_error and not r2.is_error and not r3.is_error and not r4.is_error
    assert prompts == ["edit_file", "bash", "bash"]


def test_edit_file_denial_leaves_file_unchanged(tmp_path: Path) -> None:
    target = tmp_path / "keep.py"
    target.write_text("value = 1\n", encoding="utf-8")
    executor = _make_executor(tmp_path, approval_handler=lambda _req: "n")

    res = executor.execute(
        "tc-deny", "edit_file", {"path": "keep.py", "old_str": "value = 1", "new_str": "value = 2"}
    )
    assert res.is_error is True
    assert res.content == "User denied this action."
    assert target.read_text(encoding="utf-8") == "value = 1\n"
    assert executor.undo_depth == 0


def test_write_file_overwrite_guard_diff_and_undo_entry(tmp_path: Path) -> None:
    existing = tmp_path / "exists.txt"
    existing.write_text("old\n", encoding="utf-8")
    seen: list[ApprovalRequest] = []

    def handler(req: ApprovalRequest):
        seen.append(req)
        return "y"

    executor = _make_executor(tmp_path, approval_handler=handler)

    refused = executor.execute("tc-w1", "write_file", {"path": "exists.txt", "content": "new\n"})
    assert refused.is_error is True
    assert existing.read_text(encoding="utf-8") == "old\n"

    created = executor.execute("tc-w2", "write_file", {"path": "sub/new.txt", "content": "hello\n"})
    assert created.is_error is False
    assert (tmp_path / "sub" / "new.txt").read_text(encoding="utf-8") == "hello\n"
    assert executor.undo_stack[-1].previous_content is None
    assert seen[-1].tool_name == "write_file"
    assert seen[-1].diff is not None
    assert "+hello" in seen[-1].diff

    overwritten = executor.execute(
        "tc-w3",
        "write_file",
        {"path": "exists.txt", "content": "new\n", "overwrite": True},
    )
    assert overwritten.is_error is False
    assert existing.read_text(encoding="utf-8") == "new\n"
    assert executor.undo_stack[-1].previous_content == "old\n"


def test_undo_last_reverts_edit_deletes_created_file_and_handles_empty(tmp_path: Path) -> None:
    executor = _make_executor(tmp_path)
    assert "empty" in executor.undo_last().lower()

    f = tmp_path / "demo.txt"
    f.write_text("v1\n", encoding="utf-8")
    executor.execute("tc-e", "edit_file", {"path": "demo.txt", "old_str": "v1", "new_str": "v2"})
    executor.execute("tc-w", "write_file", {"path": "created.txt", "content": "hi\n"})

    msg1 = executor.undo_last()
    assert "created.txt" in msg1
    assert not (tmp_path / "created.txt").exists()

    msg2 = executor.undo_last()
    assert "demo.txt" in msg2
    assert f.read_text(encoding="utf-8") == "v1\n"
    assert executor.undo_depth == 0


def test_bash_always_prompts_delegates_to_seatbelt_and_handles_denial(tmp_path: Path) -> None:
    seatbelt = MagicMock(spec=SeatbeltRunner)
    seatbelt.run.return_value = SeatbeltExecResult(
        exit_code=0, stdout="ran\n", stderr="", timed_out=False, truncated=False
    )
    seen: list[ApprovalRequest] = []

    def approve(req: ApprovalRequest):
        seen.append(req)
        return "y"

    executor = _make_executor(tmp_path, approval_handler=approve, seatbelt=seatbelt)
    res = executor.execute("tc-b1", "bash", {"command": "pytest -q", "timeout_sec": 30})
    assert res.is_error is False
    assert "Exit code: 0" in res.content
    assert "ran" in res.content
    assert len(seen) == 1
    assert seen[0].tool_name == "bash"
    assert seen[0].command == "pytest -q"
    assert seen[0].allow_session_option is False
    seatbelt.run.assert_called_once_with("pytest -q", timeout_s=30)

    seatbelt.run.reset_mock()
    executor_deny = _make_executor(tmp_path, approval_handler=lambda _req: "n", seatbelt=seatbelt)
    denied = executor_deny.execute("tc-b2", "bash", {"command": "rm -rf /"})
    assert denied.is_error is True
    assert denied.content == "User denied this action."
    seatbelt.run.assert_not_called()


def test_format_colored_diff_adds_ansi_colors() -> None:
    colored = format_colored_diff("--- a/f.py\n+++ b/f.py\n@@ -1 +1 @@\n-old\n+new\n")
    assert "\033[31m-old" in colored
    assert "\033[32m+new" in colored
    assert "\033[36m@@ -1 +1 @@" in colored
