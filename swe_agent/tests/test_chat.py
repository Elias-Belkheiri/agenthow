"""Tests for interactive ChatSession, slash commands, and terminal approval."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from swe_agent.chat import ChatSession, terminal_approval_handler
from swe_agent.llm.protocol import LLMResponse
from swe_agent.models import (
    BudgetConfig,
    ContextLengthExceededError,
    FatalProviderError,
    ProviderUnavailableError,
    RateLimitError,
    ToolCall,
)
from swe_agent.runtime.seatbelt import SeatbeltExecResult, SeatbeltRunner
from swe_agent.tools.local_tools import ApprovalRequest, LocalSeatbeltToolExecutor


class FakeLLMClient:
    """Deterministic scripted LLM client for testing ChatSession."""

    def __init__(
        self,
        responses: list[LLMResponse | Exception],
        *,
        model: str = "fake-model-v1",
    ) -> None:
        self._responses = list(responses)
        self._model = model
        self.calls: list[dict[str, Any]] = []

    @property
    def model(self) -> str:
        return self._model

    @model.setter
    def model(self, value: str) -> None:
        if not value.strip():
            raise ValueError("model must be non-empty")
        self._model = value.strip()

    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int | None = None,
        timeout_sec: float = 120.0,
    ) -> LLMResponse:
        self.calls.append(
            {
                "messages": list(messages),
                "tools": tools,
                "max_tokens": max_tokens,
                "model": self._model,
            }
        )
        if not self._responses:
            raise AssertionError("FakeLLMClient ran out of scripted responses")
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _make_executor(
    workspace: Path,
    *,
    approval_handler=None,
    budget: BudgetConfig | None = None,
) -> LocalSeatbeltToolExecutor:
    seatbelt = MagicMock(spec=SeatbeltRunner)
    seatbelt.allow_network = False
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


def _make_session(
    tmp_path: Path,
    responses: list[LLMResponse | Exception],
    *,
    approval_handler=None,
    budget: BudgetConfig | None = None,
    max_steps_per_turn: int = 20,
    inputs: list[str] | None = None,
) -> tuple[ChatSession, FakeLLMClient, LocalSeatbeltToolExecutor, list[str]]:
    llm = FakeLLMClient(responses)
    executor = _make_executor(tmp_path, approval_handler=approval_handler, budget=budget)
    outputs: list[str] = []
    input_iter = iter(inputs or [])

    def _input(prompt: str = "") -> str:
        outputs.append(prompt)
        try:
            return next(input_iter)
        except StopIteration as exc:
            raise EOFError from exc

    session = ChatSession(
        llm=llm,
        executor=executor,
        workspace_root=tmp_path,
        budget=budget,
        max_steps_per_turn=max_steps_per_turn,
        output_fn=outputs.append,
        input_fn=_input,
    )
    return session, llm, executor, outputs


def test_plain_text_reply_ends_turn_immediately(tmp_path: Path) -> None:
    session, llm, _executor, _outputs = _make_session(
        tmp_path,
        [LLMResponse(content="Hello! How can I help?", input_tokens=10, output_tokens=5)],
    )

    reply = session.run_turn("Hi there")

    assert reply == "Hello! How can I help?"
    assert len(llm.calls) == 1
    assert session.total_turns == 1
    assert session.total_steps == 1
    assert session.total_input_tokens == 10
    assert session.total_output_tokens == 5
    assert session.messages[-1] == {"role": "assistant", "content": "Hello! How can I help?"}


def test_multi_step_tool_turn_edits_file_and_preserves_extra_content(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("def greet():\n    return 'hi'\n", encoding="utf-8")

    tc_read = ToolCall(
        id="call_1",
        name="read_file",
        arguments_json=json.dumps({"path": "app.py"}),
        extra_content={"google": {"thought_signature": "sig_abc_123"}},
    )
    tc_edit = ToolCall(
        id="call_2",
        name="edit_file",
        arguments_json=json.dumps(
            {
                "path": "app.py",
                "old_str": "return 'hi'",
                "new_str": "return 'hello'",
            }
        ),
    )

    session, llm, executor, _outputs = _make_session(
        tmp_path,
        [
            LLMResponse(content="", tool_calls=(tc_read,), input_tokens=20, output_tokens=10),
            LLMResponse(content="", tool_calls=(tc_edit,), input_tokens=30, output_tokens=15),
            LLMResponse(content="Updated greeting to hello.", input_tokens=40, output_tokens=8),
        ],
    )

    reply = session.run_turn("Change greet to return hello")

    assert reply == "Updated greeting to hello."
    assert target.read_text(encoding="utf-8") == "def greet():\n    return 'hello'\n"
    assert executor.undo_depth == 1
    assert len(llm.calls) == 3

    assistant_msgs = [m for m in session.messages if m.get("role") == "assistant" and "tool_calls" in m]
    assert assistant_msgs[0]["tool_calls"][0]["extra_content"] == {
        "google": {"thought_signature": "sig_abc_123"}
    }


def test_user_denial_recovery(tmp_path: Path) -> None:
    target = tmp_path / "config.py"
    target.write_text("DEBUG = False\n", encoding="utf-8")

    tc_edit = ToolCall(
        id="call_deny",
        name="edit_file",
        arguments_json=json.dumps(
            {"path": "config.py", "old_str": "DEBUG = False", "new_str": "DEBUG = True"}
        ),
    )

    session, llm, _executor, _outputs = _make_session(
        tmp_path,
        [
            LLMResponse(content="", tool_calls=(tc_edit,)),
            LLMResponse(content="Understood, I left config.py unchanged."),
        ],
        approval_handler=lambda _req: "n",
    )

    reply = session.run_turn("Enable debug mode")

    assert reply == "Understood, I left config.py unchanged."
    assert target.read_text(encoding="utf-8") == "DEBUG = False\n"
    assert len(llm.calls) == 2
    tool_msgs = [m for m in session.messages if m.get("role") == "tool"]
    assert len(tool_msgs) == 1
    assert "denied" in tool_msgs[0]["content"].lower()


def test_malformed_tool_json_self_corrects(tmp_path: Path) -> None:
    target = tmp_path / "note.txt"
    target.write_text("important note\n", encoding="utf-8")

    tc_bad = ToolCall(
        id="call_bad",
        name="read_file",
        arguments_json="{bad json",
    )
    tc_good = ToolCall(
        id="call_good",
        name="read_file",
        arguments_json=json.dumps({"path": "note.txt"}),
    )

    session, llm, _executor, _outputs = _make_session(
        tmp_path,
        [
            LLMResponse(content="", tool_calls=(tc_bad,)),
            LLMResponse(content="", tool_calls=(tc_good,)),
            LLMResponse(content="The note says: important note."),
        ],
    )

    reply = session.run_turn("Read note.txt")

    assert reply == "The note says: important note."
    assert len(llm.calls) == 3
    tool_msgs = [m for m in session.messages if m.get("role") == "tool"]
    assert "Invalid JSON arguments" in tool_msgs[0]["content"]
    assert "important note" in tool_msgs[1]["content"]


def test_context_length_exceeded_shrinks_keep_turns_and_retries(tmp_path: Path) -> None:
    session, llm, _executor, _outputs = _make_session(
        tmp_path,
        [
            ContextLengthExceededError("too long 1"),
            ContextLengthExceededError("too long 2"),
            LLMResponse(content="Recovered after compaction!"),
        ],
    )

    reply = session.run_turn("Summarize")

    assert reply == "Recovered after compaction!"
    # Initial attempt + keep_turns=6 + keep_turns=3 -> succeeds on keep_turns=3
    assert len(llm.calls) == 3


@pytest.mark.parametrize(
    "exc",
    [
        RateLimitError("rate limited"),
        ProviderUnavailableError("service down"),
        FatalProviderError("invalid api key"),
    ],
)
def test_provider_errors_caught_gracefully_without_losing_prior_messages(
    tmp_path: Path, exc: Exception
) -> None:
    session, _llm, _executor, outputs = _make_session(
        tmp_path,
        [
            LLMResponse(content="First turn ok."),
            exc,
        ],
    )

    assert session.run_turn("First") == "First turn ok."
    msg_count_before = len(session.messages)

    result = session.run_turn("Second")

    assert result == ""
    assert len(session.messages) == msg_count_before
    combined_out = "\n".join(outputs)
    assert str(exc) in combined_out


def test_slash_help_and_status_and_exit(tmp_path: Path) -> None:
    session, _llm, _executor, outputs = _make_session(tmp_path, [])

    handled, should_exit = session.handle_slash_command("/help")
    assert (handled, should_exit) == (True, False)
    help_text = "\n".join(outputs)
    for cmd in ("/help", "/status", "/diff", "/undo", "/compact", "/model", "/clear", "/exit", "/quit"):
        assert cmd in help_text

    outputs.clear()
    handled, should_exit = session.handle_slash_command("/status")
    assert (handled, should_exit) == (True, False)
    status_text = "\n".join(outputs)
    assert str(tmp_path.resolve()) in status_text
    assert "fake-model-v1" in status_text
    assert "%" in status_text
    assert "prompt" in status_text.lower() or "approval" in status_text.lower()

    assert session.handle_slash_command("/exit") == (True, True)
    assert session.handle_slash_command("/quit") == (True, True)
    assert session.handle_slash_command("not a command") == (False, False)


def test_slash_undo_reverts_last_edit(tmp_path: Path) -> None:
    target = tmp_path / "file.txt"
    target.write_text("before\n", encoding="utf-8")

    tc_edit = ToolCall(
        id="call_edit",
        name="edit_file",
        arguments_json=json.dumps({"path": "file.txt", "old_str": "before", "new_str": "after"}),
    )
    session, _llm, _executor, outputs = _make_session(
        tmp_path,
        [
            LLMResponse(content="", tool_calls=(tc_edit,)),
            LLMResponse(content="Done."),
        ],
    )

    session.run_turn("Edit file.txt")
    assert target.read_text(encoding="utf-8") == "after\n"

    outputs.clear()
    handled, should_exit = session.handle_slash_command("/undo")
    assert (handled, should_exit) == (True, False)
    assert target.read_text(encoding="utf-8") == "before\n"
    assert "Reverted" in "\n".join(outputs)


def test_slash_compact_masks_older_tool_outputs(tmp_path: Path) -> None:
    big_file = tmp_path / "big.txt"
    big_file.write_text("x" * 2000 + "\n", encoding="utf-8")

    tc_read = ToolCall(
        id="call_big",
        name="read_file",
        arguments_json=json.dumps({"path": "big.txt"}),
    )
    session, _llm, _executor, outputs = _make_session(
        tmp_path,
        [
            LLMResponse(content="", tool_calls=(tc_read,)),
            LLMResponse(content="Read the big file."),
            LLMResponse(content="Second turn reply."),
        ],
    )

    session.run_turn("Read big.txt")
    session.run_turn("Thanks")

    outputs.clear()
    handled, should_exit = session.handle_slash_command("/compact")
    assert (handled, should_exit) == (True, False)
    compact_out = "\n".join(outputs)
    assert "saved" in compact_out.lower() or "compacted" in compact_out.lower()
    tool_msgs = [m for m in session.messages if m.get("role") == "tool"]
    assert "[omitted older tool output:" in tool_msgs[0]["content"]


def test_slash_model_and_clear(tmp_path: Path) -> None:
    session, llm, _executor, outputs = _make_session(
        tmp_path,
        [LLMResponse(content="Hi!")],
    )
    session.run_turn("Hello")
    history_len = len(session.messages)
    assert history_len > 1

    outputs.clear()
    handled, should_exit = session.handle_slash_command("/model gpt-5.2-codex")
    assert (handled, should_exit) == (True, False)
    assert llm.model == "gpt-5.2-codex"
    assert len(session.messages) == history_len

    handled, should_exit = session.handle_slash_command("/clear")
    assert (handled, should_exit) == (True, False)
    assert len(session.messages) == 1
    assert session.messages[0]["role"] == "system"


def test_run_repl_handles_commands_turns_and_eof(tmp_path: Path) -> None:
    session, _llm, _executor, outputs = _make_session(
        tmp_path,
        [LLMResponse(content="All good!")],
        inputs=["/help", "How are you?", "/exit"],
    )

    exit_code = session.run_repl()

    assert exit_code == 0
    combined = "\n".join(outputs)
    assert "All good!" in combined
    assert "/status" in combined


def test_keyboard_interrupt_during_turn_keeps_messages_consistent(tmp_path: Path) -> None:
    tc_read = ToolCall(
        id="call_int",
        name="read_file",
        arguments_json=json.dumps({"path": "missing.txt"}),
    )
    session, _llm, _executor, outputs = _make_session(
        tmp_path,
        [
            LLMResponse(content="", tool_calls=(tc_read,)),
            KeyboardInterrupt(),
        ],
    )

    reply = session.run_turn("Read missing.txt")

    assert reply == ""
    assert any("interrupt" in o.lower() for o in outputs)
    # Every assistant message with tool_calls must have matching tool responses
    for idx, msg in enumerate(session.messages):
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            next_msg = session.messages[idx + 1] if idx + 1 < len(session.messages) else None
            assert next_msg is not None and next_msg.get("role") == "tool"


def test_terminal_approval_handler_diff_and_bash() -> None:
    outputs: list[str] = []
    answers = iter(["invalid", "a"])

    decision = terminal_approval_handler(
        ApprovalRequest(
            tool_name="edit_file",
            summary="edit_file app.py",
            diff="--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+new\n",
            allow_session_option=True,
        ),
        input_fn=lambda _p="": next(answers),
        output_fn=outputs.append,
    )
    assert decision == "a"
    assert any("app.py" in line for line in outputs)

    outputs.clear()
    bash_decision = terminal_approval_handler(
        ApprovalRequest(
            tool_name="bash",
            summary="bash: pytest -q",
            command="pytest -q",
            allow_session_option=False,
        ),
        input_fn=lambda _p="": "n",
        output_fn=outputs.append,
    )
    assert bash_decision == "n"
    assert any("pytest -q" in line for line in outputs)
