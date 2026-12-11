"""Protocol definitions for agent tool executors."""

from __future__ import annotations

from typing import Any, Protocol

from swe_agent.models import ToolResult


class ToolExecutor(Protocol):
    """Executes model-requested tool calls and exposes OpenAI function schemas."""

    def openai_schemas(self) -> list[dict[str, Any]]: ...

    def execute(self, tool_call_id: str, name: str, arguments: dict[str, Any]) -> ToolResult: ...
