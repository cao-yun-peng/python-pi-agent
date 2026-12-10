"""Offline Slice-2B: preset wiring, resume isolation and compaction billing."""

import json
import tempfile
import unittest
from pathlib import Path

from pi_agent_py.application.evaluation.ablation import (
    EVALUATION_VARIANTS, EvaluationVariant, resolve_variant,
)
from pi_agent_py.application.evaluation.batch import GradeResult, run_batch
from pi_agent_py.application.evaluation.cases import read_record, run_case
from pi_agent_py.application.evaluation.policy import EvaluationPolicy
from pi_agent_py.application.evaluation.runner import run_task
from pi_agent_py.application.evaluation.tasks import CodingTask
from pi_agent_py.domain import (
    Finish, ModelRequestTarget, ShellCollectedOutput, ShellExecSpec, ShellRunResult,
    TextDelta, TokenUsage, ToolCall,
)
from pi_agent_py.storage.model_requests import FileModelRequestStore
from pi_agent_py.testing import FakeProvider


POLICY = EvaluationPolicy(max_requests=4, timeout_seconds=100, min_request_interval_seconds=0)
TARGET = ModelRequestTarget("fake", "scripted")
TASK = CodingTask("demo__project-1", "demo/project", "a" * 40, "Fix the defect.", "fixture:local")


class Workspace:
    def __init__(self, *, image="sha256:fixture", patch="diff --git a/a b/a\n"):
        self.image = image
        self.patch = patch
        self.restored = []
        self.closed = False

    async def start(self, task):
        return self.image

    async def restore_patch(self, patch):
        self.restored.append(patch)

    def resolve(self, request):
        return ShellExecSpec(request.command, "/testbed", 1)

    async def execute(self, spec):
        return ShellRunResult(0, None, False, False, 1, ShellCollectedOutput("ok"), ShellCollectedOutput(""))

    async def export_patch(self):
        return self.patch

    async def close(self):
        self.closed = True


class FakeGrader:
    async def evaluate(self, task, prediction, output, *, gold=False):
        return GradeResult("graded", True, str(output), True)


class VariantRecordTests(unittest.TestCase):
    def test_json_round_trip_and_unknown_name(self):
        variant = EVALUATION_VARIANTS["g4_observation_masking"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "variant.json"
            path.write_text(json.dumps(variant.record()), encoding="utf-8")
            self.assertEqual(resolve_variant(path=path), variant)
        with self.assertRaisesRegex(ValueError, "unknown evaluation variant"):
            resolve_variant(name="g9_missing")
        with self.assertRaisesRegex(ValueError, "not both"):
            resolve_variant(name="g1_cache_friendly", path=Path("variant.json"))
        with self.assertRaisesRegex(ValueError, "keys do not match"):
            EvaluationVariant.from_record({"name": "g1_cache_friendly"})

    def test_presets_change_one_named_lever_and_keep_tail_feedback(self):
        self.assertTrue(EVALUATION_VARIANTS["g0_baseline"].is_baseline)
        for name in ("g0_baseline", "g1_cache_friendly", "g2_sliding_budget",
                     "g3_auto_compaction", "g4_observation_masking",
                     "g5_mask_stride_1", "g6_cache_aware_masking",
                     "g_ptc_read_batch"):
            self.assertEqual(EVALUATION_VARIANTS[name].feedback_placement, "late_only_tail")
        self.assertEqual(EVALUATION_VARIANTS["g5_mask_stride_1"].mask_stride, 1)
        self.assertEqual(EVALUATION_VARIANTS["g6_cache_aware_masking"].mask_cache_read_ratio, 0.02)
        self.assertTrue(EVALUATION_VARIANTS["g_ptc_read_batch"].enable_ptc)
        self.assertFalse(EVALUATION_VARIANTS["g1_cache_friendly"].is_baseline)
        with self.assertRaisesRegex(ValueError, "feedback_placement"):
            EvaluationVariant("legacy_broken", feedback_placement="after_system")  # type: ignore[arg-type]
        with self.assertRaisesRegex(ValueError, "observation_masking"):
            EvaluationVariant("bad_ratio_mode", context_mode="full", mask_cache_read_ratio=0.02)


class PresetEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_ptc_variant_keeps_tool_and_prompt_when_combined_with_d_trial(self):
        provider = FakeProvider([[Finish()]])
        with tempfile.TemporaryDirectory() as directory:
            report = await run_task(
                TASK,
                Workspace(),
                provider,
                TARGET,
                Path(directory) / "ptc-d-trial",
                source={},
                code_commit="fixture",
                policy=POLICY,
                d_trial=True,
                variant=EVALUATION_VARIANTS["g_ptc_read_batch"],
            )

        self.assertEqual(report["status"], "completed")
        self.assertIn("ptc_run", [tool.name for tool in provider.requested_tools[0]])
        self.assertTrue(any("Programmatic Tool Calling" in message.content
                            for message in provider.requests[0]))

    async def test_presets_complete_through_run_task_case_and_batch(self):
        for name, variant in EVALUATION_VARIANTS.items():
            with self.subTest(stage="run_task", variant=name), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "task"
                report = await run_task(
                    TASK, Workspace(), FakeProvider([[TokenUsage(10, 1, 11), Finish()]]),
                    TARGET, output, source={}, code_commit="fixture", policy=POLICY,
                    variant=variant,
                )
                self.assertEqual(report["status"], "completed")
                self.assertEqual(report["variant"], variant.record())
            with self.subTest(stage="run_case", variant=name), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "case"
                report = await run_case(
                    TASK, Workspace, FakeProvider([[Finish()]]), TARGET, output,
                    policy=POLICY, source={}, code_commit="fixture", variant=variant,
                )
                self.assertEqual(report["status"], "completed")
                identity = read_record(output / "case.json")["identity"]
                self.assertEqual(identity["variant"], variant.record())
            with self.subTest(stage="run_batch", variant=name), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "batch"
                report = await run_batch(
                    [TASK], Workspace, FakeProvider([[Finish()]]), TARGET, FakeGrader(), output,
                    policy=POLICY, source={}, code_commit="fixture", grading_data_sha256="pinned",
                    gold_preflight=False, variant=variant,
                )
                self.assertEqual(report["execution_counts"], {"completed": 1})
                identity = read_record(output / "batch.json")["identity"]
                self.assertEqual(identity["variant"], variant.record())


class IdentityIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_variant_none_keeps_legacy_identity_and_cross_group_resume_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy = root / "legacy"
            await run_case(TASK, Workspace, FakeProvider([[Finish()]]), TARGET, legacy,
                           policy=POLICY, source={}, code_commit="fixture")
            legacy_identity = read_record(legacy / "case.json")["identity"]
            self.assertNotIn("variant", legacy_identity)
            self.assertEqual(legacy_identity["history"], "base-only")

            group = root / "g1"
            await run_case(TASK, Workspace, FakeProvider([[Finish()]]), TARGET, group,
                           policy=POLICY, source={}, code_commit="fixture",
                           variant=EVALUATION_VARIANTS["g1_cache_friendly"])
            with self.assertRaisesRegex(ValueError, "identity changed"):
                await run_case(TASK, Workspace, FakeProvider([]), TARGET, group,
                               policy=POLICY, source={}, code_commit="fixture", resume=True,
                               variant=EVALUATION_VARIANTS["g2_sliding_budget"])

            batch = root / "batch"
            await run_batch([TASK], Workspace, FakeProvider([[Finish()]]), TARGET, FakeGrader(),
                            batch, policy=POLICY, source={}, code_commit="fixture",
                            grading_data_sha256="pinned", gold_preflight=False)
            self.assertNotIn("variant", read_record(batch / "batch.json")["identity"])
            with self.assertRaisesRegex(ValueError, "batch selection/configuration/code changed"):
                await run_batch([TASK], Workspace, FakeProvider([]), TARGET, FakeGrader(),
                                batch, policy=POLICY, source={}, code_commit="fixture",
                                grading_data_sha256="pinned", gold_preflight=False,
                                resume=True, variant=EVALUATION_VARIANTS["g4_observation_masking"])


class CompactionBillingTests(unittest.IsolatedAsyncioTestCase):
    async def test_summary_request_is_recorded_and_billed_through_the_same_provider(self):
        variant = EvaluationVariant(
            "test_auto_compaction", feedback_placement="late_only_tail",
            context_mode="auto_compaction", compaction_token_threshold=1,
            compaction_keep_recent_turns=1,
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first"
            completed = await run_task(
                TASK, Workspace(), FakeProvider([[TokenUsage(5, 1, 6, 2), TextDelta("attempt one"), Finish()]]),
                TARGET, first, source={}, code_commit="fixture", policy=POLICY,
            )
            self.assertEqual(completed["status"], "completed")

            second = root / "second"
            raw = FakeProvider([
                [ToolCall("call", "bash", {"command": "fix"}), TokenUsage(20, 2, 22, 5), Finish("tool_calls")],
                [TokenUsage(100, 10, 110, 40), TextDelta("## Goal\nSynthetic summary"), Finish()],
                [TokenUsage(30, 3, 33, 10), TextDelta("done"), Finish()],
            ])
            report = await run_task(
                TASK, Workspace(), raw, TARGET, second, source={}, code_commit="fixture",
                policy=POLICY, resume_from=first, variant=variant,
            )
            self.assertEqual(report["status"], "completed")
            self.assertEqual(report["reported_usage"],
                             {"input_tokens": 150, "output_tokens": 15,
                              "cached_input_tokens": 55, "total_tokens": 165})

            requests = await FileModelRequestStore(second / "requests").read_requests()
            summaries = [request for request in requests if request.context.purpose == "compaction"]
            self.assertEqual(len(summaries), 1)
            self.assertEqual(len(requests), 3)
            serialized = summaries[0].messages[-1].content
            self.assertIn("[User]", serialized)
            self.assertIn("attempt one", serialized)

            trace = [json.loads(line) for line in (second / "trace.jsonl").read_text(encoding="utf-8").splitlines()]
            billed = [event for event in trace if event["kind"] == "model_usage"
                      and event["request_id"] == summaries[0].context.request_id]
            self.assertEqual(len(billed), 1)
            self.assertEqual(billed[0]["payload"]["input_tokens"], 100)
            self.assertEqual(billed[0]["payload"]["output_tokens"], 10)


if __name__ == "__main__":
    unittest.main()
