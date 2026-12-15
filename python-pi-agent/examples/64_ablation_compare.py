"""Offline demonstration of controlled-ablation comparison.

Builds two synthetic batch-evidence directories with the same tasks and
identity except for the variant, then runs the ``compare`` subcommand. No
provider, Docker container, network request or model call is made; the rows
are hand-written evidence shapes, not simulated model results.

Run without arguments for a self-cleaning temporary verification, or pass
``--output .tmp/ablation-compare`` to keep ``comparison.json`` on disk:

    python examples/64_ablation_compare.py --output ../.tmp/ablation-compare
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import tempfile
from pathlib import Path

from pi_agent_py.application.evaluation import ContextConfig, EVALUATION_VARIANTS
from pi_agent_py.application.evaluation.batch import read_record, write_record
from pi_agent_py.application.evaluation.cli import main as evaluation_main

IDENTITY: dict[str, object] = {
    "tasks": [{"instance_id": f"demo__project-{index}"} for index in range(1, 5)],
    "target": {"provider": "fake", "model": "scripted"},
    "policy": {"max_requests": 4, "timeout_seconds": 100},
    "code_commit": "a" * 40,
    "source": {"dataset": "synthetic", "split": "demo"},
    "grading_data_sha256": "synthetic",
    "history": "base-only",
    "runtime_versions": {"pi-agent-py": "fixture"},
}


def _row(
    *, execution: str = "completed", grade: str = "graded",
    resolved: bool | None = False, verified: bool = False,
    usage: tuple[int, int] = (10, 1), error: str | None = None,
) -> dict[str, object]:
    value: dict[str, object] = {
        "execution_status": execution,
        "grade_status": grade,
        "resolved": resolved,
        "verification": {"current_patch_verified": verified},
        "reported_usage": {
            "input_tokens": usage[0],
            "output_tokens": usage[1],
            "total_tokens": usage[0] + usage[1],
        },
        "consumed_requests": 2,
    }
    if error is not None:
        value["error_type"] = error
    return value


def _write_arm(
    root: Path, rows: dict[str, dict[str, object]], variant: ContextConfig,
) -> Path:
    root.mkdir(parents=True, exist_ok=False)
    identity = dict(IDENTITY)
    identity["variant"] = variant.record()
    write_record(root / "batch.json", {
        "schema_version": 1,
        "identity_hash": "synthetic",
        "identity": identity,
        "instance_ids": list(rows),
    })
    write_record(root / "state.json", {
        "rows": {
            instance: {"instance_id": instance, **row}
            for instance, row in rows.items()
        },
    })
    return root


def run_demo(root: Path) -> tuple[dict[str, object], Path]:
    arms = root / "arms"
    baseline = _write_arm(arms / "g0", {
        "demo__project-1": _row(resolved=True, verified=True, usage=(10, 1)),
        "demo__project-2": _row(usage=(20, 2)),
        "demo__project-3": _row(execution="request_limit", usage=(30, 3)),
        "demo__project-4": _row(execution="environment_failed",
                                 grade="preflight_failed", resolved=False, usage=(0, 0)),
    }, EVALUATION_VARIANTS["g0_baseline"])
    grouped = _write_arm(arms / "g1", {
        "demo__project-1": _row(resolved=True, verified=True, usage=(12, 2)),
        "demo__project-2": _row(resolved=True, verified=True, usage=(22, 4)),
        "demo__project-3": _row(execution="timeout", usage=(31, 5)),
        "demo__project-4": _row(execution="environment_failed",
                                 grade="preflight_failed", resolved=False, usage=(0, 0)),
    }, EVALUATION_VARIANTS["g1_cache_friendly"])
    output = root / "comparison.json"
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        exit_code = evaluation_main([
            "compare",
            "--arm", f"g0={baseline}",
            "--arm", f"g1={grouped}",
            "--baseline", "g0",
            "--output", str(output),
        ])
    if exit_code != 0:
        raise RuntimeError(f"compare failed with exit code {exit_code}")
    report = json.loads(stdout.getvalue())
    if read_record(output) != report:
        raise RuntimeError("printed and persisted comparison reports differ")
    return report, output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, default=None,
        help="optional directory that keeps comparison.json and the synthetic arms",
    )
    args = parser.parse_args()

    if args.output is not None:
        target_dir = args.output.expanduser().resolve()
        if target_dir.exists():
            raise SystemExit(f"refusing to overwrite existing output directory: {target_dir}")
        target_dir.mkdir(parents=True, exist_ok=False)
        report, output = run_demo(target_dir)
        _print_summary(report, output)
        return 0

    with tempfile.TemporaryDirectory(prefix="pi-agent-ablation-compare-") as temp_dir:
        report, output = run_demo(Path(temp_dir))
        _print_summary(report, output)
        assert output.is_file()
    return 0


def _print_summary(report: dict[str, object], output: Path) -> None:
    arms = report["arms"]
    assert isinstance(arms, dict)
    summary = {
        "baseline": report["baseline"],
        "arms": {
            label: {
                key: arm[key]
                for key in ("variant_name", "resolved_instances", "resolved_fraction",
                            "harness_valid_instances", "harness_valid_resolved_fraction")
            }
            for label, arm in arms.items()
        },
        "delta": report["deltas"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"JSON report: {output}")


if __name__ == "__main__":
    raise SystemExit(main())
