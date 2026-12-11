"""Protocol and response data types for LLM clients."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from swe_agent.models import ToolCall


@dataclass(frozen=True)
class LLMResponse:
    """Normalized response returned by an LLM client."""

    content: str
    tool_calls: tuple[ToolCall, ...] = ()
    finish_reason: str = "stop"
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    usage_estimated: bool = False
    latency_ms: float = 0.0
    retries: int = 0


class LLMClient(Protocol):
    """Protocol implemented by synchronous LLM provider clients."""

    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int | None = None,
        timeout_sec: float = 120.0,
    ) -> LLMResponse:
        """Execute a chat completion request and return a normalized response."""
        ...
