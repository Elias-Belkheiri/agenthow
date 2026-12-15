"""Interactive terminal ChatSession loop, slash commands, and approval prompts."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from swe_agent.context import ContextManager, estimate_tokens
from swe_agent.controller import _EMERGENCY_KEEP_TURNS, _serialize_assistant_message
from swe_agent.llm.protocol import LLMClient, LLMResponse
from swe_agent.models import (
    BudgetConfig,
    ContextLengthExceededError,
    FatalProviderError,
    ProviderUnavailableError,
    RateLimitError,
    ToolCall,
    ToolResult,
)
from swe_agent.prompts import build_interactive_system_prompt
from swe_agent.tools.local_tools import (
    ApprovalDecision,
    ApprovalRequest,
    LocalSeatbeltToolExecutor,
    format_colored_diff,
)

_HELP_TEXT = """\
Available commands:
  /help             Show this help message
  /status           Show workspace, model, token usage, context %, and approval mode
  /diff             Show uncommitted git diff in the workspace
  /undo             Revert the last file edit or creation made by the agent
  /compact          Mask older tool outputs to free context space
  /model [name]     Show or switch the active model without clearing history
  /clear            Reset conversation history back to the system prompt
  /exit, /quit      Exit the interactive session"""


def terminal_approval_handler(
    req: ApprovalRequest,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> ApprovalDecision:
    """Render a diff preview or exact bash command box and prompt for approval."""
    output_fn(f"\n[approval] {req.summary}")
    if req.diff:
        output_fn(format_colored_diff(req.diff))
    if req.command is not None:
        border = "─" * 60
        output_fn(f"┌─ bash command {border}")
        for line in req.command.splitlines() or [""]:
            output_fn(f"│ {line}")
        output_fn(f"└{'─' * (len('─ bash command ') + 60)}")

    if req.allow_session_option:
        prompt = "Approve? [y=yes / n=no / a=allow all edits this session]: "
        valid: tuple[ApprovalDecision, ...] = ("y", "n", "a")
    else:
        prompt = "Approve? [y=yes / n=no]: "
        valid = ("y", "n")

    while True:
        try:
            raw = input_fn(prompt).strip().lower()
        except (EOFError, KeyboardInterrupt):
            return "n"
        if raw in valid:
            return raw  # type: ignore[return-value]
        output_fn(f"Please enter one of: {', '.join(valid)}")


class ChatSession:
    """Multi-turn interactive coding session backed by LocalSeatbeltToolExecutor."""

    def __init__(
        self,
        llm: LLMClient,
        executor: LocalSeatbeltToolExecutor,
        workspace_root: Path,
        *,
        budget: BudgetConfig | None = None,
        max_steps_per_turn: int = 20,
        output_fn: Callable[[str], None] = print,
        input_fn: Callable[[str], str] = input,
    ) -> None:
        self.llm = llm
        self.executor = executor
        self.workspace_root = workspace_root.resolve()
        self._budget = budget or BudgetConfig()
        self._max_steps_per_turn = max_steps_per_turn
        self._output = output_fn
        self._input = input_fn
        self._context_manager = ContextManager(self._budget)
        self._schemas = executor.openai_schemas()

        self.messages: list[dict[str, Any]] = [
            {"role": "system", "content": build_interactive_system_prompt(self.workspace_root)}
        ]
        self.total_input_tokens: int = 0
        self.total_output_tokens: int = 0
        self.total_turns: int = 0
        self.total_steps: int = 0

    def _model_name(self) -> str:
        return str(getattr(self.llm, "model", "unknown"))

    def handle_slash_command(self, line: str) -> tuple[bool, bool]:
        """Handle a slash command, returning ``(handled, should_exit)``."""
        stripped = line.strip()
        if not stripped.startswith("/"):
            return False, False

        parts = stripped.split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd == "/help":
            self._output(_HELP_TEXT)
            return True, False

        if cmd == "/status":
            ctx_tokens = estimate_tokens(self.messages)
            max_ctx = self._budget.max_context_tokens
            ctx_pct = (ctx_tokens / max_ctx) * 100.0 if max_ctx > 0 else 0.0
            approval_mode = (
                "auto-edits (bash prompts)" if self.executor.allow_edits_session else "prompt"
            )
            self._output(
                "\n".join(
                    [
                        f"Workspace: {self.workspace_root}",
                        f"Model: {self._model_name()}",
                        f"Turns: {self.total_turns} | Steps: {self.total_steps}",
                        f"Tokens (in/out): {self.total_input_tokens} / {self.total_output_tokens}",
                        f"Context: ~{ctx_tokens} / {max_ctx} ({ctx_pct:.1f}%)",
                        f"Approval mode: {approval_mode} | Undo depth: {self.executor.undo_depth}",
                    ]
                )
            )
            return True, False

        if cmd == "/diff":
            self._show_git_diff()
            return True, False

        if cmd == "/undo":
            self._output(self.executor.undo_last())
            return True, False

        if cmd == "/compact":
            before = estimate_tokens(self.messages)
            prepared, compacted = self._context_manager.prepare(self.messages, keep_turns=1)
            self.messages = prepared
            after = estimate_tokens(self.messages)
            saved = max(0, before - after)
            self._output(
                f"Compacted {compacted} tool output(s): ~{before} -> ~{after} tokens "
                f"(saved ~{saved} tokens)."
            )
            return True, False

        if cmd == "/model":
            if not arg:
                self._output(f"Current model: {self._model_name()}")
                return True, False
            try:
                setattr(self.llm, "model", arg)
            except (ValueError, AttributeError) as exc:
                self._output(f"Failed to switch model: {exc}")
                return True, False
            self._output(f"Switched model to: {self._model_name()}")
            return True, False

        if cmd == "/clear":
            self.messages = [
                {
                    "role": "system",
                    "content": build_interactive_system_prompt(self.workspace_root),
                }
            ]
            self._output("Cleared conversation history.")
            return True, False

        if cmd in ("/exit", "/quit"):
            self._output("Goodbye.")
            return True, True

        self._output(f"Unknown command: {cmd}. Type /help for available commands.")
        return True, False

    def _show_git_diff(self) -> None:
        try:
            proc = subprocess.run(
                ["git", "diff"],
                cwd=self.workspace_root,
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self._output(f"Failed to run git diff: {exc}")
            return

        if proc.returncode != 0:
            err = proc.stderr.strip() or f"git diff exited with {proc.returncode}"
            self._output(err)
            return

        diff_text = proc.stdout.strip()
        if not diff_text:
            self._output("No uncommitted changes.")
            return
        self._output(format_colored_diff(diff_text))

    def run_turn(self, user_input: str) -> str:
        """Execute a single user turn (possibly multiple tool steps) and return final text."""
        checkpoint = len(self.messages)
        self.messages.append({"role": "user", "content": user_input})

        try:
            for _ in range(self._max_steps_per_turn):
                resp = self._complete_with_recovery()
                self.total_steps += 1
                self.total_input_tokens += resp.input_tokens
                self.total_output_tokens += resp.output_tokens + resp.reasoning_tokens
                self.messages.append(_serialize_assistant_message(resp))

                if not resp.tool_calls:
                    self.total_turns += 1
                    return resp.content

                for tc in resp.tool_calls:
                    tr = self._execute_tool_call(tc)
                    self.messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tr.tool_call_id,
                            "content": tr.content,
                        }
                    )

            self.total_turns += 1
            msg = f"[max steps ({self._max_steps_per_turn}) reached for this turn]"
            self._output(msg)
            return msg

        except KeyboardInterrupt:
            del self.messages[checkpoint:]
            self._output("\n[interrupted] Turn aborted; conversation restored.")
            return ""
        except (
            ContextLengthExceededError,
            RateLimitError,
            ProviderUnavailableError,
            FatalProviderError,
        ) as exc:
            del self.messages[checkpoint:]
            self._output(f"[error] {exc}")
            return ""

    def _complete_with_recovery(self) -> LLMResponse:
        prepared, _compacted = self._context_manager.prepare(self.messages)
        try:
            return self.llm.complete(
                prepared,
                tools=self._schemas,
                max_tokens=self._budget.max_output_tokens,
            )
        except ContextLengthExceededError as first_exc:
            last_exc: ContextLengthExceededError = first_exc
            for keep_turns in _EMERGENCY_KEEP_TURNS:
                prepared, _compacted = self._context_manager.prepare(
                    self.messages, keep_turns=keep_turns
                )
                try:
                    return self.llm.complete(
                        prepared,
                        tools=self._schemas,
                        max_tokens=self._budget.max_output_tokens,
                    )
                except ContextLengthExceededError as exc:
                    last_exc = exc
            raise last_exc

    def _execute_tool_call(self, tc: ToolCall) -> ToolResult:
        try:
            parsed = json.loads(tc.arguments_json)
        except json.JSONDecodeError as exc:
            return ToolResult(
                tool_call_id=tc.id,
                name=tc.name,
                content=f"Invalid JSON arguments for {tc.name}: {exc}",
                is_error=True,
            )
        if not isinstance(parsed, dict):
            return ToolResult(
                tool_call_id=tc.id,
                name=tc.name,
                content=f"Invalid JSON arguments for {tc.name}: expected a JSON object.",
                is_error=True,
            )
        return self.executor.execute(tc.id, tc.name, parsed)

    def run_repl(self) -> int:
        """Run the interactive terminal read-eval-print loop."""
        try:
            import readline  # noqa: F401
        except ImportError:
            pass

        net_status = "allowed" if self.executor.seatbelt.allow_network else "blocked"
        self._output(
            "\n".join(
                [
                    f"swe-agent chat | workspace: {self.workspace_root}",
                    f"model: {self._model_name()} | seatbelt: enabled (network {net_status})",
                    "Type /help for commands, Ctrl-D or /exit to quit.",
                ]
            )
        )

        while True:
            try:
                line = self._input("you> ")
            except EOFError:
                self._output("")
                break
            except KeyboardInterrupt:
                self._output("")
                continue

            stripped = line.strip()
            if not stripped:
                continue

            handled, should_exit = self.handle_slash_command(stripped)
            if handled:
                if should_exit:
                    break
                continue

            reply = self.run_turn(stripped)
            if reply:
                self._output(f"\n{reply}\n")

        return 0
