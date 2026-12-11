"""Standalone fresh-container evaluator for SWE-bench patches."""

from __future__ import annotations

import re
import shlex
import time
from collections.abc import Callable

from swe_agent import debug_log
from swe_agent.models import ContainerError, EvalResult, TaskSpec
from swe_agent.runtime.protocol import ContainerRuntime, ContainerSession

_DIFF_GIT_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_PYTEST_PREFIX_RE = re.compile(r"^(PASSED|FAILED|ERROR)\s+(\S+)")
_PYTEST_SUFFIX_RE = re.compile(r"^(\S+::\S+)\s+(PASSED|FAILED|ERROR)(?:\s+\[.*\])?$")
_SYMPY_LINE_RE = re.compile(r"^([A-Za-z0-9_.\[\]-]+)\s+(ok|F|E)\s*$")
_DJANGO_LINE_RE = re.compile(r"^([^\s]+\s+\([^)]+\))\s+\.\.\.\s+(ok|FAIL|ERROR)\b")
_DJANGO_CLASS_RE = re.compile(r"\(([^)]+)\)\s*$")


def extract_patch_files(patch: str) -> list[str]:
    """Extract unique file paths touched by a unified git diff."""
    files: list[str] = []
    seen: set[str] = set()
    for line in patch.splitlines():
        match = _DIFF_GIT_RE.match(line)
        if not match:
            continue
        a_path, b_path = match.group(1), match.group(2)
        path = b_path if b_path != "/dev/null" else a_path
        if path not in seen:
            seen.add(path)
            files.append(path)
    return files


def _django_targets(task: TaskSpec, test_files: list[str]) -> list[str]:
    """Convert Django test file paths or test names into runtests.py module targets."""
    targets: list[str] = []
    seen: set[str] = set()
    for path in test_files:
        cleaned = path.removeprefix("tests/").removesuffix(".py")
        if cleaned.endswith("/__init__"):
            cleaned = cleaned.removesuffix("/__init__")
        module = cleaned.replace("/", ".")
        if module and module not in seen:
            seen.add(module)
            targets.append(module)

    if targets:
        return targets

    for test_name in [*task.fail_to_pass, *task.pass_to_pass]:
        match = _DJANGO_CLASS_RE.search(test_name)
        if match:
            target = match.group(1)
            if target not in seen:
                seen.add(target)
                targets.append(target)
    return targets


def build_test_command(task: TaskSpec) -> tuple[str, str]:
    """Build (runner_kind, shell_command) for a SWE-bench task."""
    test_files = extract_patch_files(task.test_patch)

    if task.repo == "sympy/sympy":
        targets = test_files or [*task.fail_to_pass, *task.pass_to_pass]
        quoted = " ".join(shlex.quote(t) for t in targets)
        cmd = (
            f"PYTHONWARNINGS='ignore::UserWarning,ignore::SyntaxWarning' "
            f"bin/test -C --verbose {quoted}".strip()
        )
        return ("sympy", cmd)

    if task.repo == "django/django":
        targets = _django_targets(task, test_files)
        quoted = " ".join(shlex.quote(t) for t in targets)
        cmd = (
            "./tests/runtests.py --verbosity 2 --settings=test_sqlite --parallel 1"
            + (f" {quoted}" if quoted else "")
        )
        return ("django", cmd)

    targets = test_files or [*task.fail_to_pass, *task.pass_to_pass]
    quoted = " ".join(shlex.quote(t) for t in targets)
    cmd = "pytest -rA" + (f" {quoted}" if quoted else "")
    return ("pytest", cmd)


def parse_pytest_log(output: str) -> dict[str, bool]:
    """Parse pytest -rA / verbose output into {test_id: passed}."""
    results: dict[str, bool] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        prefix_match = _PYTEST_PREFIX_RE.match(line)
        if prefix_match:
            status, test_id = prefix_match.group(1), prefix_match.group(2)
            results[test_id] = status == "PASSED"
            continue
        suffix_match = _PYTEST_SUFFIX_RE.match(line)
        if suffix_match:
            test_id, status = suffix_match.group(1), suffix_match.group(2)
            results[test_id] = status == "PASSED"
    return results


def parse_sympy_log(output: str) -> dict[str, bool]:
    """Parse sympy bin/test output into {test_name: passed}."""
    results: dict[str, bool] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _SYMPY_LINE_RE.match(line)
        if match:
            test_name, status = match.group(1), match.group(2)
            results[test_name] = status == "ok"
    return results


def parse_django_log(output: str) -> dict[str, bool]:
    """Parse Django runtests.py output into {test_label: passed}."""
    results: dict[str, bool] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _DJANGO_LINE_RE.match(line)
        if match:
            test_label, status = match.group(1), match.group(2)
            results[test_label] = status == "ok"
    return results


_LOG_PARSERS: dict[str, Callable[[str], dict[str, bool]]] = {
    "pytest": parse_pytest_log,
    "sympy": parse_sympy_log,
    "django": parse_django_log,
}


def parse_test_output(runner_kind: str, output: str) -> dict[str, bool]:
    """Parse test runner output according to runner_kind."""
    parser = _LOG_PARSERS.get(runner_kind)
    if parser is None:
        raise ValueError(f"Unsupported test runner kind: {runner_kind!r}")
    return parser(output)


def _apply_patch_in_session(
    session: ContainerSession,
    remote_path: str,
    patch_content: str,
    *,
    workdir: str,
) -> tuple[bool, str]:
    """Write a patch file inside the container and apply it via git apply or patch."""
    write_res = session.exec(
        ["sh", "-c", f"cat > {shlex.quote(remote_path)}"],
        stdin=patch_content.encode("utf-8"),
        workdir=workdir,
    )
    if write_res.exit_code != 0:
        return (False, f"{write_res.stdout}\n{write_res.stderr}".strip())

    git_res = session.exec(["git", "apply", "-v", remote_path], workdir=workdir)
    if git_res.exit_code == 0:
        return (True, f"{git_res.stdout}\n{git_res.stderr}".strip())

    fuzz_res = session.exec(
        ["patch", "--batch", "--fuzz=5", "-p1", "-i", remote_path],
        workdir=workdir,
    )
    combined = "\n".join(
        part
        for part in (git_res.stdout, git_res.stderr, fuzz_res.stdout, fuzz_res.stderr)
        if part
    )
    return (fuzz_res.exit_code == 0, combined)


def _partition_results(
    expected: list[str],
    parsed: dict[str, bool],
) -> tuple[list[str], list[str]]:
    """Split expected test identifiers into (passed, failed) lists."""
    passed: list[str] = []
    failed: list[str] = []
    for test_id in expected:
        if parsed.get(test_id) is True:
            passed.append(test_id)
        else:
            failed.append(test_id)
    return passed, failed


class SweEvaluator:
    """Evaluates candidate patches in fresh isolated SWE-bench containers."""

    def __init__(self, runtime: ContainerRuntime, timeout_sec: float = 300.0) -> None:
        self.runtime = runtime
        self.timeout_sec = timeout_sec

    def evaluate(
        self,
        task: TaskSpec,
        patch: str,
        *,
        run_id: str,
        workdir: str = "/testbed",
    ) -> EvalResult:
        """Apply patch and hidden test_patch in a fresh container and grade test results."""
        started = time.monotonic()

        if not patch or not patch.strip():
            debug_log.emit("EVAL", f"{task.instance_id}: empty_patch (skipping eval container)")
            return EvalResult(
                instance_id=task.instance_id,
                resolved=False,
                status="empty_patch",
                elapsed_seconds=time.monotonic() - started,
            )

        debug_log.emit("EVAL", f"{task.instance_id}: starting fresh eval container")
        try:
            with self.runtime.session(
                task.docker_image,
                run_id=run_id,
                task_id=task.instance_id,
                workdir=workdir,
            ) as session:
                debug_log.emit("EVAL", f"{task.instance_id}: applying model patch ({len(patch)} bytes)")
                applied, apply_log = _apply_patch_in_session(
                    session,
                    "/tmp/model.patch",
                    patch,
                    workdir=workdir,
                )
                if not applied:
                    return EvalResult(
                        instance_id=task.instance_id,
                        resolved=False,
                        status="patch_apply_failed",
                        raw_log=apply_log,
                        elapsed_seconds=time.monotonic() - started,
                    )

                if task.test_patch.strip():
                    test_files = extract_patch_files(task.test_patch)
                    if test_files:
                        quoted_files = " ".join(shlex.quote(f) for f in test_files)
                        session.exec(
                            ["sh", "-c", f"git checkout -- {quoted_files} >/dev/null 2>&1 || true"],
                            workdir=workdir,
                        )
                    test_applied, test_apply_log = _apply_patch_in_session(
                        session,
                        "/tmp/test.patch",
                        task.test_patch,
                        workdir=workdir,
                    )
                    if not test_applied:
                        return EvalResult(
                            instance_id=task.instance_id,
                            resolved=False,
                            status="patch_apply_failed",
                            raw_log=test_apply_log,
                            elapsed_seconds=time.monotonic() - started,
                        )

                runner_kind, test_cmd = build_test_command(task)
                debug_log.emit("EVAL", f"{task.instance_id}: running {runner_kind} tests")
                full_cmd = (
                    "source /opt/miniconda3/bin/activate testbed >/dev/null 2>&1 || true; "
                    f"{test_cmd}"
                )
                exec_res = session.exec(
                    ["bash", "-lc", full_cmd],
                    timeout_sec=self.timeout_sec,
                    workdir=workdir,
                )
        except ContainerError as exc:
            return EvalResult(
                instance_id=task.instance_id,
                resolved=False,
                status="container_error",
                raw_log=str(exc),
                elapsed_seconds=time.monotonic() - started,
            )

        raw_log = "\n".join(part for part in (exec_res.stdout, exec_res.stderr) if part)
        if exec_res.timed_out:
            return EvalResult(
                instance_id=task.instance_id,
                resolved=False,
                status="timeout",
                raw_log=raw_log,
                elapsed_seconds=time.monotonic() - started,
            )

        parsed = parse_test_output(runner_kind, raw_log)
        f2p_passed, f2p_failed = _partition_results(task.fail_to_pass, parsed)
        p2p_passed, p2p_failed = _partition_results(task.pass_to_pass, parsed)

        has_expected = bool(task.fail_to_pass or task.pass_to_pass)
        resolved = (
            not f2p_failed and not p2p_failed
            if has_expected
            else exec_res.exit_code == 0
        )

        debug_log.emit(
            "EVAL",
            f"{task.instance_id}: resolved={resolved} "
            f"(F2P={len(f2p_passed)}/{len(task.fail_to_pass)}, "
            f"P2P={len(p2p_passed)}/{len(task.pass_to_pass)})",
        )
        return EvalResult(
            instance_id=task.instance_id,
            resolved=resolved,
            status="passed" if resolved else "tests_failed",
            fail_to_pass_passed=f2p_passed,
            fail_to_pass_failed=f2p_failed,
            pass_to_pass_passed=p2p_passed,
            pass_to_pass_failed=p2p_failed,
            raw_log=raw_log,
            elapsed_seconds=time.monotonic() - started,
        )
