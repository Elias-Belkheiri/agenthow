"""Tests for OpenAICompatClient, KeyPool, and LLMResponse."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from swe_agent.llm.openai_compat import KeyPool, OpenAICompatClient
from swe_agent.llm.protocol import LLMResponse
from swe_agent.models import (
    ContextLengthExceededError,
    FatalProviderError,
    ProviderUnavailableError,
    RateLimitError,
    ToolCall,
)


class FakeClock:
    """Deterministic monotonic clock and sleep pair for testing."""

    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _ok_payload(
    *,
    content: str | None = "done",
    tool_calls: list[dict[str, Any]] | None = None,
    finish_reason: str = "stop",
    usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    payload: dict[str, Any] = {
        "id": "chatcmpl-1",
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
    }
    if usage is not None:
        payload["usage"] = usage
    return payload


def test_normal_response_with_tool_calls_and_reasoning_tokens() -> None:
    clock = FakeClock()
    captured_requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("authorization"),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(
            200,
            json=_ok_payload(
                content=None,
                tool_calls=[
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"path": "foo.py"}',
                        },
                    }
                ],
                finish_reason="tool_calls",
                usage={
                    "prompt_tokens": 120,
                    "completion_tokens": 45,
                    "completion_tokens_details": {"reasoning_tokens": 18},
                },
            ),
        )

    client = OpenAICompatClient(
        base_url="https://api.example.com/v1/",
        model="gpt-test",
        api_keys=["sk-secret-1"],
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        clock=clock.clock,
    )
    try:
        tools = [{"type": "function", "function": {"name": "read_file"}}]
        resp = client.complete(
            [{"role": "user", "content": "hi"}],
            tools=tools,
            max_tokens=512,
            timeout_sec=30.0,
        )
    finally:
        client.close()

    assert isinstance(resp, LLMResponse)
    assert resp.content == ""
    assert resp.tool_calls == (
        ToolCall(id="call_1", name="read_file", arguments_json='{"path": "foo.py"}'),
    )
    assert resp.finish_reason == "tool_calls"
    assert resp.input_tokens == 120
    assert resp.output_tokens == 45
    assert resp.reasoning_tokens == 18
    assert resp.usage_estimated is False
    assert resp.retries == 0
    assert len(captured_requests) == 1
    assert captured_requests[0]["url"] == "https://api.example.com/v1/chat/completions"
    assert captured_requests[0]["auth"] == "Bearer sk-secret-1"
    assert captured_requests[0]["body"]["temperature"] == 0.0
    assert captured_requests[0]["body"]["max_tokens"] == 512
    assert captured_requests[0]["body"]["tools"] == tools


def test_429_with_two_keys_rotates_immediately_without_sleeping() -> None:
    clock = FakeClock()
    used_keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization", "")
        used_keys.append(auth)
        if len(used_keys) == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "3"},
                json={"error": {"message": "rate limited"}},
            )
        return httpx.Response(
            200,
            json=_ok_payload(
                content="ok",
                usage={"prompt_tokens": 10, "completion_tokens": 2},
            ),
        )

    client = OpenAICompatClient(
        base_url="https://api.example.com/v1",
        model="gpt-test",
        api_keys=["sk-key-1", "sk-key-2"],
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        clock=clock.clock,
    )
    try:
        resp = client.complete([{"role": "user", "content": "hello"}])
    finally:
        client.close()

    assert resp.content == "ok"
    assert resp.retries == 1
    assert clock.sleeps == []
    assert used_keys == ["Bearer sk-key-1", "Bearer sk-key-2"]


def test_429_when_all_keys_cooled_down_sleeps_retry_after_and_succeeds() -> None:
    clock = FakeClock()
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "3"},
                json={"error": {"message": "slow down"}},
            )
        return httpx.Response(
            200,
            json=_ok_payload(
                content="recovered",
                usage={"prompt_tokens": 5, "completion_tokens": 3},
            ),
        )

    client = OpenAICompatClient(
        base_url="https://api.example.com/v1",
        model="gpt-test",
        api_keys=["sk-only-key"],
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        clock=clock.clock,
    )
    try:
        resp = client.complete([{"role": "user", "content": "hello"}])
    finally:
        client.close()

    assert resp.content == "recovered"
    assert resp.retries == 1
    assert clock.sleeps == [3.0]


def test_503_twice_then_200_retries_with_exponential_backoff() -> None:
    clock = FakeClock()
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            return httpx.Response(503, json={"error": {"message": "unavailable"}})
        return httpx.Response(
            200,
            json=_ok_payload(
                content="finally",
                usage={"prompt_tokens": 8, "completion_tokens": 4},
            ),
        )

    client = OpenAICompatClient(
        base_url="https://api.example.com/v1",
        model="gpt-test",
        api_keys=["sk-key-1"],
        base_backoff_sec=1.0,
        max_backoff_sec=30.0,
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        clock=clock.clock,
        rng=lambda a, b: b,
    )
    try:
        resp = client.complete([{"role": "user", "content": "hello"}])
    finally:
        client.close()

    assert resp.content == "finally"
    assert resp.retries == 2
    assert clock.sleeps == [1.0, 2.0]


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda req: httpx.Response(503, json={"error": "down"}),
        lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("timed out", request=req)),
        lambda req: (_ for _ in ()).throw(httpx.ConnectError("conn refused", request=req)),
    ],
)
def test_transient_failures_exceeding_max_retries_raise_provider_unavailable(
    exc_factory: Any,
) -> None:
    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        return exc_factory(request)

    client = OpenAICompatClient(
        base_url="https://api.example.com/v1",
        model="gpt-test",
        api_keys=["sk-secret-abc"],
        max_retries=2,
        base_backoff_sec=0.5,
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        clock=clock.clock,
        rng=lambda a, b: b,
    )
    try:
        with pytest.raises(ProviderUnavailableError) as exc_info:
            client.complete([{"role": "user", "content": "hello"}])
    finally:
        client.close()

    assert len(clock.sleeps) == 2
    assert "sk-secret-abc" not in str(exc_info.value)


@pytest.mark.parametrize(
    "error_msg",
    [
        "This model's maximum context length is 8192 tokens.",
        "Error code: context_length_exceeded",
        "Request has too many tokens for this model.",
    ],
)
def test_400_context_length_raises_context_length_exceeded_without_retries(
    error_msg: str,
) -> None:
    clock = FakeClock()
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(400, json={"error": {"message": error_msg}})

    client = OpenAICompatClient(
        base_url="https://api.example.com/v1",
        model="gpt-test",
        api_keys=["sk-secret-1"],
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        clock=clock.clock,
    )
    try:
        with pytest.raises(ContextLengthExceededError):
            client.complete([{"role": "user", "content": "hello"}])
    finally:
        client.close()

    assert calls == 1
    assert clock.sleeps == []


def test_401_single_key_fails_fast_and_never_leaks_key() -> None:
    clock = FakeClock()
    secret = "sk-super-secret-single-key"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"error": {"message": f"Invalid API key: {secret}"}},
        )

    client = OpenAICompatClient(
        base_url="https://api.example.com/v1",
        model="gpt-test",
        api_keys=[secret],
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        clock=clock.clock,
    )
    try:
        with pytest.raises(FatalProviderError) as exc_info:
            client.complete([{"role": "user", "content": "hello"}])
    finally:
        client.close()

    assert secret not in str(exc_info.value)
    assert clock.sleeps == []


def test_401_multiple_keys_marks_dead_and_rotates_then_fails_if_all_dead() -> None:
    clock = FakeClock()
    seen_auths: list[str] = []

    def handler_one_good(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization", "")
        seen_auths.append(auth)
        if auth == "Bearer sk-bad-key":
            return httpx.Response(401, json={"error": {"message": "invalid key"}})
        return httpx.Response(
            200,
            json=_ok_payload(
                content="ok-from-key-2",
                usage={"prompt_tokens": 3, "completion_tokens": 2},
            ),
        )

    client = OpenAICompatClient(
        base_url="https://api.example.com/v1",
        model="gpt-test",
        api_keys=["sk-bad-key", "sk-good-key"],
        transport=httpx.MockTransport(handler_one_good),
        sleep=clock.sleep,
        clock=clock.clock,
    )
    try:
        resp = client.complete([{"role": "user", "content": "hello"}])
    finally:
        client.close()

    assert resp.content == "ok-from-key-2"
    assert seen_auths == ["Bearer sk-bad-key", "Bearer sk-good-key"]
    assert clock.sleeps == []

    def handler_all_bad(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "invalid key"}})

    client2 = OpenAICompatClient(
        base_url="https://api.example.com/v1",
        model="gpt-test",
        api_keys=["sk-bad-1", "sk-bad-2"],
        transport=httpx.MockTransport(handler_all_bad),
        sleep=clock.sleep,
        clock=clock.clock,
    )
    try:
        with pytest.raises(FatalProviderError) as exc_info:
            client2.complete([{"role": "user", "content": "hello"}])
    finally:
        client2.close()

    assert "sk-bad-1" not in str(exc_info.value)
    assert "sk-bad-2" not in str(exc_info.value)


def test_missing_usage_falls_back_to_char_estimate() -> None:
    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_ok_payload(content="hello world", usage=None),
        )

    client = OpenAICompatClient(
        base_url="https://api.example.com/v1",
        model="gpt-test",
        api_keys=["sk-key-1"],
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        clock=clock.clock,
    )
    try:
        resp = client.complete([{"role": "user", "content": "A" * 40}])
    finally:
        client.close()

    assert resp.usage_estimated is True
    assert resp.input_tokens > 0
    assert resp.output_tokens > 0


def test_key_pool_empty_raises_fatal_provider_error() -> None:
    pool = KeyPool([])
    with pytest.raises(FatalProviderError):
        pool.acquire(0.0)


def test_429_exhausting_max_retries_raises_rate_limit_error_without_leaking_key() -> None:
    clock = FakeClock()
    secret = "sk-rate-limit-secret"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": "2"},
            json={"error": {"message": f"rate limit for {secret}"}},
        )

    client = OpenAICompatClient(
        base_url="https://api.example.com/v1",
        model="gpt-test",
        api_keys=[secret],
        max_retries=1,
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        clock=clock.clock,
    )
    try:
        with pytest.raises(RateLimitError) as exc_info:
            client.complete([{"role": "user", "content": "hello"}])
    finally:
        client.close()

    assert secret not in str(exc_info.value)
    assert clock.sleeps == [2.0]


@pytest.mark.parametrize(
    "bad_payload",
    [
        [],
        {"choices": "not-a-list"},
        {"choices": ["not-a-dict"]},
        {"choices": [{"message": "not-a-dict"}]},
        {"choices": [{"message": {"content": "ok", "tool_calls": ["bad"]}}]},
        {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": "not-an-int"},
        },
        {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens_details": "bad"},
        },
    ],
)
def test_malformed_200_json_raises_provider_unavailable(bad_payload: Any) -> None:
    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=bad_payload)

    client = OpenAICompatClient(
        base_url="https://api.example.com/v1",
        model="gpt-test",
        api_keys=["sk-key-1"],
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        clock=clock.clock,
    )
    try:
        with pytest.raises(ProviderUnavailableError):
            client.complete([{"role": "user", "content": "hello"}])
    finally:
        client.close()


def test_sanitize_redacts_longer_keys_before_shorter_prefixes() -> None:
    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"message": "bad token sk-abcdef"}},
        )

    client = OpenAICompatClient(
        base_url="https://api.example.com/v1",
        model="gpt-test",
        api_keys=["sk-abc", "sk-abcdef"],
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        clock=clock.clock,
    )
    try:
        with pytest.raises(FatalProviderError) as exc_info:
            client.complete([{"role": "user", "content": "hello"}])
    finally:
        client.close()

    msg = str(exc_info.value)
    assert "sk-abc" not in msg
    assert "def" not in msg


def test_preserves_extra_content_thought_signature_on_tool_calls() -> None:
    from swe_agent.controller import _serialize_assistant_message

    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "bash", "arguments": '{"command":"ls"}'},
                                    "extra_content": {"google": {"thought_signature": "sig_123"}},
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    client = OpenAICompatClient(
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        model="gemini-3.5-flash",
        api_keys=["AIza-test"],
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        clock=clock.clock,
    )
    try:
        resp = client.complete([{"role": "user", "content": "hi"}])
    finally:
        client.close()

    assert resp.tool_calls[0].extra_content == {"google": {"thought_signature": "sig_123"}}
    serialized = _serialize_assistant_message(resp)
    assert serialized["tool_calls"][0]["extra_content"] == {
        "google": {"thought_signature": "sig_123"}
    }
