"""System and user prompt builders for the SWE-bench coding agent."""

from __future__ import annotations

from swe_agent.models import TaskSpec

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
