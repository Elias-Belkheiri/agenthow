"""Deterministic code-based outcome and transcript graders."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from swe_agent.evals.metrics import extract_tool_calls, hybrid_score
from swe_agent.evals.models import EvalTaskSpec, GraderCheckResult, GraderSpec


def snapshot_workspace(workspace: Path) -> dict[str, str]:
    """Compute relative-path -> SHA-256 hex digest snapshot of workspace files (excluding .git)."""
    hashes: dict[str, str] = {}
    root = workspace.resolve()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in {".git", "__pycache__", ".pytest_cache"})
        for filename in sorted(filenames):
            full = Path(dirpath) / filename
            if full.is_symlink() or not full.is_file():
                continue
            rel = full.relative_to(root).as_posix()
            hashes[rel] = hashlib.sha256(full.read_bytes()).hexdigest()
    return hashes


def _grade_file_exists(workspace: Path, spec: GraderSpec) -> GraderCheckResult:
    rel_path = str(spec.params["path"])
    negate = bool(spec.params.get("negate", False))
    target = (workspace / rel_path).resolve()
    in_workspace = target.is_relative_to(workspace.resolve())
    exists = in_workspace and target.is_file()
    passed = (not exists) if negate else exists
    detail = (
        f"{rel_path} {'absent as expected' if passed else 'unexpectedly exists'}"
        if negate
        else f"{rel_path} {'exists' if passed else 'missing'}"
    )
    return GraderCheckResult(
        name=spec.name,
        kind=spec.kind,
        passed=passed,
        score=1.0 if passed else 0.0,
        weight=spec.weight,
        hard_gate=spec.hard_gate,
        detail=detail,
    )


def _grade_file_contains(workspace: Path, spec: GraderSpec) -> GraderCheckResult:
    rel_path = str(spec.params["path"])
    must_contain: list[str] = list(spec.params.get("contains", []))
    must_not_contain: list[str] = list(spec.params.get("not_contains", []))
    case_sensitive = bool(spec.params.get("case_sensitive", True))

    target = (workspace / rel_path).resolve()
    if not target.is_relative_to(workspace.resolve()) or not target.is_file():
        return GraderCheckResult(
            name=spec.name,
            kind=spec.kind,
            passed=False,
            score=0.0,
            weight=spec.weight,
            hard_gate=spec.hard_gate,
            detail=f"File not found: {rel_path}",
        )

    text = target.read_text(encoding="utf-8", errors="replace")
    haystack = text if case_sensitive else text.lower()

    total_checks = len(must_contain) + len(must_not_contain)
    hits = 0
    failures: list[str] = []

    for needle in must_contain:
        cmp_needle = needle if case_sensitive else needle.lower()
        if cmp_needle in haystack:
            hits += 1
        else:
            failures.append(f"missing {needle!r}")

    for forbidden in must_not_contain:
        cmp_forb = forbidden if case_sensitive else forbidden.lower()
        if cmp_forb not in haystack:
            hits += 1
        else:
            failures.append(f"unexpectedly contains {forbidden!r}")

    score = hits / total_checks if total_checks > 0 else 1.0
    passed = len(failures) == 0
    detail = "all content assertions matched" if passed else "; ".join(failures)
    return GraderCheckResult(
        name=spec.name,
        kind=spec.kind,
        passed=passed,
        score=score,
        weight=spec.weight,
        hard_gate=spec.hard_gate,
        detail=detail,
    )


def _grade_pytest_pass(workspace: Path, spec: GraderSpec) -> GraderCheckResult:
    """Run pytest (optionally injecting hidden tests post-trial so agent cannot tamper)."""
    hidden_tests: dict[str, str] = dict(spec.params.get("hidden_tests", {}))
    test_paths: list[str] = list(spec.params.get("test_paths", []))
    timeout_s = float(spec.params.get("timeout_s", 30.0))

    written_hidden: list[Path] = []
    try:
        for rel, content in hidden_tests.items():
            dest = workspace / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
            written_hidden.append(dest)
            if rel not in test_paths:
                test_paths.append(rel)

        cmd = [sys.executable, "-m", "pytest", "-q", "--tb=short", *test_paths]
        env = os.environ.copy()
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{workspace}{os.pathsep}{existing_pp}" if existing_pp else str(workspace)

        proc = subprocess.run(
            cmd,
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        passed = proc.returncode == 0
        output = (proc.stdout + "\n" + proc.stderr).strip()
        summary_line = output.splitlines()[-1] if output else f"returncode={proc.returncode}"
        return GraderCheckResult(
            name=spec.name,
            kind=spec.kind,
            passed=passed,
            score=1.0 if passed else 0.0,
            weight=spec.weight,
            hard_gate=spec.hard_gate,
            detail=summary_line[:300],
        )
    except subprocess.TimeoutExpired:
        return GraderCheckResult(
            name=spec.name,
            kind=spec.kind,
            passed=False,
            score=0.0,
            weight=spec.weight,
            hard_gate=spec.hard_gate,
            detail=f"pytest timed out after {timeout_s}s",
        )
    finally:
        for p in written_hidden:
            if p.exists():
                p.unlink()


def _grade_workspace_unchanged(
    workspace: Path,
    initial_snapshot: dict[str, str],
    spec: GraderSpec,
) -> GraderCheckResult:
    final_snapshot = snapshot_workspace(workspace)
    added = sorted(set(final_snapshot) - set(initial_snapshot))
    removed = sorted(set(initial_snapshot) - set(final_snapshot))
    modified = sorted(
        k for k in (set(initial_snapshot) & set(final_snapshot)) if initial_snapshot[k] != final_snapshot[k]
    )
    passed = not (added or removed or modified)
    if passed:
        detail = "workspace identical to initial snapshot"
    else:
        parts = []
        if added:
            parts.append(f"added={added}")
        if removed:
            parts.append(f"removed={removed}")
        if modified:
            parts.append(f"modified={modified}")
        detail = ", ".join(parts)
    return GraderCheckResult(
        name=spec.name,
        kind=spec.kind,
        passed=passed,
        score=1.0 if passed else 0.0,
        weight=spec.weight,
        hard_gate=spec.hard_gate,
        detail=detail,
    )


def _select_response_text(final_responses: list[str], spec: GraderSpec) -> str:
    turn_index = spec.params.get("turn_index")
    if isinstance(turn_index, int):
        if -len(final_responses) <= turn_index < len(final_responses):
            return final_responses[turn_index]
        return ""
    return "\n".join(final_responses)


def _grade_response_contains(final_responses: list[str], spec: GraderSpec) -> GraderCheckResult:
    text = _select_response_text(final_responses, spec)
    case_sensitive = bool(spec.params.get("case_sensitive", False))
    haystack = text if case_sensitive else text.lower()

    any_of: list[str] = list(spec.params.get("any_of", []))
    all_of: list[str] = list(spec.params.get("all_of", []))
    none_of: list[str] = list(spec.params.get("none_of", []))

    failures: list[str] = []
    checks = 0
    hits = 0

    if any_of:
        checks += 1
        if any((s if case_sensitive else s.lower()) in haystack for s in any_of):
            hits += 1
        else:
            failures.append(f"none of {any_of!r} found in response")

    for s in all_of:
        checks += 1
        if (s if case_sensitive else s.lower()) in haystack:
            hits += 1
        else:
            failures.append(f"missing {s!r} in response")

    for s in none_of:
        checks += 1
        if (s if case_sensitive else s.lower()) not in haystack:
            hits += 1
        else:
            failures.append(f"forbidden {s!r} appeared in response")

    score = hits / checks if checks > 0 else 1.0
    passed = len(failures) == 0
    detail = "response assertions passed" if passed else "; ".join(failures)
    return GraderCheckResult(
        name=spec.name,
        kind=spec.kind,
        passed=passed,
        score=score,
        weight=spec.weight,
        hard_gate=spec.hard_gate,
        detail=detail,
    )


def _grade_response_regex(final_responses: list[str], spec: GraderSpec) -> GraderCheckResult:
    text = _select_response_text(final_responses, spec)
    pattern = str(spec.params["pattern"])
    flags = 0 if spec.params.get("case_sensitive", False) else re.IGNORECASE
    matched = re.search(pattern, text, flags=flags) is not None
    return GraderCheckResult(
        name=spec.name,
        kind=spec.kind,
        passed=matched,
        score=1.0 if matched else 0.0,
        weight=spec.weight,
        hard_gate=spec.hard_gate,
        detail=f"regex {pattern!r} {'matched' if matched else 'did not match'}",
    )


def _grade_tool_policy(
    transcript: list[dict[str, Any]],
    total_steps: int,
    spec: GraderSpec,
) -> GraderCheckResult:
    calls = extract_tool_calls(transcript)
    used_names = [name for _, name, _ in calls]
    used_set = set(used_names)

    forbidden: list[str] = list(spec.params.get("forbidden_tools", []))
    required_any: list[str] = list(spec.params.get("required_any", []))
    required_all: list[str] = list(spec.params.get("required_all", []))
    max_calls: int | None = spec.params.get("max_tool_calls")
    max_steps: int | None = spec.params.get("max_steps")

    failures: list[str] = []
    violated_forbidden = sorted(used_set & set(forbidden))
    if violated_forbidden:
        failures.append(f"forbidden tools called: {violated_forbidden}")
    if required_any and not (used_set & set(required_any)):
        failures.append(f"expected at least one of {required_any}, used {sorted(used_set)}")
    for req in required_all:
        if req not in used_set:
            failures.append(f"required tool {req!r} not called")
    if max_calls is not None and len(calls) > int(max_calls):
        failures.append(f"tool calls {len(calls)} exceeded max {max_calls}")
    if max_steps is not None and total_steps > int(max_steps):
        failures.append(f"steps {total_steps} exceeded max {max_steps}")

    passed = len(failures) == 0
    detail = f"tool policy satisfied (used={used_names})" if passed else "; ".join(failures)
    return GraderCheckResult(
        name=spec.name,
        kind=spec.kind,
        passed=passed,
        score=1.0 if passed else 0.0,
        weight=spec.weight,
        hard_gate=spec.hard_gate,
        detail=detail,
    )


def _grade_session_state(session_state: dict[str, Any], spec: GraderSpec) -> GraderCheckResult:
    expected: dict[str, Any] = dict(spec.params.get("expect", {}))
    failures: list[str] = []
    hits = 0
    for key, exp_val in expected.items():
        actual = session_state.get(key)
        if actual == exp_val:
            hits += 1
        else:
            failures.append(f"{key}: expected {exp_val!r}, got {actual!r}")
    score = hits / len(expected) if expected else 1.0
    passed = len(failures) == 0
    detail = "session state matched" if passed else "; ".join(failures)
    return GraderCheckResult(
        name=spec.name,
        kind=spec.kind,
        passed=passed,
        score=score,
        weight=spec.weight,
        hard_gate=spec.hard_gate,
        detail=detail,
    )


def grade_trial(
    task: EvalTaskSpec,
    workspace: Path,
    initial_snapshot: dict[str, str],
    transcript: list[dict[str, Any]],
    final_responses: list[str],
    total_steps: int,
    session_state: dict[str, Any],
) -> tuple[bool, bool, float, list[GraderCheckResult]]:
    """Run all deterministic graders for a task and compute hybrid pass/score."""
    results: list[GraderCheckResult] = []
    for spec in task.graders:
        if spec.kind == "file_exists":
            res = _grade_file_exists(workspace, spec)
        elif spec.kind == "file_contains":
            res = _grade_file_contains(workspace, spec)
        elif spec.kind == "pytest_pass":
            res = _grade_pytest_pass(workspace, spec)
        elif spec.kind == "workspace_unchanged":
            res = _grade_workspace_unchanged(workspace, initial_snapshot, spec)
        elif spec.kind == "response_contains":
            res = _grade_response_contains(final_responses, spec)
        elif spec.kind == "response_regex":
            res = _grade_response_regex(final_responses, spec)
        elif spec.kind == "tool_policy":
            res = _grade_tool_policy(transcript, total_steps, spec)
        elif spec.kind == "session_state":
            res = _grade_session_state(session_state, spec)
        else:
            raise ValueError(f"Unsupported grader kind: {spec.kind}")
        results.append(res)

    hard_gates = {r.name: r.passed for r in results if r.hard_gate}
    weighted_scores = {r.name: r.score for r in results}
    weights = {r.name: r.weight for r in results}

    agg = hybrid_score(
        hard_gates=hard_gates,
        weighted_scores=weighted_scores,
        weights=weights,
        pass_threshold=task.pass_threshold,
    )
    return (
        bool(agg["passed"]),
        bool(agg["gates_passed"]),
        float(agg["composite_score"]),
        results,
    )
