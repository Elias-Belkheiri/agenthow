"""System and user prompt builders for the SWE-bench and interactive coding agents."""

from __future__ import annotations

import subprocess
from pathlib import Path

from swe_agent.models import TaskSpec

_IGNORED_WORKSPACE_ENTRIES = frozenset({".git", ".venv", "__pycache__", "node_modules"})
_MAX_TOP_LEVEL_ENTRIES = 30

SYSTEM_PROMPT = """\
You are an expert software engineer resolving a bug or feature request in a repository inside `/testbed`.

Workflow:
1. Explore & reproduce first: use `bash` and `read_file` to inspect the repository layout, locate relevant code/tests, and reproduce the failure.
2. Locate the root cause and the exact tests that cover it.
3. Make minimal, surgical edits using `edit_file` (use `write_file` only when creating new files).
4. Verify your fix: run the relevant test suite with `bash` and inspect `git diff` before calling `finish(summary)`.
- Once you understand the root cause, make a minimal edit and run the existing module tests rather than exhaustively exploring unrelated files.

Environment notes:
- Each `bash` call is stateless: it starts in `/testbed` with the `testbed` conda environment active.
- Large `bash` outputs and file reads are truncated; read targeted line ranges when needed.
- Do not guess or fabricate test results. Call `finish` only after verifying your changes.
"""


def build_user_prompt(task: TaskSpec) -> str:
    """Format a TaskSpec into the initial user prompt for the agent."""
    parts = [
        f"Repository: {task.repo}",
        f"Instance ID: {task.instance_id}",
        "",
        "Problem Statement:",
        task.problem_statement.strip(),
    ]
    if task.hints_text.strip():
        parts.extend(["", "Hints:", task.hints_text.strip()])
    return "\n".join(parts)


INTERACTIVE_SYSTEM_PROMPT = """\
You are an expert software engineer working interactively with the user on a local project.

Tools: `read_file`, `grep_search`, `find_files`, `edit_file`, `write_file`, `bash`.

Workflow (be concise and minimize tool calls):
1. Locate & Read: Use `Top-level entries` below first. Only call `find_files`/`grep_search` if the target path is unknown. Batch independent `read_file` calls together.
2. Edit: Apply surgical changes with `edit_file` (or `write_file` for new files). Trust successful tool responses—never call `read_file` or `find_files` again just to confirm an edit/write.
3. Verify once: Run existing tests or a single `python3 -c` assertion via `bash` if verification adds value. Never create/delete temporary test files, and never run the same test command twice.
4. Answer: There is no `finish` tool; respond in plain text as soon as the task is complete (or immediately with 0 tool calls for general questions).
- If the user denies a tool call, do not retry it—report the denial or continue without that action.
- Never guess or fabricate file contents, command outputs, or test results.
"""


def _run_git_info(workspace_root: Path, args: list[str]) -> str:
    """Run a short-timeout read-only git command, returning stripped stdout or empty string."""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=workspace_root,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def build_workspace_context(workspace_root: Path) -> str:
    """Build a concise snapshot of the workspace layout and git status."""
    lines = [f"Workspace root: {workspace_root}"]

    try:
        entries = sorted(
            (
                entry
                for entry in workspace_root.iterdir()
                if entry.name not in _IGNORED_WORKSPACE_ENTRIES
            ),
            key=lambda p: (not p.is_dir(), p.name.lower()),
        )
    except OSError:
        entries = []

    if entries:
        shown = entries[:_MAX_TOP_LEVEL_ENTRIES]
        formatted = [f"{entry.name}/" if entry.is_dir() else entry.name for entry in shown]
        if len(entries) > _MAX_TOP_LEVEL_ENTRIES:
            formatted.append(f"... (+{len(entries) - _MAX_TOP_LEVEL_ENTRIES} more)")
        lines.append("Top-level entries: " + ", ".join(formatted))

    if (workspace_root / ".git").exists():
        branch = _run_git_info(workspace_root, ["rev-parse", "--abbrev-ref", "HEAD"])
        if branch:
            lines.append(f"Git branch: {branch}")
        status = _run_git_info(workspace_root, ["status", "--short"])
        if status:
            status_lines = status.splitlines()[:20]
            lines.append("Git status:\n" + "\n".join(status_lines))
        else:
            lines.append("Git status: clean")

    return "\n".join(lines)


def build_interactive_system_prompt(workspace_root: Path) -> str:
    """Combine the interactive system prompt with the current workspace snapshot."""
    context = build_workspace_context(workspace_root)
    return f"{INTERACTIVE_SYSTEM_PROMPT.rstrip()}\n\n{context}\n"
