"""Serial batch evaluation with task-level resume, optional gold preflight, and official grading."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import importlib.metadata
import json
import logging
import math
import os
import sys
import uuid
import warnings
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Protocol, TypedDict, cast

from ...domain import ModelRequestTarget
from ...ports import ModelProvider
from .config import BudgetConfig, ContextConfig, SharedRequestLimiter
from .docker import CodingTask, CommandRunner, TaskEnvironment, run_command
from .runner import run_task

logger = logging.getLogger(__name__)


def read_record(path: Path) -> dict[str, object]:
    value: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError("expected a JSON object")
    return value


def write_record(path: Path, value: dict[str, object]) -> None:
    """Atomic JSON write so previous manifests/state survive crashes."""
    pending = path.with_name(path.name + ".pending")
    with pending.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(pending, path)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@contextmanager
def output_lock(root: Path) -> Iterator[None]:
    """OS-owned nonblocking lock, released automatically on process exit."""
    with (root / ".lock").open("a+b") as stream:
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        if sys.platform == "win32":
            locking = importlib.import_module("msvcrt")
            try:
                locking.locking(stream.fileno(), locking.LK_NBLCK, 1)
            except OSError as error:
                raise ValueError("evaluation output is already in use") from error
        else:
            locking = importlib.import_module("fcntl")
            try:
                locking.flock(stream.fileno(), locking.LOCK_EX | locking.LOCK_NB)
            except OSError as error:
                raise ValueError("evaluation output is already in use") from error
        try:
            yield
        finally:
            stream.seek(0)
            if sys.platform == "win32":
                locking.locking(stream.fileno(), locking.LK_UNLCK, 1)
            else:
                locking.flock(stream.fileno(), locking.LOCK_UN)


def target_record(target: ModelRequestTarget) -> dict[str, object]:
    return {"provider": target.provider, "model": target.model, "parameters": dict(target.parameters)}


@dataclass(frozen=True)
class GradeResult:
    status: str
    resolved: bool
    report: str
    tests_executed: bool


class TaskRunner(Protocol):
    """Execute one case. Batch owns scheduling, resume and official grading."""

    async def __call__(
        self,
        task: CodingTask,
        environment: TaskEnvironment,
        provider: ModelProvider,
        target: ModelRequestTarget,
        output: Path,
        *,
        source: dict[str, str],
        code_commit: str,
        budget: BudgetConfig | None = None,
        context_config: ContextConfig | None = None,
        limiter: SharedRequestLimiter | None = None,
        environment_factory: Callable[[], TaskEnvironment] | None = None,
        d_trial: bool = False,
    ) -> dict[str, object]: ...


class CaseGrader(Protocol):
    async def evaluate(
        self, task: CodingTask, prediction: Path | None, output: Path, *, gold: bool = False
    ) -> GradeResult: ...


class OfficialGrader:
    """Invoke official swebench grading in a fresh subprocess per instance."""

    def __init__(self, dataset: Path, split: str, *, runner: CommandRunner = run_command) -> None:
        self.dataset = dataset.resolve()
        self.split = split
        self.data_sha256 = digest(self.dataset)
        rows: object = json.loads(self.dataset.read_text(encoding="utf-8"))
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("grading data must be an array of task rows")
        self._tasks = {
            task.instance_id: task
            for row in rows
            if isinstance(row, dict)
            for task in (CodingTask.from_row(row),)
        }
        if len(self._tasks) != len(rows):
            raise ValueError("duplicate grader task ids")
        self._runner = runner

    def validate_tasks(self, tasks: Sequence[CodingTask]) -> None:
        if digest(self.dataset) != self.data_sha256:
            raise ValueError("grading dataset changed after batch selection")
        if any(self._tasks.get(task.instance_id) != task for task in tasks):
            raise ValueError("grader row and model task projection disagree")

    async def evaluate(
        self, task: CodingTask, prediction: Path | None, output: Path, *, gold: bool = False
    ) -> GradeResult:
        self.validate_tasks([task])
        if not gold and prediction is None:
            return GradeResult("no_prediction", False, "", False)
        output.mkdir(parents=True, exist_ok=False)
        run_id = "eval-" + uuid.uuid4().hex
        try:
            result = await self._runner(
                (
                    sys.executable, "-m", "pi_agent_py.application.evaluation.grading",
                    "--dataset_name", str(self.dataset),
                    "--split", self.split,
                    "--instance_ids", task.instance_id,
                    "--predictions_path", "gold" if gold else str(prediction.resolve()) if prediction else "",
                    "--run_id", run_id,
                    "--report_dir", str(output.resolve()),
                ),
                1900,
            )
        except BaseException:
            name = f"sweb.eval.{task.instance_id}.{run_id}".lower()
            try:
                cleanup = await self._runner(("docker", "rm", "--force", name), 30)
                if cleanup.code and "No such container" not in cleanup.stderr:
                    write_record(output / "cleanup-error.json", {"exit_code": cleanup.code})
            except Exception as error:
                write_record(output / "cleanup-error.json", {"error_type": type(error).__name__})
            raise
        (output / "process.log").write_text(result.stdout + "\n" + result.stderr, encoding="utf-8")
        if result.code:
            return GradeResult("grader_error", False, str(output), False)
        reports = list(output.glob(f"*.{run_id}.json"))
        if len(reports) != 1:
            return GradeResult("grader_error", False, str(output), False)
        report = read_record(reports[0])
        if report.get("total_instances") != 1 or report.get("submitted_ids") != [task.instance_id]:
            raise ValueError("official report does not match the selected instance")
        resolved = task.instance_id in report.get("resolved_ids", [])  # type: ignore[operator]
        executed = task.instance_id in report.get("completed_ids", [])  # type: ignore[operator]
        if resolved and not executed:
            raise ValueError("resolved report has no completed instance")
        status = "graded"
        if report.get("empty_patch_instances"):
            status = "empty_patch"
        elif report.get("error_instances") or report.get("infra_failure_instances"):
            status = "grader_error"
        return GradeResult(status, resolved, str(reports[0]), executed)


class BatchSummary(TypedDict):
    schema_version: int
    selected_instances: int
    resolved_instances: int
    resolved_fraction: float
    execution_counts: dict[str, int]
    grade_counts: dict[str, int]
    reported_usage: dict[str, int]
    rows: dict[str, dict[str, object]]


def _usage_total(row: dict[str, object], key: str) -> int:
    usage = row.get("reported_usage")
    if not isinstance(usage, dict):
        return 0
    value = usage.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _add_attempt(row: dict[str, object], attempt: dict[str, object]) -> None:
    """Accumulate once per attempt, including runs cancelled before grading."""
    row["reported_usage"] = {
        key: _usage_total(row, key) + _usage_total(attempt, key)
        for key in ("input_tokens", "output_tokens", "cached_input_tokens", "total_tokens")
    }
    for key in ("consumed_requests", "retry_count"):
        row[key] = sum(v for v in (row.get(key), attempt.get(key)) if type(v) is int)
    for key in ("duration_seconds", "rate_limit_wait_seconds"):
        row[key] = sum(
            v for v in (row.get(key), attempt.get(key))
            if isinstance(v, (float, int)) and not isinstance(v, bool) and math.isfinite(v)
        )


def analyze_batch(manifest: dict[str, object], state: dict[str, object]) -> BatchSummary:
    """Compute fixed-denominator metrics over all selected instances."""
    ids = manifest.get("instance_ids")
    rows = state.get("rows")
    if not isinstance(ids, list) or not isinstance(rows, dict):
        raise ValueError("batch state lost selected instances")
    selected = [value for value in ids if isinstance(value, str)]
    if len(selected) != len(ids) or len(selected) != len(set(selected)):
        raise ValueError("batch instance ids must be unique strings")
    typed_rows: dict[str, dict[str, object]] = {
        key: value for key, value in rows.items() if isinstance(key, str) and isinstance(value, dict)
    }
    if set(typed_rows) != set(selected):
        raise ValueError("batch state lost selected instances")
    counts = Counter(str(row.get("execution_status", "not_started")) for row in typed_rows.values())
    resolved = sum(row.get("resolved") is True for row in typed_rows.values())
    totals = {
        key: sum(_usage_total(row, key) for row in typed_rows.values())
        for key in ("input_tokens", "output_tokens", "cached_input_tokens", "total_tokens")
    }
    return BatchSummary(
        schema_version=2,
        selected_instances=len(selected),
        resolved_instances=resolved,
        resolved_fraction=resolved / len(selected) if selected else 0.0,
        execution_counts=dict(counts),
        grade_counts=dict(Counter(str(row.get("grade_status", "not_started")) for row in typed_rows.values())),
        reported_usage=totals,
        rows=typed_rows,
    )


def summarize(output: Path) -> BatchSummary:
    manifest = read_record(output / "batch.json")
    state = read_record(output / "state.json")
    summary = analyze_batch(manifest, state)
    write_record(output / "summary.json", cast(dict[str, object], summary))
    return summary


def _check_resume_compatibility(saved: dict[str, object], current: dict[str, object]) -> list[str]:
    """Enforce core identity (tasks, target model, variant); warn on audit-only drift."""
    if saved.get("tasks") != current.get("tasks"):
        raise ValueError("cannot resume: task data changed")

    saved_target = cast(dict[str, object], saved.get("target", {}))
    curr_target = cast(dict[str, object], current.get("target", {}))
    if (saved_target.get("provider"), saved_target.get("model")) != (
        curr_target.get("provider"),
        curr_target.get("model"),
    ):
        raise ValueError("cannot resume: target provider/model changed")

    if saved.get("variant") != current.get("variant"):
        raise ValueError("cannot resume: evaluation variant changed")

    if saved.get("grading_data_sha256") != current.get("grading_data_sha256"):
        raise ValueError("cannot resume: grading data changed")

    audit_warnings: list[str] = []
    for key in ("code_commit", "source", "budget", "runtime_versions"):
        if saved.get(key) != current.get(key):
            msg = f"resume audit drift in '{key}' (continuing anyway)"
            audit_warnings.append(msg)
            logger.warning(msg)
            warnings.warn(msg, UserWarning, stacklevel=2)
    return audit_warnings


async def run_batch(
    tasks: Sequence[CodingTask],
    environment_factory: Callable[[], TaskEnvironment],
    provider: ModelProvider,
    target: ModelRequestTarget,
    grader: CaseGrader,
    output: Path,
    *,
    budget: BudgetConfig | None = None,
    context_config: ContextConfig | None = None,
    source: dict[str, str],
    code_commit: str,
    grading_data_sha256: str = "",
    resume: bool = False,
    task_runner: TaskRunner = run_task,
) -> dict[str, object]:
    """Run tasks serially with task-level resume, optional gold preflight, and official grading."""
    cfg_budget = budget or BudgetConfig()
    cfg_context = context_config or ContextConfig()
    ids = [task.instance_id for task in tasks]
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("a batch requires a nonempty unique task list")

    if isinstance(grader, OfficialGrader):
        grader.validate_tasks(tasks)
        if grading_data_sha256 and grading_data_sha256 != grader.data_sha256:
            raise ValueError("grading data digest mismatch")
        grading_data_sha256 = grader.data_sha256

    versions: dict[str, str] = {}
    for name in ("pi-agent-py", "datasets", "swebench", "docker"):
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = "not-installed"

    identity: dict[str, object] = {
        "tasks": [asdict(task) for task in tasks],
        "target": target_record(target),
        "budget": cfg_budget.record(),
        "variant": cfg_context.record(),
        "source": source,
        "code_commit": code_commit,
        "grading_data_sha256": grading_data_sha256,
        "runtime_versions": versions,
    }

    if not resume:
        output.mkdir(parents=True, exist_ok=False)
    elif not (output / "batch.json").is_file():
        raise ValueError("resume requires an existing batch.json")

    with output_lock(output):
        if resume:
            manifest = read_record(output / "batch.json")
            saved_identity = manifest.get("identity")
            if not isinstance(saved_identity, dict):
                raise ValueError("invalid batch.json identity")
            _check_resume_compatibility(saved_identity, identity)
            state = read_record(output / "state.json")
        else:
            write_record(
                output / "batch.json",
                {"schema_version": 2, "identity": identity, "instance_ids": ids},
            )
            state = {
                "rows": {
                    key: {
                        "instance_id": key,
                        "execution_status": "not_started",
                        "grade_status": "not_started",
                        "resolved": None,
                    }
                    for key in ids
                }
            }
            write_record(output / "state.json", state)

        rows = state.get("rows")
        if not isinstance(rows, dict) or set(rows) != set(ids):
            raise ValueError("invalid batch state")
        summarize(output)
        limiter = SharedRequestLimiter(cfg_budget.min_request_interval_seconds)

        try:
            for task in tasks:
                row = rows[task.instance_id]
                if not isinstance(row, dict):
                    raise ValueError("invalid case state")
                if row.get("finished"):
                    continue  # Task-level resume: skip finished cases; unfinished ones rerun cleanly.

                remaining = cfg_budget.max_requests - row.get("consumed_requests", 0)
                seconds = cfg_budget.timeout_seconds - row.get("duration_seconds", 0)
                if remaining <= 0 or seconds <= 0:
                    row.update(execution_status="budget_exhausted", grade_status="not_graded",
                               resolved=False, finished=True)
                    write_record(output / "state.json", state)
                    summarize(output)
                    continue
                attempt_budget = replace(cfg_budget, max_requests=remaining, timeout_seconds=seconds)
                case_root = output / "cases" / task.instance_id
                if case_root.exists():
                    # Keep earlier request logs and patches intact across task-level restarts.
                    case_root = output / "attempts" / task.instance_id / uuid.uuid4().hex
                phase = "preflight"
                try:
                    if cfg_budget.gold_preflight and not row.get("gold_passed"):
                        row["execution_status"] = "preflight"
                        write_record(output / "state.json", state)
                        summarize(output)
                        control = await grader.evaluate(
                            task,
                            None,
                            output / "controls" / f"{task.instance_id}-{uuid.uuid4().hex}",
                            gold=True,
                        )
                        row["gold_report"] = control.report
                        if not control.resolved:
                            row.update(
                                execution_status="environment_failed",
                                grade_status="preflight_failed",
                                resolved=False,
                                finished=True,
                            )
                            continue
                        row["gold_passed"] = True
                        write_record(output / "state.json", state)
                        summarize(output)

                    row["execution_status"] = "running"
                    phase = "execution"
                    write_record(output / "state.json", state)
                    summarize(output)

                    execution = await task_runner(
                        task,
                        environment_factory(),
                        provider,
                        target,
                        case_root,
                        source=source,
                        code_commit=code_commit,
                        budget=attempt_budget,
                        context_config=cfg_context,
                        limiter=limiter,
                        environment_factory=environment_factory,
                    )
                    row.update(
                        execution_status=execution["status"],
                        error_type=execution.get("error_type"),
                        verification=execution.get("verification"),
                        case_path=str(case_root),
                    )
                    _add_attempt(row, execution)
                    write_record(output / "state.json", state)
                    summarize(output)

                    prediction = case_root / "predictions.jsonl"
                    phase = "grading"
                    verdict = await grader.evaluate(
                        task,
                        prediction if prediction.is_file() else None,
                        output / "grades" / f"{task.instance_id}-{uuid.uuid4().hex}",
                    )
                    row.update(
                        grade_status=verdict.status,
                        resolved=verdict.resolved,
                        official_report=verdict.report,
                        tests_executed=verdict.tests_executed,
                        finished=True,
                    )
                except asyncio.CancelledError:
                    row["execution_status"] = "interrupted"
                    if phase == "execution" and (case_root / "report.json").is_file():
                        row["case_path"] = str(case_root)
                        _add_attempt(row, read_record(case_root / "report.json"))
                    raise
                except Exception as error:
                    if phase == "grading":
                        row.update(
                            grade_status="grader_error",
                            grade_error_type=type(error).__name__,
                            resolved=False,
                            finished=True,
                        )
                    else:
                        row.update(
                            execution_status="environment_failed" if phase == "preflight" else "infrastructure_error",
                            grade_status="not_graded",
                            error_type=type(error).__name__,
                            resolved=False,
                            finished=True,
                        )
                finally:
                    write_record(output / "state.json", state)
                    summarize(output)
        finally:
            write_record(output / "state.json", state)
            summarize(output)
        return cast(dict[str, object], summarize(output))
