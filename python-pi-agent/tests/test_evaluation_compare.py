"""Offline taxonomy and arm-comparison regressions; no provider or Docker."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from pi_agent_py.application.evaluation.ablation import EvaluationVariant
from pi_agent_py.application.evaluation.cases import read_record, write_record
from pi_agent_py.application.evaluation.cli import main as evaluation_main
from pi_agent_py.application.evaluation.compare import compare_batches
from pi_agent_py.application.evaluation.taxonomy import classify_outcome

IDENTITY: dict[str, object] = {
    "tasks": [{"instance_id": "i1"}],
    "target": {"provider": "fake", "model": "scripted"},
    "policy": {"max_requests": 4},
    "code_commit": "a" * 40,
    "source": {"split": "test"},
    "grading_data_sha256": "pinned",
    "history": "base-only",
    "runtime_versions": {"pi-agent-py": "test"},
}


def row(
    *, execution: str = "completed", grade: str = "graded", resolved: bool | None = False,
    error: str | None = None, verified: bool = False, usage: tuple[int, int] = (10, 1),
    requests: int = 1, cached: int = 0,
) -> dict[str, object]:
    value: dict[str, object] = {
        "execution_status": execution,
        "grade_status": grade,
        "resolved": resolved,
        "reported_usage": {
            "input_tokens": usage[0],
            "output_tokens": usage[1],
            "cached_input_tokens": cached,
            "total_tokens": usage[0] + usage[1],
        },
        "consumed_requests": requests,
        "verification": {"current_patch_verified": verified},
    }
    if error is not None:
        value["error_type"] = error
    return value


def write_arm(
    root: Path,
    rows: dict[str, dict[str, object]],
    *,
    variant: EvaluationVariant | None = None,
    identity: dict[str, object] | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    manifest_identity = dict(identity or IDENTITY)
    if variant is not None:
        manifest_identity["variant"] = variant.record()
    state_rows = {
        instance: {"instance_id": instance, **value} for instance, value in rows.items()
    }
    write_record(root / "batch.json", {
        "schema_version": 1,
        "identity_hash": "fixture",
        "identity": manifest_identity,
        "instance_ids": list(rows),
    })
    write_record(root / "state.json", {"rows": state_rows})
    return root


class TaxonomyTests(unittest.TestCase):
    def test_precedence_and_attribution(self):
        cases = [
            (row(resolved=True, execution="runtime_error"), "resolved", "success"),
            (row(grade="preflight_failed"), "gold_preflight_failed", "harness"),
            (row(grade="grader_error"), "grader_failure", "harness"),
            (row(execution="interrupted"), "interrupted", "operator"),
            (row(execution="cancelled"), "interrupted", "operator"),
            (row(execution="budget_exhausted"), "budget_exhausted", "policy"),
            (row(execution="request_limit"), "request_limit", "policy"),
            (row(execution="timeout"), "wall_clock_timeout", "policy"),
            (row(execution="runtime_error", error="ContextBudgetExceededError"),
             "context_budget_exceeded", "policy"),
            (row(execution="runtime_error", error="CompactionPolicyError"),
             "compaction_failure", "harness"),
            (row(execution="runtime_error", error="ProviderRateLimitError"),
             "provider_failure", "external"),
            (row(execution="environment_lost"), "environment_failure", "harness"),
            (row(execution="environment_failed", grade="not_graded"),
             "environment_failure", "harness"),
            (row(execution="infrastructure_error"), "infrastructure_failure", "harness"),
            (row(execution="runtime_error"), "runtime_failure", "harness"),
            (row(grade="empty_patch"), "empty_patch", "model"),
            (row(grade="no_prediction"), "missing_prediction", "harness"),
            (row(), "wrong_patch", "model"),
            (row(resolved=None), "not_graded", "pending"),
            (row(execution="not_started", grade="not_started"), "not_executed", "pending"),
            (row(execution="mystery", grade="not_started", resolved=None),
             "unknown", "harness"),
        ]
        for value, category, attribution in cases:
            with self.subTest(category=category):
                outcome = classify_outcome(value)
                self.assertEqual(outcome.category, category)
                self.assertEqual(outcome.attribution, attribution)
                self.assertEqual(outcome.record()["category"], category)

    def test_harness_valid_keeps_policy_stops_and_success(self):
        for value in (row(resolved=True), row(), row(execution="request_limit")):
            self.assertTrue(classify_outcome(value).is_harness_valid)
        for value in (row(execution="environment_lost"), row(grade="grader_error"),
                      row(execution="interrupted"),
                      row(execution="not_started", grade="not_started", resolved=None)):
            self.assertFalse(classify_outcome(value).is_harness_valid)

    def test_grader_failure_detail_uses_persisted_grader_error_type(self):
        outcome = classify_outcome({
            "execution_status": "completed",
            "grade_status": "grader_error",
            "grade_error_type": "OfficialReportMismatchError",
            "resolved": False,
        })
        self.assertEqual(outcome.category, "grader_failure")
        self.assertEqual(outcome.detail, "OfficialReportMismatchError")


class CompareTests(unittest.TestCase):
    def _arms(self, root: Path) -> tuple[Path, Path]:
        base_rows = {
            "i1": row(resolved=True, verified=True, usage=(10, 1)),
            "i2": row(usage=(20, 2)),
            "i3": row(execution="request_limit", usage=(30, 3)),
            "i4": row(execution="environment_failed", grade="preflight_failed",
                      resolved=False, usage=(0, 0)),
        }
        variant = EvaluationVariant.g1_cache_friendly()
        arm_rows = {
            "i1": row(resolved=True, verified=True, usage=(12, 2)),
            "i2": row(resolved=True, verified=True, usage=(22, 4)),
            "i3": row(execution="timeout", usage=(31, 5)),
            "i4": row(execution="environment_failed", grade="preflight_failed",
                      resolved=False, usage=(0, 0)),
        }
        return (
            write_arm(root / "g0", base_rows),
            write_arm(root / "g1", arm_rows, variant=variant),
        )

    def test_deltas_transitions_and_harness_valid_fraction(self):
        with tempfile.TemporaryDirectory() as directory:
            g0, g1 = self._arms(Path(directory))
            report = compare_batches([("g0", g0), ("g1", g1)], baseline="g0")
            self.assertEqual(report["schema_version"], 1)
            self.assertEqual(report["baseline"], "g0")
            self.assertEqual(report["task_count"], 4)
            base = report["arms"]["g0"]
            arm = report["arms"]["g1"]
            self.assertEqual(base["resolved_instances"], 1)
            self.assertEqual(base["resolved_fraction"], 0.25)
            self.assertEqual(base["harness_valid_instances"], 3)
            self.assertAlmostEqual(base["harness_valid_resolved_fraction"], 1 / 3)
            self.assertEqual(arm["resolved_instances"], 2)
            self.assertEqual(arm["resolved_fraction"], 0.5)
            self.assertAlmostEqual(arm["harness_valid_resolved_fraction"], 2 / 3)
            self.assertEqual(base["variant_name"], None)
            self.assertEqual(arm["variant_name"], "g1_cache_friendly")
            self.assertEqual(base["failure_counts"],
                             {"wrong_patch": 1, "request_limit": 1, "gold_preflight_failed": 1})
            self.assertEqual(base["attribution_counts"],
                             {"success": 1, "model": 1, "policy": 1, "harness": 1})
            self.assertEqual(base["self_verified_instances"], 1)
            self.assertEqual(arm["self_verified_instances"], 2)
            delta = report["deltas"]["g1"]
            self.assertEqual(delta["resolved_delta"], 1)
            self.assertEqual(delta["resolved_fraction_delta"], 0.25)
            self.assertEqual(delta["gained_instance_ids"], ["i2"])
            self.assertEqual(delta["lost_instance_ids"], [])
            self.assertEqual(delta["reported_usage_delta"],
                             {"input_tokens": 5, "output_tokens": 5,
                              "cached_input_tokens": 0, "total_tokens": 10})
            self.assertEqual(delta["category_transitions"], [
                {"from": "request_limit", "to": "wall_clock_timeout", "count": 1},
                {"from": "wrong_patch", "to": "resolved", "count": 1},
            ])
            self.assertEqual([item["instance_id"] for item in report["instances"]],
                             ["i1", "i2", "i3", "i4"])
            self.assertEqual(report["instances"][1]["baseline_category"], "wrong_patch")
            self.assertFalse((g0 / "summary.json").exists())

    def test_cached_usage_and_inspection_diagnostics_are_aggregated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base_row = row(resolved=True, usage=(100, 10), cached=20)
            arm_row = row(resolved=True, usage=(100, 10), cached=70)
            base_row["trajectory_diagnostics"] = {
                "input_tokens": 100, "cached_input_tokens": 20,
                "prefix_breaks_by_reason": {"context_window_trim": 2},
                "prefix_break_recomputed_input_tokens": 80,
                "prefix_break_recomputed_tokens_by_reason": {"context_window_trim": 80},
                "conservative_cost": 0.28,
                "cache_aware_cost": 0.24,
                "post_trim_duplicate_read_count": 1,
            }
            arm_row["trajectory_diagnostics"] = {
                "input_tokens": 100, "cached_input_tokens": 70,
                "prefix_breaks_by_reason": {"observation_masking": 3},
                "prefix_break_recomputed_input_tokens": 30,
                "prefix_break_recomputed_tokens_by_reason": {"observation_masking": 30},
                "conservative_cost": 0.28,
                "cache_aware_cost": 0.14,
                "post_trim_duplicate_read_count": 0,
            }
            base = write_arm(root / "base", {"i1": base_row})
            variant = write_arm(root / "variant", {"i1": arm_row},
                                variant=EvaluationVariant.g1_cache_friendly())
            report = compare_batches([("base", base), ("variant", variant)])
            arm_record = report["arms"]["variant"]
            self.assertEqual(arm_record["reported_usage"]["cached_input_tokens"], 70)
            self.assertEqual(arm_record["trajectory_diagnostics"]["cache_hit_ratio"], 0.7)
            self.assertEqual(arm_record["trajectory_diagnostics"]["prefix_breaks_by_reason"],
                             {"observation_masking": 3})
            self.assertEqual(report["deltas"]["variant"]["trajectory_diagnostics_delta"], {
                "cached_input_tokens": 50,
                "cache_hit_ratio": 0.5,
                "post_trim_duplicate_read_count": -1,
                "prefix_breaks_by_reason": {"context_window_trim": -2, "observation_masking": 3},
                "prefix_break_recomputed_input_tokens": -50,
                "prefix_break_recomputed_tokens_by_reason": {
                    "context_window_trim": -80, "observation_masking": 30,
                },
                "conservative_cost": 0.0,
                "cache_aware_cost": -0.1,
            })

    def test_baseline_can_be_any_arm_and_reverses_delta(self):
        with tempfile.TemporaryDirectory() as directory:
            g0, g1 = self._arms(Path(directory))
            report = compare_batches([("g0", g0), ("g1", g1)], baseline="g1")
            self.assertEqual(list(report["deltas"]), ["g0"])
            self.assertEqual(report["deltas"]["g0"]["resolved_delta"], -1)
            self.assertEqual(report["deltas"]["g0"]["lost_instance_ids"], ["i2"])
            self.assertEqual(report["instances"][0]["baseline_category"], "resolved")

    def test_legacy_arm_is_comparable_to_a_variant_arm(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy = write_arm(root / "legacy", {"i1": row(resolved=True)})
            grouped = write_arm(root / "g4", {"i1": row(resolved=True)},
                                variant=EvaluationVariant.g4_observation_masking())
            report = compare_batches([("legacy", legacy), ("g4", grouped)])
            self.assertEqual(report["baseline"], "legacy")
            self.assertIsNone(report["arms"]["legacy"]["variant"])
            self.assertEqual(report["arms"]["g4"]["variant_name"], "g4_observation_masking")

    def test_incompatible_identity_and_task_sets_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = write_arm(root / "base", {"i1": row()})
            changed_identity = dict(IDENTITY, code_commit="b" * 40)
            changed = write_arm(root / "changed", {"i1": row()}, identity=changed_identity)
            with self.assertRaisesRegex(ValueError, "identity differs in: code_commit"):
                compare_batches([("base", base), ("changed", changed)])
            other_tasks = write_arm(root / "other", {"i2": row()})
            with self.assertRaisesRegex(ValueError, "different tasks"):
                compare_batches([("base", base), ("other", other_tasks)])
            with self.assertRaisesRegex(ValueError, "baseline arm 'missing' is not present"):
                compare_batches([("base", base)], baseline="missing")
            with self.assertRaisesRegex(ValueError, "labels must be unique"):
                compare_batches([("base", base), ("base", base)])
            with self.assertRaisesRegex(ValueError, "at least one arm"):
                compare_batches([])

    def test_tampered_state_and_missing_manifest_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            arm = write_arm(root / "arm", {"i1": row()})
            state = read_record(arm / "state.json")
            state["rows"] = {}
            write_record(arm / "state.json", state)
            with self.assertRaisesRegex(ValueError, "batch state lost selected instances"):
                compare_batches([("arm", arm)])
            with self.assertRaisesRegex(ValueError, "batch.json and state.json are required"):
                compare_batches([("missing", root / "missing")])

    def test_duplicate_manifest_instance_ids_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            arm = write_arm(Path(directory) / "arm", {"i1": row()})
            manifest = read_record(arm / "batch.json")
            manifest["instance_ids"] = ["i1", "i1"]
            write_record(arm / "batch.json", manifest)
            with self.assertRaisesRegex(ValueError, "batch instance ids must be unique"):
                compare_batches([("arm", arm)])

    def test_compare_cli_writes_the_same_report_it_prints(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            g0, g1 = self._arms(root)
            output = root / "comparison.json"
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                exit_code = evaluation_main([
                    "compare", "--arm", f"g0={g0}", "--arm", f"g1={g1}",
                    "--baseline", "g0", "--output", str(output),
                ])
            self.assertEqual(exit_code, 0)
            printed = json.loads(stdout.getvalue())
            self.assertEqual(read_record(output), printed)
            self.assertEqual(printed["baseline"], "g0")
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    evaluation_main(["compare", "--arm", "broken"])
            self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
