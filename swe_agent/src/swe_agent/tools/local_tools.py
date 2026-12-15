"""Path-confined local tool executor with search, diff previews, approval, and undo."""

from __future__ import annotations

import ast
from dataclasses import dataclass
import difflib
import fnmatch
import os
from pathlib import Path
import re
from typing import Any, Callable, Iterator, Literal

from swe_agent.models import BudgetConfig, ToolResult
from swe_agent.runtime.seatbelt import SeatbeltRunner

_MAX_READ_BYTES = 16 * 1024
_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)

ApprovalDecision = Literal["y", "n", "a"]


@dataclass(frozen=True)
class ApprovalRequest:
    """Details presented to the user before mutating files or running bash."""

    tool_name: str
    summary: str
    diff: str | None = None
    command: str | None = None
    allow_session_option: bool = False


@dataclass(frozen=True)
class UndoEntry:
    """Snapshot required to revert a single file edit or creation."""

    path: Path
    previous_content: str | None


def format_colored_diff(diff_text: str) -> str:
    """Colorize a unified diff with ANSI escape codes for terminal display."""
    reset = "\033[0m"
    out: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith(("+++", "---")):
            out.append(f"\033[1m{line}{reset}")
        elif line.startswith("@@"):
            out.append(f"\033[36m{line}{reset}")
        elif line.startswith("+"):
            out.append(f"\033[32m{line}{reset}")
        elif line.startswith("-"):
            out.append(f"\033[31m{line}{reset}")
        else:
            out.append(line)
    return "\n".join(out)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _unified_diff(old_text: str, new_text: str, rel_path: str) -> str:
    diff_lines = difflib.unified_diff(
        old_text.splitlines(keepends=True),
        new_text.splitlines(keepends=True),
        fromfile=f"a/{rel_path}",
        tofile=f"b/{rel_path}",
    )
    return "".join(diff_lines)


def _check_python_syntax(path: Path, content: str) -> str | None:
    if path.suffix != ".py":
        return None
    try:
        ast.parse(content, filename=str(path))
    except SyntaxError as exc:
        return f"WARNING: SyntaxError in {path.name} at line {exc.lineno}: {exc.msg}"
    return None


class LocalSeatbeltToolExecutor:
    """Executes path-confined file/search tools and Seatbelt-sandboxed bash locally."""

    def __init__(
        self,
        workspace_root: Path,
        seatbelt: SeatbeltRunner,
        approval_handler: Callable[[ApprovalRequest], ApprovalDecision],
        *,
        budget: BudgetConfig | None = None,
        allow_edits_session: bool = False,
    ) -> None:
        self.workspace_root = workspace_root.resolve()
        self.seatbelt = seatbelt
        self.approval_handler = approval_handler
        self._budget = budget or BudgetConfig()
        self.allow_edits_session = allow_edits_session
        self.undo_stack: list[UndoEntry] = []

    @property
    def undo_depth(self) -> int:
        """Number of revertible edits currently on the undo stack."""
        return len(self.undo_stack)

    def undo_last(self) -> str:
        """Revert the most recent file edit or creation on the undo stack."""
        if not self.undo_stack:
            return "Nothing to undo (undo stack is empty)."

        entry = self.undo_stack.pop()
        rel = self._display_path(entry.path)
        if entry.previous_content is None:
            if entry.path.exists():
                entry.path.unlink()
            return f"Reverted creation of {rel} (deleted file)."

        entry.path.parent.mkdir(parents=True, exist_ok=True)
        entry.path.write_text(entry.previous_content, encoding="utf-8")
        return f"Reverted {rel} to previous content."

    def openai_schemas(self) -> list[dict[str, Any]]:
        """Return OpenAI function-calling tool schemas for all 6 local tools."""
        return [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": (
                        "Read a slice of a file with 1-based line numbers. "
                        f"Clamped to {self._budget.max_read_lines} lines and 16 KB per call."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": "Path to the file within the workspace.",
                            },
                            "start_line": {
                                "type": "integer",
                                "description": "1-based starting line number (default 1).",
                            },
                            "end_line": {
                                "type": "integer",
                                "description": (
                                    "1-based ending line number inclusive "
                                    f"(default: start_line + {self._budget.max_read_lines - 1})."
                                ),
                            },
                        },
                        "required": ["path"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "edit_file",
                    "description": (
                        "Replace an exact unique substring in an existing file. "
                        "Fails if old_str matches 0 or more than 1 times."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": "Path to the file to edit.",
                            },
                            "old_str": {
                                "type": "string",
                                "description": "Exact non-empty substring to replace.",
                            },
                            "new_str": {
                                "type": "string",
                                "description": "Replacement text.",
                            },
                        },
                        "required": ["path", "old_str", "new_str"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "description": (
                        "Create a new file (including parent directories) or overwrite "
                        "an existing file when overwrite=true."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": "Path to the file to write.",
                            },
                            "content": {
                                "type": "string",
                                "description": "Full file content to write.",
                            },
                            "overwrite": {
                                "type": "boolean",
                                "description": "Whether to overwrite an existing file (default false).",
                            },
                        },
                        "required": ["path", "content"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "grep_search",
                    "description": (
                        "Search text files in the workspace for a regex pattern, returning "
                        "file:line:content matches."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "pattern": {
                                "type": "string",
                                "description": "Regular expression pattern to search for.",
                            },
                            "path": {
                                "type": "string",
                                "description": "Optional directory or file path within the workspace (default '.').",
                            },
                            "glob": {
                                "type": "string",
                                "description": "Optional filename glob filter (e.g. '*.py').",
                            },
                            "max_results": {
                                "type": "integer",
                                "description": "Maximum number of matching lines to return (default 50).",
                            },
                        },
                        "required": ["pattern"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "find_files",
                    "description": "Find files in the workspace matching a filename or glob pattern.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "pattern": {
                                "type": "string",
                                "description": "Filename or glob pattern (e.g. '*.py', 'test_*.py').",
                            },
                            "path": {
                                "type": "string",
                                "description": "Optional subdirectory within the workspace (default '.').",
                            },
                            "max_results": {
                                "type": "integer",
                                "description": "Maximum number of file paths to return (default 100).",
                            },
                        },
                        "required": ["pattern"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "bash",
                    "description": "Execute a bash command inside the macOS Seatbelt sandbox.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {
                                "type": "string",
                                "description": "Bash command to run.",
                            },
                            "timeout_sec": {
                                "type": "integer",
                                "description": "Timeout in seconds (default 60).",
                            },
                        },
                        "required": ["command"],
                    },
                },
            },
        ]

    def execute(self, tool_call_id: str, name: str, arguments: dict[str, Any]) -> ToolResult:
        """Validate arguments and dispatch a local tool call."""
        if not isinstance(arguments, dict):
            return self._error(tool_call_id, name, "Invalid arguments: expected a JSON object.")

        handlers = {
            "read_file": self._read_file,
            "edit_file": self._edit_file,
            "write_file": self._write_file,
            "grep_search": self._grep_search,
            "find_files": self._find_files,
            "bash": self._bash,
        }
        handler = handlers.get(name)
        if handler is None:
            return self._error(tool_call_id, name, f"Unknown tool: {name}")
        return handler(tool_call_id, arguments)

    def _error(self, tool_call_id: str, name: str, message: str) -> ToolResult:
        return ToolResult(
            tool_call_id=tool_call_id,
            name=name,
            content=message,
            is_error=True,
        )

    def _display_path(self, resolved: Path) -> str:
        try:
            return resolved.relative_to(self.workspace_root).as_posix() or "."
        except ValueError:
            return str(resolved)

    def _resolve_confined_path(self, raw_path: str) -> Path:
        if not raw_path or "\x00" in raw_path:
            raise ValueError("Invalid path.")
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = self.workspace_root / candidate
        resolved = candidate.resolve()
        if not resolved.is_relative_to(self.workspace_root):
            raise ValueError(f"Path escapes workspace root: {raw_path}")
        return resolved

    def _request_edit_approval(self, tool_name: str, summary: str, diff_text: str) -> bool:
        if self.allow_edits_session:
            return True
        decision = self.approval_handler(
            ApprovalRequest(
                tool_name=tool_name,
                summary=summary,
                diff=diff_text,
                allow_session_option=True,
            )
        )
        if decision == "a":
            self.allow_edits_session = True
            return True
        return decision == "y"

    def _iter_workspace_files(self, base: Path) -> Iterator[tuple[Path, str]]:
        if base.is_file():
            yield base, self._display_path(base)
            return
        if not base.is_dir():
            return

        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d not in _SKIP_DIRS
                and (Path(dirpath) / d).resolve().is_relative_to(self.workspace_root)
            )
            for filename in sorted(filenames):
                file_path = Path(dirpath) / filename
                resolved = file_path.resolve()
                if not resolved.is_relative_to(self.workspace_root) or not resolved.is_file():
                    continue
                yield resolved, self._display_path(resolved)

    def _read_file(self, tool_call_id: str, args: dict[str, Any]) -> ToolResult:
        raw_path = args.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            return self._error(
                tool_call_id, "read_file", "Missing or invalid 'path' (non-empty string required)."
            )

        start_line = args.get("start_line", 1)
        if not _is_int(start_line):
            return self._error(
                tool_call_id, "read_file", "'start_line' and 'end_line' must be integers."
            )
        if start_line < 1:
            return self._error(
                tool_call_id, "read_file", f"Invalid line range: start_line={start_line}."
            )

        raw_end = args.get("end_line")
        end_line = start_line + self._budget.max_read_lines - 1 if raw_end is None else raw_end
        if not _is_int(end_line):
            return self._error(
                tool_call_id, "read_file", "'start_line' and 'end_line' must be integers."
            )
        if end_line < start_line:
            return self._error(
                tool_call_id,
                "read_file",
                f"Invalid line range: start_line={start_line}, end_line={end_line}.",
            )

        try:
            resolved = self._resolve_confined_path(raw_path)
        except ValueError as exc:
            return self._error(tool_call_id, "read_file", str(exc))

        if not resolved.is_file():
            return self._error(tool_call_id, "read_file", f"File not found: {raw_path}")

        rel = self._display_path(resolved)
        lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
        total = len(lines)
        if total == 0:
            return ToolResult(
                tool_call_id=tool_call_id,
                name="read_file",
                content=f"[File: {rel} — empty file (0 lines)]",
                is_error=False,
            )

        if start_line > total:
            return self._error(
                tool_call_id,
                "read_file",
                f"start_line {start_line} exceeds file length ({total} lines) in {rel}",
            )

        clamped_end = min(end_line, start_line + self._budget.max_read_lines - 1)
        selected = lines[start_line - 1 : clamped_end]
        out_lines: list[str] = []
        used_bytes = 0
        for idx, line in enumerate(selected):
            lineno = start_line + idx
            formatted = f"{lineno}: {line}"
            line_bytes = len(formatted.encode("utf-8")) + 1
            if out_lines and used_bytes + line_bytes > _MAX_READ_BYTES:
                break
            if not out_lines and line_bytes > _MAX_READ_BYTES:
                raw = formatted.encode("utf-8")[:_MAX_READ_BYTES].decode("utf-8", errors="ignore")
                out_lines.append(f"{raw}... [line truncated]")
                break
            out_lines.append(formatted)
            used_bytes += line_bytes

        shown_start = start_line
        shown_end = start_line + len(out_lines) - 1
        if shown_end < total:
            header = (
                f"[File: {rel} — showing lines {shown_start}-{shown_end} of {total} total; "
                f"use start_line={shown_end + 1} to read more]"
            )
        else:
            header = f"[File: {rel} — showing lines {shown_start}-{shown_end} of {total} total]"

        return ToolResult(
            tool_call_id=tool_call_id,
            name="read_file",
            content=header + "\n" + "\n".join(out_lines),
            is_error=False,
        )

    def _edit_file(self, tool_call_id: str, args: dict[str, Any]) -> ToolResult:
        raw_path = args.get("path")
        old_str = args.get("old_str")
        new_str = args.get("new_str")
        if not isinstance(raw_path, str) or not raw_path:
            return self._error(
                tool_call_id, "edit_file", "Missing or invalid 'path' (non-empty string required)."
            )
        if not isinstance(old_str, str) or not old_str:
            return self._error(
                tool_call_id, "edit_file", "Missing or empty 'old_str' (non-empty string required)."
            )
        if not isinstance(new_str, str):
            return self._error(
                tool_call_id, "edit_file", "Missing or invalid 'new_str' (string required)."
            )

        try:
            resolved = self._resolve_confined_path(raw_path)
        except ValueError as exc:
            return self._error(tool_call_id, "edit_file", str(exc))

        if not resolved.is_file():
            return self._error(tool_call_id, "edit_file", f"File not found: {raw_path}")

        rel = self._display_path(resolved)
        content = resolved.read_text(encoding="utf-8", errors="replace")
        count = content.count(old_str)
        if count == 0:
            return self._error(tool_call_id, "edit_file", f"old_str not found in {rel}")
        if count > 1:
            return self._error(
                tool_call_id,
                "edit_file",
                f"old_str matched {count} times in {rel}; must match exactly once",
            )

        updated = content.replace(old_str, new_str, 1)
        diff_text = _unified_diff(content, updated, rel)
        if not self._request_edit_approval("edit_file", f"Edit {rel}", diff_text):
            return self._error(tool_call_id, "edit_file", "User denied this action.")

        resolved.write_text(updated, encoding="utf-8")
        self.undo_stack.append(UndoEntry(path=resolved, previous_content=content))

        msg = f"Edited {rel}."
        syntax_warning = _check_python_syntax(resolved, updated)
        if syntax_warning:
            msg = f"{msg}\n{syntax_warning}"

        return ToolResult(tool_call_id=tool_call_id, name="edit_file", content=msg, is_error=False)

    def _write_file(self, tool_call_id: str, args: dict[str, Any]) -> ToolResult:
        raw_path = args.get("path")
        content = args.get("content")
        overwrite = args.get("overwrite", False)
        if not isinstance(raw_path, str) or not raw_path:
            return self._error(
                tool_call_id, "write_file", "Missing or invalid 'path' (non-empty string required)."
            )
        if not isinstance(content, str):
            return self._error(
                tool_call_id, "write_file", "Missing or invalid 'content' (string required)."
            )
        if not isinstance(overwrite, bool):
            return self._error(tool_call_id, "write_file", "'overwrite' must be a boolean.")

        try:
            resolved = self._resolve_confined_path(raw_path)
        except ValueError as exc:
            return self._error(tool_call_id, "write_file", str(exc))

        rel = self._display_path(resolved)
        previous_content: str | None = None
        if resolved.exists():
            if resolved.is_dir():
                return self._error(tool_call_id, "write_file", f"Path is a directory: {rel}")
            if not overwrite:
                return self._error(
                    tool_call_id,
                    "write_file",
                    f"File already exists: {rel} (pass overwrite=True to replace)",
                )
            previous_content = resolved.read_text(encoding="utf-8", errors="replace")

        diff_text = _unified_diff(previous_content or "", content, rel)
        if not self._request_edit_approval("write_file", f"Write {rel}", diff_text):
            return self._error(tool_call_id, "write_file", "User denied this action.")

        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(content, encoding="utf-8")
        self.undo_stack.append(UndoEntry(path=resolved, previous_content=previous_content))

        byte_count = len(content.encode("utf-8"))
        msg = f"Wrote {byte_count} bytes to {rel}."
        syntax_warning = _check_python_syntax(resolved, content)
        if syntax_warning:
            msg = f"{msg}\n{syntax_warning}"

        return ToolResult(tool_call_id=tool_call_id, name="write_file", content=msg, is_error=False)

    def _grep_search(self, tool_call_id: str, args: dict[str, Any]) -> ToolResult:
        pattern = args.get("pattern")
        raw_path = args.get("path", ".")
        file_glob = args.get("glob")
        max_results = args.get("max_results", 50)

        if not isinstance(pattern, str) or not pattern:
            return self._error(
                tool_call_id,
                "grep_search",
                "Missing or invalid 'pattern' (non-empty string required).",
            )
        if not isinstance(raw_path, str) or not raw_path:
            return self._error(tool_call_id, "grep_search", "Invalid 'path'.")
        if file_glob is not None and not isinstance(file_glob, str):
            return self._error(tool_call_id, "grep_search", "'glob' must be a string.")
        if not _is_int(max_results) or max_results < 1:
            return self._error(
                tool_call_id, "grep_search", "'max_results' must be a positive integer."
            )

        try:
            regex = re.compile(pattern)
        except re.error as exc:
            return self._error(tool_call_id, "grep_search", f"Invalid regex pattern: {exc}")

        try:
            base = self._resolve_confined_path(raw_path)
        except ValueError as exc:
            return self._error(tool_call_id, "grep_search", str(exc))

        if not base.exists():
            return self._error(tool_call_id, "grep_search", f"Path not found: {raw_path}")

        cap = min(max_results, 200)
        matches: list[str] = []
        truncated = False

        for file_path, rel in self._iter_workspace_files(base):
            if file_glob and not (
                fnmatch.fnmatch(file_path.name, file_glob) or fnmatch.fnmatch(rel, file_glob)
            ):
                continue
            try:
                raw_bytes = file_path.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw_bytes[:8192]:
                continue

            text = raw_bytes.decode("utf-8", errors="replace")
            for lineno, line in enumerate(text.splitlines(), start=1):
                if regex.search(line):
                    matches.append(f"{rel}:{lineno}:{line}")
                    if len(matches) >= cap:
                        truncated = True
                        break
            if truncated:
                break

        if not matches:
            return ToolResult(
                tool_call_id=tool_call_id,
                name="grep_search",
                content=f"No matches found for pattern: {pattern}",
                is_error=False,
            )

        output = "\n".join(matches)
        if truncated:
            output += f"\n[Showing first {cap} matches]"
        return ToolResult(
            tool_call_id=tool_call_id, name="grep_search", content=output, is_error=False
        )

    def _find_files(self, tool_call_id: str, args: dict[str, Any]) -> ToolResult:
        pattern = args.get("pattern", "*")
        raw_path = args.get("path", ".")
        max_results = args.get("max_results", 100)

        if not isinstance(pattern, str) or not pattern:
            return self._error(
                tool_call_id,
                "find_files",
                "Missing or invalid 'pattern' (non-empty string required).",
            )
        if not isinstance(raw_path, str) or not raw_path:
            return self._error(tool_call_id, "find_files", "Invalid 'path'.")
        if not _is_int(max_results) or max_results < 1:
            return self._error(
                tool_call_id, "find_files", "'max_results' must be a positive integer."
            )

        try:
            base = self._resolve_confined_path(raw_path)
        except ValueError as exc:
            return self._error(tool_call_id, "find_files", str(exc))

        if not base.exists():
            return self._error(tool_call_id, "find_files", f"Path not found: {raw_path}")

        cap = min(max_results, 500)
        found: list[str] = []
        truncated = False

        for file_path, rel in self._iter_workspace_files(base):
            if fnmatch.fnmatch(file_path.name, pattern) or fnmatch.fnmatch(rel, pattern):
                found.append(rel)
                if len(found) >= cap:
                    truncated = True
                    break

        if not found:
            return ToolResult(
                tool_call_id=tool_call_id,
                name="find_files",
                content=f"No files matching '{pattern}' found.",
                is_error=False,
            )

        output = "\n".join(found)
        if truncated:
            output += f"\n[Showing first {cap} files]"
        return ToolResult(
            tool_call_id=tool_call_id, name="find_files", content=output, is_error=False
        )

    def _bash(self, tool_call_id: str, args: dict[str, Any]) -> ToolResult:
        command = args.get("command")
        timeout_sec = args.get("timeout_sec", 60)
        if not isinstance(command, str) or not command:
            return self._error(
                tool_call_id, "bash", "Missing or invalid 'command' (non-empty string required)."
            )
        if not _is_int(timeout_sec) or timeout_sec < 1:
            return self._error(tool_call_id, "bash", "'timeout_sec' must be a positive integer.")

        decision = self.approval_handler(
            ApprovalRequest(
                tool_name="bash",
                summary="Run bash command",
                command=command,
                allow_session_option=False,
            )
        )
        if decision != "y":
            return self._error(tool_call_id, "bash", "User denied this action.")

        res = self.seatbelt.run(command, timeout_s=timeout_sec)
        parts: list[str] = []
        if res.stdout:
            parts.append(res.stdout.rstrip("\n"))
        if res.stderr:
            parts.append(f"[stderr]\n{res.stderr.rstrip(chr(10))}")
        combined = "\n".join(parts)

        status_line = f"Exit code: {res.exit_code}"
        if res.timed_out:
            status_line = f"[Command timed out after {timeout_sec}s (timed_out=True)]\n{status_line}"
        output = f"{status_line}\n{combined}" if combined else status_line

        return ToolResult(
            tool_call_id=tool_call_id,
            name="bash",
            content=output,
            is_error=res.timed_out,
        )
