from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from swe_agent import cli
from swe_agent.runtime.seatbelt import SeatbeltUnavailableError


def test_parse_chat_args(tmp_path: Path) -> None:
    parser = cli._build_parser()
    args = parser.parse_args(
        [
            "chat",
            "--workspace",
            str(tmp_path),
            "--model",
            "gemini-3.5-flash",
            "--allow-network",
            "--max-steps-per-turn",
            "15",
            "--max-context-tokens",
            "32000",
        ]
    )
    assert args.command == "chat"
    assert args.workspace == tmp_path
    assert args.model == "gemini-3.5-flash"
    assert args.allow_network is True
    assert args.max_steps_per_turn == 15
    assert args.max_context_tokens == 32_000
    assert args.verbose is False


def test_parse_chat_defaults() -> None:
    parser = cli._build_parser()
    args = parser.parse_args(["chat"])
    assert args.command == "chat"
    assert args.workspace == Path.cwd()
    assert args.model is None
    assert args.base_url is None
    assert args.allow_network is False
    assert args.max_steps_per_turn == 20
    assert args.max_context_tokens == 32_000
    assert args.verbose is False


def test_chat_missing_api_key_exits_nonzero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_load_dotenv", lambda: None)
    for var in (
        "SWE_AGENT_API_KEYS",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "GROQ_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    rc = cli.main(["chat", "--workspace", str(tmp_path), "--model", "gemini-3.5-flash"])

    assert rc == 1
    captured = capsys.readouterr()
    assert "No API key found" in captured.err


def test_chat_dispatches_and_wires_components(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_load_dotenv", lambda: None)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-123")

    fake_seatbelt = MagicMock()
    fake_executor = MagicMock()
    fake_llm = MagicMock()
    fake_session = MagicMock()
    fake_session.run_repl.return_value = 0

    seatbelt_cls = MagicMock(return_value=fake_seatbelt)
    executor_cls = MagicMock(return_value=fake_executor)
    llm_cls = MagicMock(return_value=fake_llm)
    session_cls = MagicMock(return_value=fake_session)

    monkeypatch.setattr(cli, "SeatbeltRunner", seatbelt_cls)
    monkeypatch.setattr(cli, "LocalSeatbeltToolExecutor", executor_cls)
    monkeypatch.setattr(cli, "OpenAICompatClient", llm_cls)
    monkeypatch.setattr(cli, "ChatSession", session_cls)

    rc = cli.main(
        [
            "chat",
            "--workspace",
            str(tmp_path),
            "--model",
            "gemini-3.5-flash",
            "--allow-network",
            "--max-steps-per-turn",
            "15",
            "--max-context-tokens",
            "32000",
        ]
    )

    assert rc == 0
    seatbelt_cls.assert_called_once_with(tmp_path.resolve(), allow_network=True)
    executor_cls.assert_called_once()
    assert executor_cls.call_args.args[0] == tmp_path.resolve()
    assert executor_cls.call_args.args[1] is fake_seatbelt
    llm_cls.assert_called_once()
    assert llm_cls.call_args.args[1] == "gemini-3.5-flash"
    assert llm_cls.call_args.args[2] == ["test-key-123"]
    session_cls.assert_called_once()
    assert session_cls.call_args.args[0] is fake_llm
    assert session_cls.call_args.args[1] is fake_executor
    assert session_cls.call_args.args[2] == tmp_path.resolve()
    assert session_cls.call_args.kwargs["max_steps_per_turn"] == 15
    fake_session.run_repl.assert_called_once_with()
    fake_llm.close.assert_called_once_with()


def test_chat_handles_seatbelt_unavailable_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_load_dotenv", lambda: None)
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    monkeypatch.setattr(
        cli,
        "SeatbeltRunner",
        MagicMock(side_effect=SeatbeltUnavailableError("sandbox-exec missing")),
    )

    rc = cli.main(["chat", "--workspace", str(tmp_path), "--model", "gpt-4o"])

    assert rc == 1
    captured = capsys.readouterr()
    assert "sandbox-exec missing" in captured.err
