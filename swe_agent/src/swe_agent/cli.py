"""Command-line interface for swe-agent."""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

from pydantic import ValidationError

from swe_agent import debug_log
from swe_agent.benchmark import (
    BenchmarkConfig,
    render_benchmark_report,
    summarize_multi_trial_model_run,
)
from swe_agent.chat import ChatSession, terminal_approval_handler
from swe_agent.controller import TaskController
from swe_agent.dataset import load_tasks
from swe_agent.evals import (
    DummyLLMClient,
    EvalHarness,
    OracleLLMClient,
    get_eval_tasks,
)
from swe_agent.evals.models import SuiteType
from swe_agent.evaluator import SweEvaluator
from swe_agent.llm.openai_compat import OpenAICompatClient
from swe_agent.models import BudgetConfig, StepRecord, SweAgentError, TaskSpec
from swe_agent.runner import (
    BatchRunner,
    TaskStatus,
    read_manifest,
    validate_safe_id,
    write_text_atomic,
)
from swe_agent.runtime.docker_runtime import DockerRuntime
from swe_agent.runtime.seatbelt import SeatbeltRunner, SeatbeltUnavailableError
from swe_agent.tools.local_tools import LocalSeatbeltToolExecutor

_DEFAULT_BASE_URL = "https://api.openai.com/v1"
_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
_DEFAULT_MAX_STEPS = 30
_DEFAULT_MAX_CONTEXT_TOKENS = 64_000
_DEFAULT_CHAT_MODEL = "gemini-3.5-flash"
_DEFAULT_CHAT_MAX_CONTEXT_TOKENS = 32_000
_DEFAULT_CHAT_MAX_STEPS_PER_TURN = 20


def _load_dotenv() -> None:
    """Load key=value pairs from .env in CWD or parent directory without overriding env."""
    cwd = Path.cwd()
    for candidate in (cwd / ".env", cwd.parent / ".env"):
        if not candidate.is_file():
            continue
        for raw_line in candidate.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            if key.startswith("export "):
                key = key[7:].strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            if key:
                os.environ.setdefault(key, val)
        break


def _resolve_api_keys(base_url: str = "") -> list[str]:
    """Read API keys from SWE_AGENT_API_KEYS or provider-matched fallback env vars."""
    raw = os.environ.get("SWE_AGENT_API_KEYS", "").strip()
    if raw:
        keys = [k.strip() for k in raw.split(",") if k.strip()]
        if keys:
            return keys

    lower_url = base_url.lower()
    if "generativelanguage.googleapis.com" in lower_url:
        preferred = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
    elif "groq.com" in lower_url:
        preferred = ("GROQ_API_KEY",)
    elif "openrouter.ai" in lower_url:
        preferred = ("OPENROUTER_API_KEY",)
    else:
        preferred = (
            "OPENAI_API_KEY",
            "OPENROUTER_API_KEY",
            "GROQ_API_KEY",
            "GEMINI_API_KEY",
            "GOOGLE_API_KEY",
        )

    for env_var in preferred:
        val = os.environ.get(env_var, "").strip()
        if val:
            return [val]
    return []


def _parse_instances(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    items = [item.strip() for item in raw.split(",") if item.strip()]
    return items or None


def _default_run_id() -> str:
    return datetime.now(timezone.utc).strftime("run-%Y%m%d-%H%M%S")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="swe-agent")
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_p = subparsers.add_parser("run", help="Run or resume a SWE-bench batch")
    run_p.add_argument("--model", default=None, help="Model name")
    run_p.add_argument(
        "--base-url",
        default=None,
        help=f"OpenAI-compatible API base URL (default: {_DEFAULT_BASE_URL})",
    )
    run_p.add_argument("--instances", default=None, help="Comma-separated instance IDs")
    run_p.add_argument("--repo", default=None, help="Filter tasks by repository")
    run_p.add_argument("--limit", type=int, default=None, help="Maximum tasks to run")
    run_p.add_argument("--run-id", default=None, help="Run identifier")
    run_p.add_argument(
        "--resume",
        nargs="?",
        const="__FLAG__",
        default=None,
        help="Resume an existing run (optionally pass run_id)",
    )
    run_p.add_argument("--runs-dir", type=Path, default=Path("runs"), help="Runs output directory")
    run_p.add_argument("--skip-eval", action="store_true", help="Skip evaluation after solving")
    run_p.add_argument(
        "--max-steps",
        type=int,
        default=None,
        help=f"Max steps per task (default: {_DEFAULT_MAX_STEPS})",
    )
    run_p.add_argument(
        "--max-context-tokens",
        type=int,
        default=None,
        help=f"Max context tokens per request (default: {_DEFAULT_MAX_CONTEXT_TOKENS})",
    )
    run_p.add_argument(
        "--verbose",
        action="store_true",
        help="Print color-coded lifecycle logs to stderr",
    )

    eval_p = subparsers.add_parser("eval", help="Re-evaluate saved patches for a run")
    eval_p.add_argument("--run-id", required=True, help="Run identifier")
    eval_p.add_argument("--instance", default=None, help="Optional single instance ID")
    eval_p.add_argument("--runs-dir", type=Path, default=Path("runs"), help="Runs output directory")
    eval_p.add_argument(
        "--verbose",
        action="store_true",
        help="Print color-coded lifecycle logs to stderr",
    )

    cleanup_p = subparsers.add_parser("cleanup", help="Remove lingering swe-agent containers")
    cleanup_p.add_argument("--run-id", default=None, help="Optional run ID filter")

    bench_p = subparsers.add_parser("benchmark", help="Run multi-model V.7 benchmark and generate report")
    bench_p.add_argument(
        "--config",
        type=Path,
        default=Path("benchmark_config.json"),
        help="Path to benchmark configuration JSON",
    )
    bench_p.add_argument("--runs-dir", type=Path, default=Path("runs"), help="Runs output directory")
    bench_p.add_argument(
        "--output",
        type=Path,
        default=Path("BENCHMARK_REPORT.md"),
        help="Output Markdown report path",
    )
    bench_p.add_argument(
        "--report-only",
        action="store_true",
        help="Only regenerate report from existing run artifacts without running models",
    )
    bench_p.add_argument(
        "--verbose",
        action="store_true",
        help="Print color-coded lifecycle logs to stderr",
    )

    chat_p = subparsers.add_parser(
        "chat",
        help="Start an interactive coding session on a local project",
    )
    chat_p.add_argument(
        "--workspace",
        type=Path,
        default=Path.cwd(),
        help="Workspace root directory (default: current directory)",
    )
    chat_p.add_argument(
        "--model",
        default=None,
        help=f"Model name (defaults to {_DEFAULT_CHAT_MODEL} when using Gemini)",
    )
    chat_p.add_argument(
        "--base-url",
        default=None,
        help=(
            f"OpenAI-compatible API base URL (default: {_DEFAULT_BASE_URL}, "
            "or Gemini when only GEMINI_API_KEY/GOOGLE_API_KEY is set)"
        ),
    )
    chat_p.add_argument(
        "--max-context-tokens",
        type=int,
        default=_DEFAULT_CHAT_MAX_CONTEXT_TOKENS,
        help=f"Max context tokens per request (default: {_DEFAULT_CHAT_MAX_CONTEXT_TOKENS})",
    )
    chat_p.add_argument(
        "--max-steps-per-turn",
        type=int,
        default=_DEFAULT_CHAT_MAX_STEPS_PER_TURN,
        help=f"Max tool steps per user turn (default: {_DEFAULT_CHAT_MAX_STEPS_PER_TURN})",
    )
    chat_p.add_argument(
        "--allow-network",
        action="store_true",
        help="Allow outbound network access inside Seatbelt-sandboxed bash commands",
    )
    chat_p.add_argument(
        "--verbose",
        action="store_true",
        help="Print color-coded lifecycle logs to stderr",
    )

    eval_suite_p = subparsers.add_parser(
        "eval-suite",
        help="Run or verify the local interactive agent evaluation suite",
    )
    eval_suite_p.add_argument(
        "--mode",
        choices=("verify", "oracle", "dummy", "live"),
        default="verify",
        help=(
            "Execution mode: verify (dummy 0%% + oracle 100%% pipeline), "
            "oracle, dummy, or live (default: verify)"
        ),
    )
    eval_suite_p.add_argument(
        "--suite",
        choices=("all", "regression", "capability"),
        default="all",
        help="Suite filter (default: all)",
    )
    eval_suite_p.add_argument(
        "--tasks",
        default=None,
        help="Comma-separated eval task IDs to run",
    )
    eval_suite_p.add_argument(
        "--trials",
        type=int,
        default=1,
        help="Number of independent trials per task for pass@k / pass^k / Avg@k (default: 1)",
    )
    eval_suite_p.add_argument(
        "--workers",
        type=int,
        default=6,
        help="Number of parallel worker threads for trial execution (default: 6)",
    )
    eval_suite_p.add_argument(
        "--model",
        default=None,
        help=f"Model name for --mode live (defaults to {_DEFAULT_CHAT_MODEL} when using Gemini)",
    )
    eval_suite_p.add_argument(
        "--base-url",
        default=None,
        help="OpenAI-compatible API base URL for --mode live",
    )
    eval_suite_p.add_argument(
        "--run-id",
        default=None,
        help="Run identifier for saved artifacts under --output-dir",
    )
    eval_suite_p.add_argument(
        "--output-dir",
        type=Path,
        default=Path("eval_runs"),
        help="Directory for eval summaries, reports, and transcripts (default: eval_runs)",
    )
    eval_suite_p.add_argument(
        "--list",
        action="store_true",
        dest="list_tasks",
        help="List matching eval tasks and exit",
    )
    eval_suite_p.add_argument(
        "--verbose",
        action="store_true",
        help="Print color-coded lifecycle logs to stderr",
    )

    return parser


def _cmd_run(args: argparse.Namespace) -> int:
    _load_dotenv()

    resume = args.resume is not None
    run_id = args.run_id
    if isinstance(args.resume, str) and args.resume != "__FLAG__":
        run_id = args.resume
    if not run_id:
        if resume:
            print("Error: --resume requires --run-id or a run_id argument.", file=sys.stderr)
            return 1
        run_id = _default_run_id()

    validate_safe_id(run_id, "run_id")

    manifest_path = Path(args.runs_dir) / run_id / "manifest.json"
    existing_manifest = read_manifest(manifest_path) if resume and manifest_path.exists() else None

    model = args.model or (existing_manifest.model if existing_manifest else None)
    if not model:
        print("Error: --model is required.", file=sys.stderr)
        return 1

    base_url = args.base_url or (
        existing_manifest.base_url if existing_manifest else _DEFAULT_BASE_URL
    )
    api_keys = _resolve_api_keys(base_url)
    if not api_keys:
        print(
            "Error: No API key found. Set SWE_AGENT_API_KEYS, OPENAI_API_KEY, "
            "OPENROUTER_API_KEY, GROQ_API_KEY, or GEMINI_API_KEY.",
            file=sys.stderr,
        )
        return 1
    if existing_manifest is not None:
        budget_updates: dict[str, int] = {}
        if args.max_steps is not None:
            budget_updates["max_steps"] = args.max_steps
        if args.max_context_tokens is not None:
            budget_updates["max_context_tokens"] = args.max_context_tokens
        budget = existing_manifest.budget.model_copy(update=budget_updates)
    else:
        budget = BudgetConfig(
            max_steps=args.max_steps if args.max_steps is not None else _DEFAULT_MAX_STEPS,
            max_context_tokens=(
                args.max_context_tokens
                if args.max_context_tokens is not None
                else _DEFAULT_MAX_CONTEXT_TOKENS
            ),
        )

    instance_ids = _parse_instances(args.instances)
    if instance_ids:
        for iid in instance_ids:
            validate_safe_id(iid, "instance_id")

    tasks = load_tasks(
        instance_ids=instance_ids,
        repo=args.repo,
        limit=args.limit,
    )

    runtime = DockerRuntime()
    llm = OpenAICompatClient(base_url, model, api_keys)
    runner: BatchRunner | None = None
    try:
        controller = TaskController(
            llm,
            runtime,
            budget,
            cancelled=lambda: runner.is_cancelled if runner is not None else False,
        )
        evaluator = SweEvaluator(runtime)
        runner = BatchRunner(controller, evaluator, runtime, runs_dir=args.runs_dir)
        summary = runner.run(
            tasks,
            run_id=run_id,
            model=model,
            base_url=base_url,
            budget=budget,
            resume=resume,
            skip_eval=args.skip_eval,
        )
        print(summary.model_dump_json(indent=2))
    finally:
        llm.close()
    return 0


def _cmd_eval(args: argparse.Namespace) -> int:
    validate_safe_id(args.run_id, "run_id")
    if args.instance:
        validate_safe_id(args.instance, "instance_id")

    run_dir = Path(args.runs_dir) / args.run_id
    if not run_dir.exists():
        print(f"Error: Run directory not found: {run_dir}", file=sys.stderr)
        return 1

    if args.instance:
        instance_ids = [args.instance]
    else:
        manifest_path = run_dir / "manifest.json"
        if manifest_path.exists():
            instance_ids = list(read_manifest(manifest_path).tasks.keys())
        else:
            instance_ids = sorted(
                p.name for p in run_dir.iterdir() if p.is_dir() and (p / "patch.diff").exists()
            )

    if not instance_ids:
        print("No instances found to evaluate.", file=sys.stderr)
        return 1

    tasks_by_id: dict[str, TaskSpec] = {
        t.instance_id: t for t in load_tasks(instance_ids=instance_ids)
    }

    runtime = DockerRuntime()
    runtime.check_available()
    evaluator = SweEvaluator(runtime)

    for instance_id in instance_ids:
        validate_safe_id(instance_id, "instance_id")
        patch_path = run_dir / instance_id / "patch.diff"
        if not patch_path.exists():
            continue
        task = tasks_by_id.get(instance_id)
        if task is None:
            print(f"Warning: Task metadata not found for {instance_id}, skipping.", file=sys.stderr)
            continue
        patch = patch_path.read_text(encoding="utf-8")
        eval_result = evaluator.evaluate(task, patch, run_id=args.run_id)
        write_text_atomic(
            run_dir / instance_id / "eval.json",
            eval_result.model_dump_json(indent=2),
        )
    return 0


def _cmd_cleanup(args: argparse.Namespace) -> int:
    if args.run_id is not None:
        validate_safe_id(args.run_id, "run_id")
    runtime = DockerRuntime()
    removed = runtime.cleanup_by_run_id(args.run_id)
    for cid in removed:
        print(cid)
    return 0


def _cmd_benchmark(args: argparse.Namespace) -> int:
    _load_dotenv()
    config = BenchmarkConfig.model_validate_json(args.config.read_text(encoding="utf-8"))
    for iid in config.tasks:
        validate_safe_id(iid, "instance_id")

    enabled_models = [m for m in config.models if m.enabled]
    if not args.report_only:
        pending_models = []
        for entry in enabled_models:
            for run_id in entry.effective_trial_run_ids():
                validate_safe_id(run_id, "run_id")
                manifest_path = args.runs_dir / run_id / "manifest.json"
                if manifest_path.is_file():
                    manifest = read_manifest(manifest_path)
                    if all(
                        manifest.tasks.get(t) in (TaskStatus.DONE, TaskStatus.FAILED)
                        for t in config.tasks
                    ):
                        debug_log.emit("TASK", f"Skipping already-completed benchmark run: {run_id}")
                        continue
                pending_models.append((entry, run_id, manifest_path.is_file()))

        if pending_models:
            tasks = load_tasks(instance_ids=config.tasks)
            runtime = DockerRuntime()
            evaluator = SweEvaluator(runtime)
            for entry, run_id, has_manifest in pending_models:
                api_keys = _resolve_api_keys(entry.base_url)
                if not api_keys:
                    raise ValueError(
                        f"No API key found for model '{entry.id}' ({entry.base_url})."
                    )
                budget = BudgetConfig(
                    max_steps=entry.max_steps,
                    max_context_tokens=entry.max_context_tokens,
                )
                llm = OpenAICompatClient(entry.base_url, entry.model, api_keys)
                runner: BatchRunner | None = None
                try:
                    controller = TaskController(
                        llm,
                        runtime,
                        budget,
                        cancelled=lambda: runner.is_cancelled if runner is not None else False,
                    )
                    runner = BatchRunner(controller, evaluator, runtime, runs_dir=args.runs_dir)
                    runner.run(
                        tasks,
                        run_id=run_id,
                        model=entry.model,
                        base_url=entry.base_url,
                        budget=budget,
                        resume=has_manifest,
                    )
                finally:
                    llm.close()

    summaries = [summarize_multi_trial_model_run(m, config.tasks, args.runs_dir) for m in enabled_models]
    report = render_benchmark_report(config, summaries)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(args.output, report)
    print(f"Wrote {args.output} ({len(summaries)} model(s), {len(config.tasks)} task(s))")
    return 0


def _cmd_chat(args: argparse.Namespace) -> int:
    _load_dotenv()

    if args.base_url:
        base_url = args.base_url
    elif (
        not os.environ.get("SWE_AGENT_API_KEYS", "").strip()
        and not os.environ.get("OPENAI_API_KEY", "").strip()
        and (
            os.environ.get("GEMINI_API_KEY", "").strip()
            or os.environ.get("GOOGLE_API_KEY", "").strip()
        )
    ):
        base_url = _GEMINI_BASE_URL
    else:
        base_url = _DEFAULT_BASE_URL

    api_keys = _resolve_api_keys(base_url)
    if not api_keys:
        print(
            "Error: No API key found. Set SWE_AGENT_API_KEYS, OPENAI_API_KEY, "
            "OPENROUTER_API_KEY, GROQ_API_KEY, or GEMINI_API_KEY.",
            file=sys.stderr,
        )
        return 1

    model = args.model
    if not model:
        if "generativelanguage.googleapis.com" in base_url.lower():
            model = _DEFAULT_CHAT_MODEL
        else:
            print("Error: --model is required.", file=sys.stderr)
            return 1

    workspace = Path(args.workspace).resolve()
    budget = BudgetConfig(
        max_steps=args.max_steps_per_turn,
        max_context_tokens=args.max_context_tokens,
    )
    try:
        seatbelt = SeatbeltRunner(workspace, allow_network=args.allow_network)
    except SeatbeltUnavailableError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    executor = LocalSeatbeltToolExecutor(
        workspace,
        seatbelt,
        terminal_approval_handler,
        budget=budget,
    )
    llm = OpenAICompatClient(base_url, model, api_keys)
    try:
        session = ChatSession(
            llm,
            executor,
            workspace,
            budget=budget,
            max_steps_per_turn=args.max_steps_per_turn,
        )
        return session.run_repl()
    finally:
        llm.close()


def _cmd_eval_suite(args: argparse.Namespace) -> int:
    _load_dotenv()
    suite_filter: SuiteType | None = None if args.suite == "all" else args.suite
    task_ids = _parse_instances(args.tasks)
    tasks = get_eval_tasks(suite=suite_filter, task_ids=task_ids)

    if args.list_tasks:
        for t in tasks:
            print(f"{t.id}\t[{t.suite}]\t({t.category})\t{t.title}")
        return 0

    if args.trials < 1:
        print("Error: --trials must be >= 1.", file=sys.stderr)
        return 1
    if args.workers < 1:
        print("Error: --workers must be >= 1.", file=sys.stderr)
        return 1

    harness = EvalHarness()

    if args.mode == "verify":
        dummy_sum, oracle_sum, errors = harness.verify_suite(
            tasks, max_workers=args.workers, output_dir=args.output_dir
        )
        print(
            f"Dummy sanity check:  {dummy_sum.overall_avg_at_k * 100:.1f}% "
            f"(expected 0.0%, {dummy_sum.n_tasks} tasks)"
        )
        print(
            f"Oracle check:        {oracle_sum.overall_avg_at_k * 100:.1f}% "
            f"(expected 100.0%, {oracle_sum.n_tasks} tasks)"
        )
        if errors:
            for err in errors:
                print(f"FAIL: {err}", file=sys.stderr)
            return 1
        print(f"Verification passed. Artifacts written under {args.output_dir}/")
        return 0

    run_id = args.run_id or f"eval-{args.mode}-{_default_run_id()}"
    validate_safe_id(run_id, "run_id")

    if args.mode == "dummy":
        summary = harness.run_suite(
            tasks,
            lambda _t: DummyLLMClient(),
            run_id=run_id,
            mode="dummy",
            model="dummy-noop",
            k_trials=args.trials,
            max_workers=args.workers,
            suite_filter=args.suite,
            output_dir=args.output_dir,
        )
    elif args.mode == "oracle":
        summary = harness.run_suite(
            tasks,
            lambda t: OracleLLMClient(t.oracle),
            run_id=run_id,
            mode="oracle",
            model="oracle-reference",
            k_trials=args.trials,
            max_workers=args.workers,
            suite_filter=args.suite,
            output_dir=args.output_dir,
        )
    else:
        if args.base_url:
            base_url = args.base_url
        elif (
            not os.environ.get("SWE_AGENT_API_KEYS", "").strip()
            and not os.environ.get("OPENAI_API_KEY", "").strip()
            and (
                os.environ.get("GEMINI_API_KEY", "").strip()
                or os.environ.get("GOOGLE_API_KEY", "").strip()
            )
        ):
            base_url = _GEMINI_BASE_URL
        else:
            base_url = _DEFAULT_BASE_URL

        api_keys = _resolve_api_keys(base_url)
        if not api_keys:
            print(
                "Error: No API key found. Set SWE_AGENT_API_KEYS, OPENAI_API_KEY, "
                "OPENROUTER_API_KEY, GROQ_API_KEY, or GEMINI_API_KEY.",
                file=sys.stderr,
            )
            return 1

        model = args.model
        if not model:
            if "generativelanguage.googleapis.com" in base_url.lower():
                model = _DEFAULT_CHAT_MODEL
            else:
                print("Error: --model is required.", file=sys.stderr)
                return 1

        thread_local = threading.local()
        clients: list[OpenAICompatClient] = []
        clients_lock = threading.Lock()

        def _get_thread_client(_task: object) -> OpenAICompatClient:
            client = getattr(thread_local, "client", None)
            if client is None:
                client = OpenAICompatClient(base_url, model, api_keys)
                thread_local.client = client
                with clients_lock:
                    clients.append(client)
            return client

        try:
            summary = harness.run_suite(
                tasks,
                _get_thread_client,
                run_id=run_id,
                mode="live",
                model=model,
                base_url=base_url,
                k_trials=args.trials,
                max_workers=args.workers,
                suite_filter=args.suite,
                output_dir=args.output_dir,
            )
        finally:
            for client in clients:
                client.close()

    k = summary.k_trials
    print(
        f"Run '{summary.run_id}' ({summary.mode}, {summary.model}, {summary.n_tasks} tasks, k={k}): "
        f"Avg@{k}={summary.overall_avg_at_k * 100:.1f}% | "
        f"pass@1={summary.overall_pass_at_1 * 100:.1f}% | "
        f"pass@{k}={summary.overall_pass_at_k * 100:.1f}% | "
        f"pass^{k}={summary.overall_pass_hat_k * 100:.1f}%"
    )
    print(f"Report: {args.output_dir / summary.run_id / 'report.md'}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the swe-agent CLI."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    debug_log.set_enabled(bool(getattr(args, "verbose", False)))
    try:
        if args.command == "run":
            return _cmd_run(args)
        if args.command == "eval":
            return _cmd_eval(args)
        if args.command == "cleanup":
            return _cmd_cleanup(args)
        if args.command == "benchmark":
            return _cmd_benchmark(args)
        if args.command == "chat":
            return _cmd_chat(args)
        if args.command == "eval-suite":
            return _cmd_eval_suite(args)
    except (SweAgentError, ValueError, OSError, ValidationError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    parser.error(f"Unknown command: {args.command}")
    raise AssertionError("unreachable")


if __name__ == "__main__":
    raise SystemExit(main())
