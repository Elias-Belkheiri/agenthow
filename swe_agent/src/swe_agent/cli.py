"""Command-line interface for swe-agent."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

from swe_agent.controller import TaskController
from swe_agent.dataset import load_tasks
from swe_agent.evaluator import SweEvaluator
from swe_agent.llm.openai_compat import OpenAICompatClient
from swe_agent.models import BudgetConfig, TaskSpec
from swe_agent.runner import BatchRunner, read_manifest
from swe_agent.runtime.docker_runtime import DockerRuntime


def _resolve_api_keys() -> list[str]:
    """Read API keys from SWE_AGENT_API_KEYS or fallback provider env vars."""
    raw = os.environ.get("SWE_AGENT_API_KEYS", "").strip()
    if raw:
        keys = [k.strip() for k in raw.split(",") if k.strip()]
        if keys:
            return keys
    for env_var in ("OPENAI_API_KEY", "OPENROUTER_API_KEY"):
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
        default="https://api.openai.com/v1",
        help="OpenAI-compatible API base URL",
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
    run_p.add_argument("--max-steps", type=int, default=30, help="Max steps per task")
    run_p.add_argument(
        "--max-context-tokens",
        type=int,
        default=64_000,
        help="Max context tokens per request",
    )

    eval_p = subparsers.add_parser("eval", help="Re-evaluate saved patches for a run")
    eval_p.add_argument("--run-id", required=True, help="Run identifier")
    eval_p.add_argument("--instance", default=None, help="Optional single instance ID")
    eval_p.add_argument("--runs-dir", type=Path, default=Path("runs"), help="Runs output directory")

    cleanup_p = subparsers.add_parser("cleanup", help="Remove lingering swe-agent containers")
    cleanup_p.add_argument("--run-id", default=None, help="Optional run ID filter")

    return parser


def _cmd_run(args: argparse.Namespace) -> int:
    api_keys = _resolve_api_keys()
    if not api_keys:
        print(
            "Error: No API key found. Set SWE_AGENT_API_KEYS, OPENAI_API_KEY, or OPENROUTER_API_KEY.",
            file=sys.stderr,
        )
        return 1

    resume = args.resume is not None
    run_id = args.run_id
    if isinstance(args.resume, str) and args.resume != "__FLAG__":
        run_id = args.resume
    if not run_id:
        if resume:
            print("Error: --resume requires --run-id or a run_id argument.", file=sys.stderr)
            return 1
        run_id = _default_run_id()

    model = args.model
    manifest_path = Path(args.runs_dir) / run_id / "manifest.json"
    if not model and resume and manifest_path.exists():
        model = read_manifest(manifest_path).model
    if not model:
        print("Error: --model is required.", file=sys.stderr)
        return 1

    instance_ids = _parse_instances(args.instances)
    tasks = load_tasks(
        instance_ids=instance_ids,
        repo=args.repo,
        limit=args.limit,
    )
    budget = BudgetConfig(
        max_steps=args.max_steps,
        max_context_tokens=args.max_context_tokens,
    )

    runtime = DockerRuntime()
    llm = OpenAICompatClient(args.base_url, model, api_keys)
    try:
        controller = TaskController(llm, runtime, budget)
        evaluator = SweEvaluator(runtime)
        runner = BatchRunner(controller, evaluator, runtime, runs_dir=args.runs_dir)
        summary = runner.run(
            tasks,
            run_id=run_id,
            model=model,
            base_url=args.base_url,
            budget=budget,
            resume=resume,
            skip_eval=args.skip_eval,
        )
        print(summary.model_dump_json(indent=2))
    finally:
        llm.close()
    return 0


def _cmd_eval(args: argparse.Namespace) -> int:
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
        patch_path = run_dir / instance_id / "patch.diff"
        if not patch_path.exists():
            continue
        task = tasks_by_id.get(instance_id)
        if task is None:
            print(f"Warning: Task metadata not found for {instance_id}, skipping.", file=sys.stderr)
            continue
        patch = patch_path.read_text(encoding="utf-8")
        eval_result = evaluator.evaluate(task, patch, run_id=args.run_id)
        (run_dir / instance_id / "eval.json").write_text(
            eval_result.model_dump_json(indent=2),
            encoding="utf-8",
        )
    return 0


def _cmd_cleanup(args: argparse.Namespace) -> int:
    runtime = DockerRuntime()
    removed = runtime.cleanup_by_run_id(args.run_id)
    for cid in removed:
        print(cid)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the swe-agent CLI."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "run":
        return _cmd_run(args)
    if args.command == "eval":
        return _cmd_eval(args)
    if args.command == "cleanup":
        return _cmd_cleanup(args)
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
