"""SWE-bench dataset loader converting dataset rows into TaskSpec instances."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from swe_agent import debug_log
from swe_agent.models import TaskSpec


def _parse_test_list(raw: Any) -> list[str]:
    """Parse FAIL_TO_PASS / PASS_TO_PASS from a JSON string or sequence."""
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        parsed = json.loads(raw)
        if not isinstance(parsed, list):
            raise ValueError(f"Expected JSON list for test cases, got {type(parsed).__name__}")
        return [str(item) for item in parsed]
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw]
    raise ValueError(f"Unsupported test list type: {type(raw).__name__}")


def _row_to_task_spec(row: Mapping[str, Any]) -> TaskSpec:
    """Convert a single dataset row mapping into a TaskSpec."""
    f2p_raw = row["FAIL_TO_PASS"] if "FAIL_TO_PASS" in row else row.get("fail_to_pass")
    p2p_raw = row["PASS_TO_PASS"] if "PASS_TO_PASS" in row else row.get("pass_to_pass")
    return TaskSpec(
        instance_id=str(row["instance_id"]),
        repo=str(row["repo"]),
        problem_statement=str(row.get("problem_statement") or ""),
        hints_text=str(row.get("hints_text") or ""),
        test_patch=str(row.get("test_patch") or ""),
        base_commit=str(row.get("base_commit") or ""),
        version=str(row.get("version") or ""),
        fail_to_pass=_parse_test_list(f2p_raw),
        pass_to_pass=_parse_test_list(p2p_raw),
        docker_image=str(row.get("docker_image") or ""),
    )


def load_tasks(
    instance_ids: Sequence[str] | set[str] | None = None,
    repo: str | None = None,
    limit: int | None = None,
    dataset_name: str = "SWE-bench/SWE-bench_Verified",
    split: str = "test",
    loader: Callable[..., Iterable[Mapping[str, Any]]] | None = None,
) -> list[TaskSpec]:
    """Load and filter SWE-bench tasks into TaskSpec objects."""
    if limit is not None and limit <= 0:
        return []

    debug_log.emit("DATASET", f"Loading {dataset_name} ({split})")
    if loader is None:
        from datasets import DownloadConfig, load_dataset

        try:
            dataset_rows = load_dataset(dataset_name, split=split)
        except OSError:
            debug_log.emit("DATASET", "HF Hub unreachable, retrying from local cache")
            dataset_rows = load_dataset(
                dataset_name,
                split=split,
                download_config=DownloadConfig(local_files_only=True),
            )
    else:
        dataset_rows = loader(dataset_name, split=split)

    target_ids = set(instance_ids) if instance_ids is not None else None
    tasks: list[TaskSpec] = []

    for row in dataset_rows:
        instance_id = str(row["instance_id"])
        if target_ids is not None and instance_id not in target_ids:
            continue
        if repo is not None and str(row.get("repo")) != repo:
            continue
        tasks.append(_row_to_task_spec(row))
        if limit is not None and len(tasks) >= limit:
            break

    debug_log.emit("DATASET", f"Loaded {len(tasks)} task(s)")
    return tasks
