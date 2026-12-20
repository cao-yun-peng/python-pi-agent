"""Offline-first V10 verifier replay. No dialogue generation or retail writes."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from pi_agent_py.api import (
    LoadedAppConfig,
    ModelPrice,
    ProviderCatalog,
    ProviderError,
    SubsetSchemaValidator,
    default_provider_catalog,
    load_app_config,
)
from tau2_retail.cohorts import cohort_index, prepare_cohorts
from tau2_retail.common import BudgetGuardedProvider
from tau2_retail.dataset import FIXED_V4
from tau2_retail.manifest import _commit, check_model, code_hashes, digest
from tau2_retail.replay_metrics import field_summary, review_fields
from tau2_retail.traces import RecordedReview, recorded_reviews
from tau2_retail.verifier_schema import contract, format_hash
from tau2_retail.write_checks import SYSTEM, request

CONCURRENCY = 4


def load_cases(repo: Path, reference: Path, group: str) -> list[RecordedReview]:
    index = json.loads(Path(__file__).with_name("cohort_index.json").read_text(encoding="utf-8"))
    recorded = list(recorded_reviews(reference.parent))
    by_key = {case.key: case for case in recorded}
    try:
        frozen = [by_key[key] for key in index["regression"]["schedule"]]
    except KeyError as exc:
        raise ValueError("Incomplete frozen trace set") from exc
    regression, holdout = prepare_cohorts(repo, recorded, frozen)
    cases = {"regression": regression, "holdout": holdout}[group]
    if cohort_index(cases) != index[group]:
        raise ValueError("Frozen schedule or evidence changed")
    return cases


def design(cases: Sequence[RecordedReview]) -> dict[str, tuple[str, str]]:
    """Preflight every schema and bind the checkpoint to exact inputs and contracts."""
    validator = SubsetSchemaValidator()
    expected = {}
    for case in cases:
        prompt = request(case.call, case.facts, case.dialogue, case.policy)
        spec = contract(prompt)
        if not spec.schema or not validator.supports(spec.schema):
            raise ValueError("Unsupported verifier schema")
        expected[case.key] = digest((prompt, case.fresh_after, case.require_price)), format_hash(spec)
    if not expected or len(expected) != len(cases):
        raise ValueError("Empty or duplicate verifier cases")
    return expected


def write(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def checked_config(args: argparse.Namespace) -> tuple[ProviderCatalog, LoadedAppConfig, dict[str, Any]]:
    catalog = default_provider_catalog()
    loaded = load_app_config(args.config, env_path=args.env_file, provider_catalog=catalog)
    reference = json.loads(args.reference.read_text(encoding="utf-8"))
    check_model(loaded, reference)
    if (
        reference["dataset"] != FIXED_V4
        or reference["tau2_commit"] != _commit(args.tau2_repo.resolve())
        or reference["prices"] != [2, 0.04, 8]
    ):
        raise ValueError("Use the matching v4 preflight, pricing, checkout and model config")
    return catalog, loaded, reference


async def _field_attempt(
    case: RecordedReview, guard: BudgetGuardedProvider, price: ModelPrice
) -> dict[str, Any] | Exception:
    try:
        return await review_fields(case, guard, price)
    except (ProviderError, TimeoutError) as exc:
        # Let the other in-flight requests finish and persist their results.
        return exc


def restore_fields(output: Path, expected: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    original = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    if original != expected:
        changed = sorted(k for k in original.keys() | expected.keys() if original.get(k) != expected.get(k))
        raise ValueError(f"Resume manifest mismatch: {changed}")
    summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
    data = (output / "trials.jsonl").read_bytes()
    rows = [json.loads(line) for line in data.splitlines()]
    keys = {row["case"] for row in rows}
    if (
        (data and not data.endswith(b"\n"))
        or len(keys) != len(rows)
        or not keys.issubset(expected["schedule"])
        or summary["completed"] != len(rows)
        or summary["planned"] != len(expected["schedule"])
        or summary["requests"] < len(rows)
        or any(row["input_tokens"] <= 0 for row in rows)
    ):
        raise ValueError("Incomplete or inconsistent checkpoint. No requests sent.")
    return rows, summary


async def live(args: argparse.Namespace, fields: Sequence[RecordedReview]) -> None:
    expected = design(fields)
    catalog, loaded, reference = checked_config(args)
    price = ModelPrice(Decimal(2), Decimal(8), Decimal("0.04"))
    total = len(fields)
    experiment = {
        **{
            k: reference[k]
            for k in ("dataset", "model", "sampling", "prices", "endpoint_sha256", "tau2_commit")
        },
        "protocol": "retail-verifier-v10",
        "project_commit": _commit(Path(__file__).resolve().parents[4]),
        "code_sha256": code_hashes(
            (
                "v10_probe.py",
                "replay_metrics.py",
                "cohorts.py",
                "cohort_index.json",
                "verifier.py",
                "verifier_schema.py",
                "safety.py",
                "traces.py",
                "write_checks.py",
                "amounts.py",
                "common.py",
                "manifest.py",
            )
        ),
        "design_sha256": digest(expected),
        "reference_sha256": digest(reference),
        "system_sha256": digest(SYSTEM),
        "budget_cny": args.max_cost_cny,
        "concurrency": CONCURRENCY,
        "schedule": list(expected),
        "cohort": cohort_index(fields),
    }
    rows: list[dict[str, Any]] = []
    prior: dict[str, Any] = {}
    pending = list(fields)
    if args.resume:
        rows, prior = restore_fields(args.output, experiment)
        if any((row["input_sha256"], row["format_sha256"]) != expected[row["case"]] for row in rows):
            raise ValueError("Saved input or schema changed")
        done = {row["case"] for row in rows}
        pending = [case for case in fields if case.key not in done]
        print(f"Verified {len(rows)} saved, {len(pending)} remaining", flush=True)
        if not pending:
            return
    else:
        args.output.mkdir(parents=True, exist_ok=False)
        write(args.output / "manifest.json", experiment)
    built = await catalog.build(loaded.provider_name, loaded.provider_config)
    guard = BudgetGuardedProvider(built.provider, price=price, max_cost_cny=args.max_cost_cny)
    if prior:
        guard.requests_started = prior["requests"]
        guard.conservative_cost = Decimal(str(prior["conservative_cny"]))
        guard.cache_aware_cost = Decimal(str(prior["cache_aware_cny"]))
    try:
        with (args.output / "trials.jsonl").open("a" if prior else "x", encoding="utf-8") as log:
            for start in range(0, len(pending), CONCURRENCY):
                failure = None
                async with asyncio.TaskGroup() as group:
                    jobs = [
                        group.create_task(_field_attempt(case, guard, price))
                        for case in pending[start : start + CONCURRENCY]
                    ]
                for job in jobs:
                    row = job.result()
                    if isinstance(row, Exception):
                        failure = row
                        continue
                    if row["input_tokens"] <= 0:
                        failure = RuntimeError("Missing usage")
                        continue
                    rows.append(row)
                    log.write(json.dumps(row, ensure_ascii=False) + "\n")
                log.flush()
                print(len(rows), "/", total, "CNY", guard.conservative_cost, flush=True)
                if failure is not None:
                    raise RuntimeError(
                        "Provider or usage failure. Saved successful cases. Check the error before --resume."
                    ) from failure
    finally:
        scores = field_summary(rows)
        write(
            args.output / "summary.json",
            {
                "requests": guard.requests_started,
                "completed": len(rows),
                "planned": total,
                "conservative_cny": float(guard.conservative_cost),
                "cache_aware_cny": float(guard.cache_aware_cost),
                "scores": scores,
            },
        )
        close = getattr(built.provider, "aclose", None)
        if close is not None:
            await close()
    print(json.dumps(scores["decisions"], indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("group", choices=("regression", "holdout"))
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    root = Path("../.tmp")
    args.output = args.output or root / "retail_v10" / args.group
    args.reference = root / "retail_prewrite_v4_k5/manifest.json"
    args.tau2_repo = root / "tau2-bench"
    args.config = root / "evaluation/agent-fast.yaml"
    args.env_file = Path("../.env")
    args.max_cost_cny = 3
    if args.resume and not args.live:
        parser.error("--resume requires --live")
    cases = load_cases(args.tau2_repo, args.reference, args.group)
    if args.live:
        asyncio.run(live(args, cases))
    else:
        print(args.group, len(design(cases)), "verified V10 inputs. Offline only.")


if __name__ == "__main__":
    main()
