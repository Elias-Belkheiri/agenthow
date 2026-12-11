"""Container-backed tool executor and 5 core coding agent tools."""

from __future__ import annotations

import json
import shlex
from typing import Any

from swe_agent.models import BudgetConfig, ToolResult
from swe_agent.runtime.protocol import ContainerSession

_MAX_READ_BYTES = 16 * 1024

_BASH_ENV = {
    "PAGER": "cat",
    "GIT_PAGER": "cat",
    "CI": "true",
}

_READ_FILE_SCRIPT = """\
import json, os, sys

req = json.loads(sys.stdin.read())
path = req["path"]
start_line = req["start_line"]
end_line = req["end_line"]
max_bytes = req["max_bytes"]

if not os.path.isfile(path):
    sys.stderr.write("File not found: {0}\\n".format(path))
    sys.exit(1)

with open(path, "r", encoding="utf-8", errors="replace") as f:
    lines = f.read().splitlines()

total = len(lines)
if total == 0:
    sys.stdout.write("[File: {0} — empty file (0 lines)]\\n".format(path))
    sys.exit(0)

if start_line > total:
    sys.stderr.write(
        "start_line {0} exceeds file length ({1} lines) in {2}\\n".format(
            start_line, total, path
        )
    )
    sys.exit(1)

selected = lines[start_line - 1 : end_line]
out_lines = []
used_bytes = 0
for idx, line in enumerate(selected):
    lineno = start_line + idx
    formatted = "{0}: {1}".format(lineno, line)
    line_bytes = len(formatted.encode("utf-8")) + 1
    if out_lines and used_bytes + line_bytes > max_bytes:
        break
    if not out_lines and line_bytes > max_bytes:
        raw = formatted.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
        formatted = raw + "... [line truncated]"
        out_lines.append(formatted)
        break
    out_lines.append(formatted)
    used_bytes += line_bytes

shown_start = start_line
shown_end = start_line + len(out_lines) - 1
if shown_end < total:
    header = "[File: {0} — showing lines {1}-{2} of {3} total; use start_line={4} to read more]".format(
        path, shown_start, shown_end, total, shown_end + 1
    )
else:
    header = "[File: {0} — showing lines {1}-{2} of {3} total]".format(
        path, shown_start, shown_end, total
    )

sys.stdout.write(header + "\\n" + "\\n".join(out_lines) + "\\n")
"""

_EDIT_FILE_SCRIPT = """\
import ast, json, os, sys

req = json.loads(sys.stdin.read())
path = req["path"]
old_str = req["old_str"]
new_str = req["new_str"]

if not os.path.isfile(path):
    sys.stderr.write("File not found: {0}\\n".format(path))
    sys.exit(1)

with open(path, "r", encoding="utf-8", errors="replace") as f:
    content = f.read()

count = content.count(old_str)
if count == 0:
    sys.stderr.write("old_str not found in {0}\\n".format(path))
    sys.exit(1)
if count > 1:
    sys.stderr.write(
        "old_str matched {0} times in {1}; must match exactly once\\n".format(
            count, path
        )
    )
    sys.exit(1)

updated = content.replace(old_str, new_str, 1)
with open(path, "w", encoding="utf-8") as f:
    f.write(updated)

msg = "Edited {0}.".format(path)
if path.endswith(".py"):
    try:
        ast.parse(updated, filename=path)
    except SyntaxError as exc:
        msg += "\\nWARNING: SyntaxError in {0} at line {1}: {2}".format(
            path, exc.lineno, exc.msg
        )

sys.stdout.write(msg + "\\n")
"""

_WRITE_FILE_SCRIPT = """\
import json, os, sys

req = json.loads(sys.stdin.read())
path = req["path"]
content = req["content"]
overwrite = req["overwrite"]

if os.path.exists(path):
    if os.path.isdir(path):
        sys.stderr.write("Path is a directory: {0}\\n".format(path))
        sys.exit(1)
    if not overwrite:
        sys.stderr.write(
            "File already exists: {0} (pass overwrite=True to replace)\\n".format(path)
        )
        sys.exit(1)

parent = os.path.dirname(path)
if parent:
    os.makedirs(parent, exist_ok=True)

with open(path, "w", encoding="utf-8") as f:
    f.write(content)

sys.stdout.write(
    "Wrote {0} bytes to {1}.\\n".format(len(content.encode("utf-8")), path)
)
"""


def truncate_head_tail(text: str, max_bytes: int, head_ratio: float = 0.25) -> str:
    """Truncate text to at most max_bytes keeping head_ratio at the start and the rest at the end."""
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text
    if max_bytes <= 0:
        return ""

    placeholder = f"\n... [omitted {len(raw)} bytes] ...\n".encode("utf-8")
    if max_bytes <= len(placeholder):
        return raw[:max_bytes].decode("utf-8", errors="ignore")

    usable = max_bytes - len(placeholder)
    head_bytes = int(usable * head_ratio)
    tail_bytes = usable - head_bytes

    head_str = raw[:head_bytes].decode("utf-8", errors="ignore")
    tail_str = raw[-tail_bytes:].decode("utf-8", errors="ignore") if tail_bytes > 0 else ""
    omitted = len(raw) - len(head_str.encode("utf-8")) - len(tail_str.encode("utf-8"))
    marker = f"\n... [omitted {omitted} bytes] ...\n"
    return f"{head_str}{marker}{tail_str}"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class ContainerToolExecutor:
    """Executes the 5 core coding tools inside a ContainerSession."""

    def __init__(
        self,
        session: ContainerSession,
        budget: BudgetConfig | None = None,
    ) -> None:
        self._session = session
        self._budget = budget or BudgetConfig()

    def openai_schemas(self) -> list[dict[str, Any]]:
        """Return OpenAI function-calling tool schemas for all 5 tools."""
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
                                "description": "Path to the file to read.",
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
                    "name": "bash",
                    "description": (
                        "Execute a bash command inside the repository container with "
                        "the testbed environment activated."
                    ),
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
            {
                "type": "function",
                "function": {
                    "name": "finish",
                    "description": "Signal that the task is complete and provide a summary.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "summary": {
                                "type": "string",
                                "description": "Concise summary of the changes and verification.",
                            },
                        },
                        "required": ["summary"],
                    },
                },
            },
        ]

    def execute(self, tool_call_id: str, name: str, arguments: dict[str, Any]) -> ToolResult:
        """Validate arguments and dispatch a tool call."""
        if not isinstance(arguments, dict):
            return ToolResult(
                tool_call_id=tool_call_id,
                name=name,
                content="Invalid arguments: expected a JSON object.",
                is_error=True,
            )

        handlers = {
            "read_file": self._read_file,
            "edit_file": self._edit_file,
            "write_file": self._write_file,
            "bash": self._bash,
            "finish": self._finish,
        }
        handler = handlers.get(name)
        if handler is None:
            return ToolResult(
                tool_call_id=tool_call_id,
                name=name,
                content=f"Unknown tool: {name}",
                is_error=True,
            )
        return handler(tool_call_id, arguments)

    def export_patch(self) -> str:
        """Return the current git diff in the container ignoring file mode changes."""
        res = self._session.exec(["git", "-c", "core.fileMode=false", "diff"])
        return res.stdout

    def _error(self, tool_call_id: str, name: str, message: str) -> ToolResult:
        return ToolResult(
            tool_call_id=tool_call_id,
            name=name,
            content=message,
            is_error=True,
        )

    def _run_python_helper(
        self,
        tool_call_id: str,
        name: str,
        script: str,
        payload: dict[str, Any],
    ) -> ToolResult:
        res = self._session.exec(
            ["python3", "-c", script],
            stdin=json.dumps(payload).encode("utf-8"),
        )
        if res.exit_code != 0:
            err_msg = (res.stderr or res.stdout).strip() or f"{name} failed (exit {res.exit_code})"
            return self._error(tool_call_id, name, err_msg)
        return ToolResult(
            tool_call_id=tool_call_id,
            name=name,
            content=res.stdout.rstrip("\n"),
            is_error=False,
        )

    def _read_file(self, tool_call_id: str, args: dict[str, Any]) -> ToolResult:
        path = args.get("path")
        if not isinstance(path, str) or not path:
            return self._error(tool_call_id, "read_file", "Missing or invalid 'path' (non-empty string required).")

        start_line = args.get("start_line", 1)
        if not _is_int(start_line):
            return self._error(tool_call_id, "read_file", "'start_line' and 'end_line' must be integers.")
        if start_line < 1:
            return self._error(tool_call_id, "read_file", f"Invalid line range: start_line={start_line}.")

        raw_end = args.get("end_line")
        end_line = start_line + self._budget.max_read_lines - 1 if raw_end is None else raw_end
        if not _is_int(end_line):
            return self._error(tool_call_id, "read_file", "'start_line' and 'end_line' must be integers.")
        if end_line < start_line:
            return self._error(
                tool_call_id,
                "read_file",
                f"Invalid line range: start_line={start_line}, end_line={end_line}.",
            )

        clamped_end = min(end_line, start_line + self._budget.max_read_lines - 1)
        return self._run_python_helper(
            tool_call_id,
            "read_file",
            _READ_FILE_SCRIPT,
            {
                "path": path,
                "start_line": start_line,
                "end_line": clamped_end,
                "max_bytes": _MAX_READ_BYTES,
            },
        )

    def _edit_file(self, tool_call_id: str, args: dict[str, Any]) -> ToolResult:
        path = args.get("path")
        old_str = args.get("old_str")
        new_str = args.get("new_str")
        if not isinstance(path, str) or not path:
            return self._error(tool_call_id, "edit_file", "Missing or invalid 'path' (non-empty string required).")
        if not isinstance(old_str, str) or not old_str:
            return self._error(tool_call_id, "edit_file", "Missing or empty 'old_str' (non-empty string required).")
        if not isinstance(new_str, str):
            return self._error(tool_call_id, "edit_file", "Missing or invalid 'new_str' (string required).")

        return self._run_python_helper(
            tool_call_id,
            "edit_file",
            _EDIT_FILE_SCRIPT,
            {"path": path, "old_str": old_str, "new_str": new_str},
        )

    def _write_file(self, tool_call_id: str, args: dict[str, Any]) -> ToolResult:
        path = args.get("path")
        content = args.get("content")
        overwrite = args.get("overwrite", False)
        if not isinstance(path, str) or not path:
            return self._error(tool_call_id, "write_file", "Missing or invalid 'path' (non-empty string required).")
        if not isinstance(content, str):
            return self._error(tool_call_id, "write_file", "Missing or invalid 'content' (string required).")
        if not isinstance(overwrite, bool):
            return self._error(tool_call_id, "write_file", "'overwrite' must be a boolean.")

        return self._run_python_helper(
            tool_call_id,
            "write_file",
            _WRITE_FILE_SCRIPT,
            {"path": path, "content": content, "overwrite": overwrite},
        )

    def _bash(self, tool_call_id: str, args: dict[str, Any]) -> ToolResult:
        command = args.get("command")
        timeout_sec = args.get("timeout_sec", 60)
        if not isinstance(command, str) or not command:
            return self._error(tool_call_id, "bash", "Missing or invalid 'command' (non-empty string required).")
        if not _is_int(timeout_sec) or timeout_sec < 1:
            return self._error(tool_call_id, "bash", "'timeout_sec' must be a positive integer.")

        wrapped_cmd = (
            "source /opt/miniconda3/bin/activate testbed >/dev/null 2>&1 || true; "
            "if command -v timeout >/dev/null 2>&1; then "
            f"timeout -k 5 {timeout_sec} bash -c {shlex.quote(command)}; "
            "else "
            f"bash -c {shlex.quote(command)}; "
            "fi"
        )
        res = self._session.exec(
            ["bash", "-lc", wrapped_cmd],
            timeout_sec=float(timeout_sec) + 5.0,
            env=dict(_BASH_ENV),
        )

        parts: list[str] = []
        if res.stdout:
            parts.append(res.stdout.rstrip("\n"))
        if res.stderr:
            parts.append(f"[stderr]\n{res.stderr.rstrip(chr(10))}")
        combined = "\n".join(parts)
        truncated = truncate_head_tail(
            combined,
            self._budget.bash_output_max_bytes,
            head_ratio=0.25,
        )

        timed_out = res.timed_out or res.exit_code == 124
        status_line = f"Exit code: {res.exit_code}"
        if timed_out:
            status_line = f"[Command timed out after {timeout_sec}s (timed_out=True)]\n{status_line}"
        output = f"{status_line}\n{truncated}" if truncated else status_line

        return ToolResult(
            tool_call_id=tool_call_id,
            name="bash",
            content=output,
            is_error=timed_out,
        )

    def _finish(self, tool_call_id: str, args: dict[str, Any]) -> ToolResult:
        summary = args.get("summary")
        if not isinstance(summary, str) or not summary:
            return self._error(tool_call_id, "finish", "Missing or invalid 'summary' (non-empty string required).")

        return ToolResult(
            tool_call_id=tool_call_id,
            name="finish",
            content=summary,
            is_error=False,
            finished=True,
            finish_summary=summary,
        )
