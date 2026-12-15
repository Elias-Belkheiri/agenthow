"""OpenAI-compatible HTTPX client with key rotation and exponential backoff."""

from __future__ import annotations

import json
import random
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from swe_agent import debug_log
from swe_agent.llm.protocol import LLMResponse
from swe_agent.models import (
    ContextLengthExceededError,
    FatalProviderError,
    ProviderUnavailableError,
    RateLimitError,
    ToolCall,
)

_CONTEXT_LIMIT_MARKERS = (
    "maximum context length",
    "context_length_exceeded",
    "too many tokens",
)


@dataclass
class _KeyState:
    key: str
    cooldown_until: float = 0.0
    dead: bool = False


class KeyPool:
    """Manages a pool of API keys with per-key cooldowns and dead flags."""

    def __init__(self, api_keys: Sequence[str]) -> None:
        self._states: list[_KeyState] = [_KeyState(key=k) for k in api_keys if k]
        self._cursor: int = 0

    def acquire(self, now: float) -> tuple[str | None, float]:
        """Return an available key `(key, 0.0)` or `(None, wait_seconds)`.

        Raises:
            FatalProviderError: If no keys were configured or all keys are dead.
        """
        if not self._states:
            raise FatalProviderError("No API keys configured")

        n = len(self._states)
        min_wait: float | None = None

        for offset in range(n):
            idx = (self._cursor + offset) % n
            state = self._states[idx]
            if state.dead:
                continue
            if now >= state.cooldown_until:
                self._cursor = idx
                return state.key, 0.0
            wait = max(0.0, state.cooldown_until - now)
            if min_wait is None or wait < min_wait:
                min_wait = wait

        if min_wait is None:
            raise FatalProviderError("All API keys are dead")

        return None, min_wait

    def mark_cooldown(self, key: str, until: float) -> None:
        """Mark a key as rate-limited until the given monotonic timestamp."""
        for idx, state in enumerate(self._states):
            if state.key == key:
                if until > state.cooldown_until:
                    state.cooldown_until = until
                self._cursor = (idx + 1) % len(self._states)
                return

    def mark_dead(self, key: str) -> None:
        """Permanently disable an invalid/revoked key."""
        for idx, state in enumerate(self._states):
            if state.key == key:
                state.dead = True
                self._cursor = (idx + 1) % len(self._states)
                return


class OpenAICompatClient:
    """Synchronous OpenAI-compatible chat completions client over httpx."""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_keys: Sequence[str],
        *,
        max_retries: int = 4,
        base_backoff_sec: float = 1.0,
        max_backoff_sec: float = 30.0,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        rng: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._api_keys = tuple(k for k in api_keys if k)
        self._key_pool = KeyPool(self._api_keys)
        self._max_retries = max_retries
        self._base_backoff_sec = base_backoff_sec
        self._max_backoff_sec = max_backoff_sec
        self._sleep = sleep
        self._clock = clock
        self._rng = rng
        self._client = httpx.Client(transport=transport)

    @property
    def model(self) -> str:
        """Return the active model identifier."""
        return self._model

    @model.setter
    def model(self, value: str) -> None:
        """Update the active model identifier, rejecting empty values."""
        if not value.strip():
            raise ValueError("model must be non-empty")
        self._model = value.strip()

    def close(self) -> None:
        """Close the underlying HTTPX client."""
        self._client.close()

    def __enter__(self) -> OpenAICompatClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int | None = None,
        timeout_sec: float = 120.0,
    ) -> LLMResponse:
        """Execute a chat completion request with retries and key rotation."""
        start_time = self._clock()
        payload = self._build_payload(messages, tools=tools, max_tokens=max_tokens)
        url = f"{self._base_url}/chat/completions"
        retries = 0

        while True:
            key = self._acquire_key_with_wait()
            debug_log.emit(
                "LLM_REQ",
                f"POST {url} model={self._model} msgs={len(messages)} attempt={retries + 1}",
            )
            try:
                response = self._client.post(
                    url,
                    headers={"Authorization": f"Bearer {key}"},
                    json=payload,
                    timeout=timeout_sec,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if retries >= self._max_retries:
                    raise ProviderUnavailableError(
                        self._sanitize(f"Provider transport error: {exc}")
                    ) from exc
                self._sleep(self._backoff_delay(retries))
                retries += 1
                continue

            status = response.status_code
            if status == 200:
                latency_ms = max(0.0, (self._clock() - start_time) * 1000.0)
                parsed = self._parse_success(
                    response,
                    messages=messages,
                    latency_ms=latency_ms,
                    retries=retries,
                )
                tools_str = ", ".join(tc.name for tc in parsed.tool_calls) or "text-only"
                detail = debug_log.preview(parsed.content) if parsed.content else None
                debug_log.emit(
                    "LLM_RES",
                    f"200 OK ({latency_ms / 1000:.2f}s) finish={parsed.finish_reason} "
                    f"in={parsed.input_tokens} out={parsed.output_tokens} "
                    f"reason={parsed.reasoning_tokens} retries={retries} calls=[{tools_str}]",
                    detail=detail,
                )
                return parsed

            err_msg = self._extract_error_message(response)

            if status in (401, 403):
                sanitized_err = self._sanitize(f"HTTP {status}: {err_msg}")
                debug_log.emit("ERROR", sanitized_err)
                self._key_pool.mark_dead(key)
                try:
                    self._key_pool.acquire(self._clock())
                except FatalProviderError as exc:
                    raise FatalProviderError(f"{exc} ({sanitized_err})") from exc
                retries += 1
                continue

            if status == 429:
                retry_after = self._parse_retry_after(
                    response.headers.get("retry-after"),
                    attempt=retries,
                )
                debug_log.emit(
                    "LLM_WARN",
                    f"HTTP 429 rate-limit (retry_after={retry_after:.1f}s, attempt={retries + 1})",
                )
                self._key_pool.mark_cooldown(key, self._clock() + retry_after)
                if retries >= self._max_retries:
                    raise RateLimitError(
                        self._sanitize(f"Rate limit exceeded: {err_msg}"),
                        retry_after=retry_after,
                    )
                retries += 1
                continue

            if 400 <= status < 500:
                lower = err_msg.lower()
                if any(marker in lower for marker in _CONTEXT_LIMIT_MARKERS):
                    raise ContextLengthExceededError(self._sanitize(err_msg))
                raise FatalProviderError(
                    self._sanitize(f"HTTP {status}: {err_msg}")
                )

            if 500 <= status < 600:
                if retries >= self._max_retries:
                    raise ProviderUnavailableError(
                        self._sanitize(f"HTTP {status}: {err_msg}")
                    )
                delay = self._backoff_delay(retries)
                debug_log.emit("LLM_WARN", f"HTTP {status} transient error; retrying in {delay:.1f}s")
                self._sleep(delay)
                retries += 1
                continue

            raise FatalProviderError(
                self._sanitize(f"Unexpected HTTP {status}: {err_msg}")
            )

    def _acquire_key_with_wait(self) -> str:
        while True:
            key, wait_sec = self._key_pool.acquire(self._clock())
            if key is not None:
                return key
            if wait_sec > 0:
                self._sleep(wait_sec)

    def _build_payload(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None,
        max_tokens: int | None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "temperature": 0.0,
        }
        if tools is not None:
            payload["tools"] = tools
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        return payload

    def _backoff_delay(self, attempt: int) -> float:
        raw = min(self._max_backoff_sec, self._base_backoff_sec * (2**attempt))
        return max(0.0, self._rng(raw * 0.5, raw))

    def _parse_retry_after(self, header: str | None, *, attempt: int) -> float:
        if header is not None:
            try:
                return max(0.0, float(header.strip()))
            except ValueError:
                pass
        return self._backoff_delay(attempt)

    def _parse_success(
        self,
        response: httpx.Response,
        *,
        messages: list[dict[str, Any]],
        latency_ms: float,
        retries: int,
    ) -> LLMResponse:
        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderUnavailableError(
                self._sanitize(f"Invalid JSON in provider response: {exc}")
            ) from exc

        if not isinstance(data, dict):
            raise ProviderUnavailableError(
                "Malformed provider response: expected JSON object"
            )

        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderUnavailableError("Provider response missing choices")

        choice = choices[0]
        if not isinstance(choice, dict):
            raise ProviderUnavailableError(
                "Malformed provider response: choice is not an object"
            )

        message = choice.get("message")
        if not isinstance(message, dict):
            raise ProviderUnavailableError(
                "Malformed provider response: message is not an object"
            )

        raw_content = message.get("content")
        content = "" if raw_content is None else str(raw_content)

        raw_tool_calls = message.get("tool_calls")
        if raw_tool_calls is not None and not isinstance(raw_tool_calls, list):
            raise ProviderUnavailableError(
                "Malformed provider response: tool_calls is not a list"
            )

        tool_calls: list[ToolCall] = []
        for tc in raw_tool_calls or []:
            if not isinstance(tc, dict):
                raise ProviderUnavailableError(
                    "Malformed provider response: tool_call entry is not an object"
                )
            fn = tc.get("function")
            if fn is not None and not isinstance(fn, dict):
                raise ProviderUnavailableError(
                    "Malformed provider response: tool_call function is not an object"
                )
            fn_dict = fn or {}
            extra_content = tc.get("extra_content")
            tool_calls.append(
                ToolCall(
                    id=str(tc.get("id") or ""),
                    name=str(fn_dict.get("name") or ""),
                    arguments_json=str(fn_dict.get("arguments") or ""),
                    extra_content=extra_content if isinstance(extra_content, dict) else None,
                )
            )
        parsed_tool_calls = tuple(tool_calls)
        finish_reason = str(choice.get("finish_reason") or "stop")

        usage = data.get("usage")
        if isinstance(usage, dict):
            details = usage.get("completion_tokens_details")
            if details is not None and not isinstance(details, dict):
                raise ProviderUnavailableError(
                    "Malformed provider response: completion_tokens_details is not an object"
                )
            details_dict = details or {}
            try:
                input_tokens = int(usage.get("prompt_tokens") or 0)
                output_tokens = int(usage.get("completion_tokens") or 0)
                reasoning_tokens = int(
                    details_dict.get("reasoning_tokens")
                    or usage.get("reasoning_tokens")
                    or 0
                )
            except (TypeError, ValueError) as exc:
                raise ProviderUnavailableError(
                    self._sanitize(f"Malformed provider usage metrics: {exc}")
                ) from exc
            usage_estimated = False
        else:
            input_tokens = _estimate_tokens(json.dumps(messages))
            output_chars = len(content) + sum(
                len(tc.name) + len(tc.arguments_json) for tc in parsed_tool_calls
            )
            output_tokens = _estimate_tokens_from_len(output_chars)
            reasoning_tokens = 0
            usage_estimated = True

        return LLMResponse(
            content=content,
            tool_calls=parsed_tool_calls,
            finish_reason=finish_reason,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            reasoning_tokens=reasoning_tokens,
            usage_estimated=usage_estimated,
            latency_ms=latency_ms,
            retries=retries,
        )

    def _extract_error_message(self, response: httpx.Response) -> str:
        try:
            body = response.json()
        except ValueError:
            return response.text or f"HTTP {response.status_code}"
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict) and err.get("message"):
                return str(err["message"])
            if err:
                return str(err)
        return response.text or f"HTTP {response.status_code}"

    def _sanitize(self, message: str) -> str:
        sanitized = message
        for key in sorted(self._api_keys, key=len, reverse=True):
            if key:
                sanitized = sanitized.replace(key, "[REDACTED]")
        return sanitized


def _estimate_tokens(text: str) -> int:
    return _estimate_tokens_from_len(len(text))


def _estimate_tokens_from_len(char_count: int) -> int:
    if char_count <= 0:
        return 0
    return max(1, (char_count + 3) // 4)
