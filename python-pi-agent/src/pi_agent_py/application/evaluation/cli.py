"""Streamlined SWE-bench evaluation CLI: one-command batch run, compare, summarize, grade, and optional prepare."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import importlib
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import asdict, replace
from pathlib import Path

from ...domain import Finish, ModelRequestTarget, TextDelta, ToolCall
from ...ports import ProviderCandidate
from ...testing import FakeProvider
from ..configuration import load_app_config
from ..provider_catalog import default_provider_catalog
from .batch import OfficialGrader, digest, output_lock, read_record, run_batch, summarize, write_record
from .compare import compare_batches
from .config import EVALUATION_VARIANTS, ContextConfig, EvalConfig, resolve_variant, with_resilience
from .docker import CodingTask, DockerTaskEnvironment
from .runner import run_task

DATASET_MAPPING = {
    "lite": "SWE-bench/SWE-bench_Lite",
    "verified": "princeton-nlp/SWE-bench_Verified",
    "full": "princeton-nlp/SWE-bench",
    "multilingual": "SWE-bench/SWE-bench_Multilingual",
}
DEFAULT_CACHE_DIR = Path(".cache") / "pi-agent" / "swebench"


def _slice_rows(
    rows: list[dict[str, object]],
    *,
    instance_ids: Sequence[str] = (),
    filter_spec: str = "",
    slice_spec: str = "",
) -> list[dict[str, object]]:
    selected = rows
    if instance_ids:
        wanted = set(instance_ids)
        selected = [row for row in selected if str(row.get("instance_id", "")) in wanted]
        if len(selected) != len(wanted):
            missing = sorted(wanted - {str(r.get("instance_id", "")) for r in selected})
            raise ValueError(f"instance_ids not found in dataset: {missing}")
    if filter_spec:
        selected = [row for row in selected if re.search(filter_spec, str(row.get("instance_id", "")))]
    if slice_spec:
        parts = [int(x) if x else None for x in slice_spec.split(":")]
        selected = selected[slice(*parts)]
    if not selected:
        raise ValueError("no instances matched selection")
    return selected


def _load_or_cache_dataset(
    subset: str,
    split: str,
    *,
    revision: str | None = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> tuple[list[dict[str, object]], Path, dict[str, str]]:
    """Load a local JSON dataset or download & cache a HuggingFace SWE-bench subset."""
    candidate = Path(subset)
    if candidate.is_file():
        raw: object = json.loads(candidate.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise ValueError("dataset JSON file must be a list of task rows")
        rows = [row for row in raw if isinstance(row, dict)]
        return rows, candidate.resolve(), {"dataset": str(candidate), "split": split}

    dataset_name = DATASET_MAPPING.get(subset, subset)
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{dataset_name}_{split}_{revision or 'latest'}")
    cache_file = cache_dir / f"{safe_name}.json"
    if cache_file.is_file():
        rows = json.loads(cache_file.read_text(encoding="utf-8"))
    else:
        try:
            load_dataset = importlib.import_module("datasets").load_dataset
        except ImportError as error:
            raise RuntimeError("loading HuggingFace datasets requires `pip install datasets`") from error
        kwargs: dict[str, object] = {"split": split}
        if revision:
            kwargs["revision"] = revision
        rows = [dict(row) for row in load_dataset(dataset_name, **kwargs)]
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(rows), encoding="utf-8")
    source = {"dataset": dataset_name, "split": split}
    if revision:
        source["revision"] = revision
    return rows, cache_file.resolve(), source


def prepare(
    subset: str,
    split: str,
    output: Path,
    *,
    revision: str | None = None,
    instance_ids: Sequence[str] = (),
    filter_spec: str = "",
    slice_spec: str = "",
) -> None:
    """Optional offline preparation step to materialize tasks.json and grader-data.json."""
    all_rows, _, source = _load_or_cache_dataset(subset, split, revision=revision)
    rows = _slice_rows(all_rows, instance_ids=instance_ids, filter_spec=filter_spec, slice_spec=slice_spec)
    tasks = [asdict(CodingTask.from_row(row)) for row in rows]
    output.mkdir(parents=True, exist_ok=False)
    (output / "tasks.json").write_text(json.dumps({"source": source, "tasks": tasks}, indent=2), encoding="utf-8")
    (output / "grader-data.json").write_text(json.dumps(rows), encoding="utf-8")


def _git_info() -> tuple[str, str]:
    try:
        commit = subprocess.run(("git", "rev-parse", "HEAD"), check=True, capture_output=True, text=True).stdout.strip()
        dirty = str(bool(subprocess.run(
            ("git", "status", "--porcelain", "--ignore-submodules=all"),
            check=True, capture_output=True, text=True,
        ).stdout.strip())).lower()
        return commit, dirty
    except Exception:
        return "unknown", "unknown"


def _resolve_tasks_and_grader(
    args: argparse.Namespace,
) -> tuple[list[CodingTask], Path | None, dict[str, str]]:
    if args.tasks is not None:
        manifest = read_record(args.tasks)
        raw_tasks = manifest.get("tasks")
        raw_source = manifest.get("source")
        if not isinstance(raw_tasks, list) or not isinstance(raw_source, dict):
            raise ValueError("invalid prepared tasks.json")
        rows = [row for row in raw_tasks if isinstance(row, dict)]
        rows = _slice_rows(rows, instance_ids=args.instance_id or (), filter_spec=args.filter or "", slice_spec=args.slice or "")
        tasks = [CodingTask.from_row(row) for row in rows]
        source = {str(k): str(v) for k, v in raw_source.items()}
        source["tasks_sha256"] = digest(args.tasks)
        grader_path = args.grader_data
        return tasks, grader_path, source

    all_rows, cache_file, source = _load_or_cache_dataset(args.subset, args.split, revision=args.revision)
    rows = _slice_rows(
        all_rows,
        instance_ids=args.instance_id or (),
        filter_spec=args.filter or "",
        slice_spec=args.slice or "",
    )
    tasks = [CodingTask.from_row(row) for row in rows]
    return tasks, cache_file, source


async def infer(args: argparse.Namespace) -> int:
    eval_cfg = EvalConfig.from_yaml(args.eval_config) if args.eval_config else EvalConfig()

    config_path = Path(args.config) if args.config else Path(eval_cfg.model.config_path)
    env_path = args.env if args.env else (Path(eval_cfg.model.env_path) if eval_cfg.model.env_path else None)
    model_override = args.model or eval_cfg.model.model_name

    budget = replace(
        eval_cfg.budget,
        max_requests=args.max_requests if args.max_requests is not None else eval_cfg.budget.max_requests,
        timeout_seconds=args.timeout if args.timeout is not None else eval_cfg.budget.timeout_seconds,
        enable_verify=True if args.verify else eval_cfg.budget.enable_verify,
        gold_preflight=True if args.gold_preflight else eval_cfg.budget.gold_preflight,
    )
    variant_override = resolve_variant(args.variant, args.variant_file)
    context_cfg: ContextConfig = variant_override if variant_override is not None else eval_cfg.context

    tasks, grader_data_path, source = _resolve_tasks_and_grader(args)
    if args.command == "run":
        if len(tasks) != 1:
            raise ValueError(f"run expects exactly 1 task, got {len(tasks)}; pass --instance-id or --slice 0:1")
        if args.output.exists():
            raise FileExistsError(args.output)
        if budget.gold_preflight:
            if grader_data_path is None:
                raise ValueError("run with gold preflight requires --grader-data when using --tasks")
            grader = OfficialGrader(grader_data_path, source.get("split", args.split))
            gold_dir = args.output.with_name(args.output.name + ".gold")
            gold = await grader.evaluate(tasks[0], None, gold_dir, gold=True)
            if not gold.resolved:
                print(json.dumps({"status": "preflight_failed", "gold_report": gold.report}))
                return 1
            source["gold_report"] = gold.report
    commit, dirty = _git_info()
    source["harness_dirty"] = dirty

    catalog = default_provider_catalog()
    loaded = load_app_config(config_path, env_path=env_path, provider_catalog=catalog)
    provider_cfg = loaded.provider_config
    if model_override and dataclasses.is_dataclass(provider_cfg):
        provider_cfg = dataclasses.replace(provider_cfg, model=model_override)

    model_name = str(getattr(provider_cfg, "model", loaded.spec.provider.model))
    settings = {
        name: getattr(provider_cfg, name)
        for name in ("temperature", "max_tokens", "thinking", "thinking_keep", "reasoning_effort", "tool_stream")
        if isinstance(getattr(provider_cfg, name, None), (str, int, float, bool))
    }

    built = await catalog.build(loaded.provider_name, provider_cfg)
    try:
        provider = with_resilience(
            ProviderCandidate(
                loaded.provider_name, built.provider, supports_tools=built.supports_tools, state_owners=built.state_owners,
            ),
            loaded.spec.resilience,
        )
        target = ModelRequestTarget(loaded.provider_name, model_name, settings)
        if args.command == "batch":
            if grader_data_path is None:
                raise ValueError("batch requires --grader-data when using --tasks")
            grader = OfficialGrader(grader_data_path, source.get("split", args.split))
            report = await run_batch(
                tasks,
                DockerTaskEnvironment,
                provider,
                target,
                grader,
                args.output,
                budget=budget,
                context_config=context_cfg,
                source=source,
                code_commit=commit,
                grading_data_sha256=grader.data_sha256,
                resume=args.resume,
            )
            print(json.dumps({
                k: report[k]
                for k in ("selected_instances", "resolved_instances", "resolved_fraction", "execution_counts", "grade_counts")
            }))
            return 0

        report = await run_task(
            tasks[0],
            DockerTaskEnvironment(),
            provider,
            target,
            args.output,
            source=source,
            code_commit=commit,
            budget=budget,
            context_config=context_cfg,
            environment_factory=DockerTaskEnvironment,
        )
        print(json.dumps({"status": report["status"], "resolved": None, "output": str(args.output)}))
        return 0 if report["status"] == "completed" else 1
    finally:
        close = getattr(built.provider, "aclose", None)
        if close is not None:
            await close()


async def demo(output: Path) -> None:
    """Exercise evaluation runner and persistence without Docker or network."""
    from ...domain import ShellCollectedOutput, ShellExecRequest, ShellExecSpec, ShellRunResult

    class DemoEnvironment:
        async def start(self, task: CodingTask) -> str:
            return "synthetic-offline-environment"

        def resolve(self, request: ShellExecRequest) -> ShellExecSpec:
            return ShellExecSpec("synthetic fix", "/testbed", 1)

        async def execute(self, spec: ShellExecSpec) -> ShellRunResult:
            return ShellRunResult(0, None, False, False, 1, ShellCollectedOutput("test passed"), ShellCollectedOutput(""))

        async def export_patch(self) -> str:
            return "diff --git a/example.py b/example.py\n--- a/example.py\n+++ b/example.py\n@@ -1 +1 @@\n-bug\n+fix\n"

        async def close(self) -> None:
            pass

    task = CodingTask("demo__project-1", "demo/project", "a" * 40, "Fix the synthetic example.", "demo:offline")
    provider = FakeProvider([
        [ToolCall("fix", "bash", {"command": "synthetic fix"}), Finish("tool_calls")],
        [TextDelta("Synthetic fix complete."), Finish()],
    ])
    report = await run_task(
        task,
        DemoEnvironment(),
        provider,
        ModelRequestTarget("fake", "scripted"),
        output,
        source={"dataset": "synthetic", "split": "demo"},
        code_commit="demo",
    )
    print(json.dumps({"status": report["status"], "resolved": None, "output": str(output)}))


def _arm_spec(value: str) -> tuple[str, Path]:
    label, separator, path = value.partition("=")
    if not separator or not label.strip() or not path.strip():
        raise argparse.ArgumentTypeError("arm must be NAME=PATH")
    return label.strip(), Path(path.strip())


def _add_selection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--subset", default="lite", help="Dataset alias (lite/verified/full/multilingual) or local JSON")
    parser.add_argument("--split", choices=("dev", "test"), default="dev")
    parser.add_argument("--revision", help="Optional pinned HuggingFace dataset commit hash")
    parser.add_argument("--slice", dest="slice", default="", help="Python slice, e.g. '0:10'")
    parser.add_argument("--filter", default="", help="Regex filter on instance_id")
    parser.add_argument("--instance-id", action="append", default=[])
    parser.add_argument("--tasks", type=Path, help="Optional offline prepared tasks.json")
    parser.add_argument("--grader-data", type=Path, help="Optional offline prepared grader-data.json")


def _add_runtime_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--eval-config", type=Path, help="Unified eval YAML (model/budget/context)")
    parser.add_argument("--config", type=Path, help="Provider YAML (e.g. agent.yaml), overrides eval-config.model.config_path")
    parser.add_argument("--env", type=Path, help="Optional .env file")
    parser.add_argument("-m", "--model", help="Override model name")
    parser.add_argument("-o", "--output", type=Path, required=True)
    parser.add_argument("--max-requests", type=int)
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--verify", action="store_true", help="Enable optional red/green verify tool")
    parser.add_argument("--gold-preflight", action="store_true", help="Run gold patch check before model")
    variants = parser.add_mutually_exclusive_group()
    variants.add_argument("--variant", choices=tuple(EVALUATION_VARIANTS))
    variants.add_argument("--variant-file", type=Path)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    p_batch = commands.add_parser("batch", help="Run tasks serially with auto-cached dataset and official grading")
    _add_selection_args(p_batch)
    _add_runtime_args(p_batch)
    p_batch.add_argument("--resume", action="store_true", help="Resume batch at task level")

    p_run = commands.add_parser("run", help="Run a single task without grading")
    _add_selection_args(p_run)
    _add_runtime_args(p_run)

    p_prep = commands.add_parser("prepare", help="Optional offline preparation of tasks.json and grader-data.json")
    p_prep.add_argument("--subset", default="lite")
    p_prep.add_argument("--split", choices=("dev", "test"), default="dev")
    p_prep.add_argument("--revision")
    p_prep.add_argument("--slice", dest="slice", default="")
    p_prep.add_argument("--filter", default="")
    p_prep.add_argument("--instance-id", action="append", default=[])
    p_prep.add_argument("-o", "--output", type=Path, required=True)

    p_cmp = commands.add_parser("compare", help="Compare saved batch arms across models or variants")
    p_cmp.add_argument("--arm", type=_arm_spec, action="append", required=True, metavar="NAME=PATH")
    p_cmp.add_argument("--baseline", help="Arm label to compare against; defaults to the first arm")
    p_cmp.add_argument("-o", "--output", type=Path, help="Optional JSON report path")

    p_sum = commands.add_parser("summarize", help="Rebuild summary.json from saved state")
    p_sum.add_argument("-o", "--output", type=Path, required=True)

    p_demo = commands.add_parser("demo", help="Offline smoke run without Docker or network")
    p_demo.add_argument("-o", "--output", type=Path, required=True)

    p_grade = commands.add_parser("grade", help="Invoke official swebench grader directly")
    p_grade.add_argument("--dataset", type=Path, required=True)
    mode = p_grade.add_mutually_exclusive_group(required=True)
    mode.add_argument("--predictions", type=Path)
    mode.add_argument("--gold", action="store_true")
    p_grade.add_argument("--instance-id", action="append", required=True)
    p_grade.add_argument("--split", choices=("dev", "test"), default="dev")
    p_grade.add_argument("--run-id", required=True)

    args = parser.parse_args(argv)
    if args.command == "prepare":
        prepare(
            args.subset, args.split, args.output,
            revision=args.revision, instance_ids=args.instance_id,
            filter_spec=args.filter, slice_spec=args.slice,
        )
        return 0
    if args.command in {"run", "batch"}:
        return asyncio.run(infer(args))
    if args.command == "compare":
        report = compare_batches(args.arm, baseline=args.baseline)
        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            write_record(args.output, report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.command == "summarize":
        with output_lock(args.output):
            print(json.dumps(summarize(args.output), ensure_ascii=False, indent=2))
        return 0
    if args.command == "demo":
        asyncio.run(demo(args.output))
        return 0
    return subprocess.run(
        (
            sys.executable, "-m", "pi_agent_py.application.evaluation.grading",
            "--dataset_name", str(args.dataset.resolve()),
            "--split", args.split,
            "--predictions_path", "gold" if args.gold else str(args.predictions.resolve()),
            "--instance_ids", *args.instance_id,
            "--max_workers", "1",
            "--run_id", args.run_id,
        ),
        check=False,
    ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
