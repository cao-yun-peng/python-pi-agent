"""Offline unit and integration tests for P0.7 SWE-bench repair runner, shadow grading, and recipe metrics."""

from __future__ import annotations

import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from typing import Any
import unittest

from pi_agent_py.api import (
    AgentComponents,
    DeclaredSideEffectGate,
    Finish,
    JsonlSessionStore,
    ModelRequestTarget,
    StaticApprovalPolicy,
    TextDelta,
    TokenUsage,
    ToolCall,
    ToolDefinition,
    ToolExecutionContext,
    ToolOutput,
)
from pi_agent_py.application.evaluation.batch import GradeResult, run_batch
from pi_agent_py.application.evaluation.compare import compare_batches
from pi_agent_py.application.evaluation.config import (
    BudgetConfig,
    ContextConfig,
    EvalConfig,
    REPAIR_VARIANTS,
    RepairEvalConfig,
)
from pi_agent_py.application.evaluation.docker import CodingTask
from pi_agent_py.application.inspection import load_case_trajectory_inspection
from pi_agent_py.application.repair import (
    RepairBudgetTracker,
    RepairTicket,
    State,
    replay,
)
from pi_agent_py.application.repair.executor import (
    SessionRepairExecutor,
    ToolPolicyDenied,
)
from pi_agent_py.application.repair.swebench_runner import run_repair_task
from pi_agent_py.domain import (
    JSONObject,
    ShellCollectedOutput,
    ShellExecRequest,
    ShellExecSpec,
    ShellRunResult,
)
from pi_agent_py.testing import FakeProvider
from pi_agent_py.tools.function import FunctionTool

BASE = "b40a0f4e33823e6d0f341f7e8684e359a99060d1"
REPORT_SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "evaluation/recipes/qianwen-swebench/report.py"
)


def _task(instance_id: str = "marshmallow-code__marshmallow-1359") -> CodingTask:
    return CodingTask(
        instance_id=instance_id,
        repo="marshmallow-code/marshmallow",
        base_commit=BASE,
        problem_statement="DateTime nested in List fails to read schema.opts.",
        image="swebench/fake:latest",
    )


def _shell_result(stdout: str = "", stderr: str = "", exit_code: int = 0) -> ShellRunResult:
    return ShellRunResult(
        exit_code=exit_code,
        signal=None,
        timed_out=False,
        cancelled=False,
        timeout_seconds=30.0,
        stdout=ShellCollectedOutput(text=stdout, truncated=False),
        stderr=ShellCollectedOutput(text=stderr, truncated=False),
    )


class _FakeSweEnv:
    """In-memory TaskEnvironment supporting git rev-parse, edit, patch export, and verify."""

    def __init__(self, *, initial_patch: str = "") -> None:
        self.patch = initial_patch
        self.closed = False
        self.verify_run_count = 0

    async def start(self, task: CodingTask) -> str:
        return "sha256:fake-swebench-image"

    def resolve(self, request: ShellExecRequest) -> ShellExecSpec:
        return ShellExecSpec(
            command=request.command,
            workdir="/testbed",
            timeout_seconds=request.timeout_seconds or 30,
        )

    async def execute(self, spec: ShellExecSpec) -> ShellRunResult:
        cmd = spec.command
        if cmd.strip() == "git rev-parse HEAD":
            return _shell_result(BASE + "\n")
        # ContainerFileTool / AssertionVerifier invoke `python -c ...`
        if "python -c" in cmd and "edit" in cmd:
            self.patch = (
                "diff --git a/src/marshmallow/fields.py b/src/marshmallow/fields.py\n"
                "--- a/src/marshmallow/fields.py\n"
                "+++ b/src/marshmallow/fields.py\n"
                "@@ -1,1 +1,1 @@\n"
                "-    or getattr(schema.opts, self.SCHEMA_OPTS_VAR_NAME)\n"
                "+    or getattr(self.root.opts, self.SCHEMA_OPTS_VAR_NAME)\n"
            )
            payload = {
                "ok": True,
                "path": "src/marshmallow/fields.py",
                "version": "sha256:" + "1" * 64,
                "bytes_written": 64,
                "created": False,
                "diff": self.patch,
                "diff_truncated": False,
            }
            return _shell_result(json.dumps(payload))
        if "python -c" in cmd and "read" in cmd:
            payload = {
                "ok": True,
                "path": "src/marshmallow/fields.py",
                "content": "or getattr(schema.opts, self.SCHEMA_OPTS_VAR_NAME)\n",
                "version": "sha256:" + "0" * 64,
                "start_line": 1,
                "end_line": 1,
                "total_lines": 1,
                "eof": True,
                "truncated": False,
            }
            return _shell_result(json.dumps(payload))
        # AssertionVerifier runs baseline (self.patch == "") -> fail, then patched -> pass.
        if "_PI_ASSERTION_RESULT_" in cmd or "pytest" in cmd or "assert" in cmd:
            self.verify_run_count += 1
            if not self.patch:
                return _shell_result(
                    stdout='_PI_ASSERTION_RESULT_{"script_completed": false, "error_type": "AssertionError"}\n',
                    exit_code=1,
                )
            return _shell_result(
                stdout='_PI_ASSERTION_RESULT_{"passed": true, "assertions_executed": 1}\n',
                exit_code=0,
            )
        return _shell_result(stdout="ok\n", exit_code=0)

    async def export_patch(self) -> str:
        return self.patch

    async def restore_patch(self, patch: str) -> None:
        self.patch = patch

    async def close(self) -> None:
        self.closed = True


class Slice1SeamAndBugfixTests(unittest.IsolatedAsyncioTestCase):
    def test_ticket_id_accepts_dotted_and_long_swebench_ids(self) -> None:
        dotted = "jaraco.functools__jaraco.functools-123"
        long_id = "org__repo-" + "1" * 180
        for tid in (dotted, long_id):
            ticket = RepairTicket(tid, "Fix bug", BASE, ("Fix it",))
            self.assertEqual(ticket.ticket_id, tid)
        with self.assertRaises(ValueError):
            RepairTicket("a" * 201, "Fix bug", BASE, ("Fix it",))
        with self.assertRaises(ValueError):
            RepairTicket("bad/id", "Fix bug", BASE, ("Fix it",))

    def test_eval_config_optional_repair_preserves_legacy_record_shape(self) -> None:
        with TemporaryDirectory() as tmp:
            legacy = Path(tmp) / "legacy.yaml"
            legacy.write_text("budget:\n  max_requests: 12\n", encoding="utf-8")
            cfg = EvalConfig.from_yaml(legacy)
            self.assertIsNone(cfg.repair)
            self.assertNotIn("repair", cfg.record())

            with_repair = Path(tmp) / "repair.yaml"
            with_repair.write_text(
                "repair:\n  max_rework_rounds: 1\n  enable_fresh_verifier: true\n",
                encoding="utf-8",
            )
            cfg2 = EvalConfig.from_yaml(with_repair)
            self.assertEqual(
                cfg2.repair,
                RepairEvalConfig(max_rework_rounds=1, enable_fresh_verifier=True),
            )
            self.assertIn("repair", cfg2.record())

    async def test_bash_error_text_does_not_falsely_abort_while_non_bash_policy_denies(
        self,
    ) -> None:
        async def fake_bash(
            arguments: JSONObject, context: ToolExecutionContext
        ) -> ToolOutput:
            del arguments, context
            return ToolOutput(
                "FAILED test_permission_denied: timed out; execution failed; unavailable",
                {"exit_code": 1},
                is_error=True,
            )

        bash_tool = FunctionTool(
            ToolDefinition(
                name="bash",
                description="Run bash command",
                input_schema={"type": "object", "properties": {"command": {"type": "string"}}},
                side_effects="write",
                requires_approval=False,
            ),
            fake_bash,
        )

        class _StaticPatchSource:
            async def export_patch(self) -> str:
                return "+fixed\n"

        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            ticket = RepairTicket("BUG-001", "Fix", BASE, ("Pass",))
            budget = RepairBudgetTracker(ticket)
            store = JsonlSessionStore(out / "session.jsonl")
            components = AgentComponents(
                provider=FakeProvider(
                    [
                        [ToolCall("b1", "bash", {"command": "pytest"}), Finish("tool_calls")],
                        [TextDelta("Done"), Finish("stop")],
                    ]
                ),
                tools=(bash_tool,),
                approval_policy=StaticApprovalPolicy(True),
                execution_gate=DeclaredSideEffectGate(
                    allowed_side_effects=("write",), allowed_tools=("bash",)
                ),
            )
            async with SessionRepairExecutor.budgeted(
                components, _StaticPatchSource(), out, budget, session_store=store
            ) as executor:
                diff = await executor.repair("Run tests")
            self.assertEqual(diff, "+fixed\n")
            self.assertTrue((out / "session.jsonl").is_file())

        # Non-bash tool with permission_denied code MUST still raise ToolPolicyDenied.
        async def denied_edit(
            arguments: JSONObject, context: ToolExecutionContext
        ) -> ToolOutput:
            del arguments, context
            return ToolOutput(
                "permission denied", {"code": "permission_denied"}, is_error=True
            )

        edit_tool = FunctionTool(
            ToolDefinition(
                name="edit",
                description="Edit file",
                input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
                side_effects="write",
                requires_approval=False,
            ),
            denied_edit,
        )
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            ticket = RepairTicket("BUG-002", "Fix", BASE, ("Pass",))
            budget = RepairBudgetTracker(ticket)
            components = AgentComponents(
                provider=FakeProvider(
                    [
                        [ToolCall("e1", "edit", {"path": "tests/t.py"}), Finish("tool_calls")],
                        [TextDelta("Done"), Finish("stop")],
                    ]
                ),
                tools=(edit_tool,),
                approval_policy=StaticApprovalPolicy(True),
                execution_gate=DeclaredSideEffectGate(
                    allowed_side_effects=("write",), allowed_tools=("edit",)
                ),
            )
            async with SessionRepairExecutor.budgeted(
                components, _StaticPatchSource(), out, budget
            ) as executor:
                with self.assertRaises(ToolPolicyDenied):
                    await executor.repair("Edit protected file")


class Slice2SweBenchRepairRunnerTests(unittest.IsolatedAsyncioTestCase):
    async def test_r1_gate_only_reworks_on_missing_verify_and_supports_trajectory_inspection(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "case-r1"
            task = _task()
            env = _FakeSweEnv()
            target = ModelRequestTarget("fake", "fake-coder")

            # Attempt 1: edits file without calling verify -> gate rejects and requests verify.
            # Attempt 2: calls verify (baseline red, patch green) -> gate passes -> READY_FOR_REVIEW.
            provider = FakeProvider(
                [
                    [
                        ToolCall(
                            "e1",
                            "edit",
                            {
                                "path": "src/marshmallow/fields.py",
                                "expected_sha256": "0" * 64,
                                "old_text": "schema.opts",
                                "new_text": "self.root.opts",
                            },
                        ),
                        Finish("tool_calls"),
                    ],
                    [TokenUsage(100, 20, 120), TextDelta("Submitted v1"), Finish("stop")],
                    [
                        ToolCall(
                            "v1",
                            "verify",
                            {"script": "assert True"},
                        ),
                        Finish("tool_calls"),
                    ],
                    [TokenUsage(120, 25, 145), TextDelta("Verified v2"), Finish("stop")],
                ]
            )
            report = await run_repair_task(
                task,
                env,
                provider,
                target,
                output,
                source={"dataset": "swebench-lite"},
                code_commit="deadbeef",
                budget=BudgetConfig(max_requests=10, timeout_seconds=120),
                context_config=ContextConfig(name="r1_gate_only"),
                environment_factory=lambda: _FakeSweEnv(),
                repair_config=REPAIR_VARIANTS["r1_gate_only"],
            )
            self.assertEqual(report["status"], "completed", msg=repr(report))
            self.assertEqual(report["repair_state"], State.READY_FOR_REVIEW.value)
            self.assertTrue(report["repair_accepted"])
            self.assertTrue(report["prior_gate_rejection"])
            self.assertEqual(report["verifier_requests"], 0)
            self.assertFalse(report["empty_patch"])
            self.assertTrue((output / "patch.diff").is_file())
            self.assertTrue((output / "predictions.jsonl").is_file())

            # Workflow honestly records reproduction_unavailable (never reproduced).
            final_event = replay(output / "workflow.jsonl")
            self.assertEqual(final_event.state, State.READY_FOR_REVIEW)
            reasons = [
                json.loads(line)["reason"]
                for line in (output / "workflow.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertIn("reproduction_unavailable", reasons)
            self.assertNotIn("reproduced", reasons)

            # Persisted session.jsonl + requests/ load cleanly in offline trajectory inspector.
            loaded = await load_case_trajectory_inspection(output)
            self.assertGreaterEqual(len(loaded.inspection.turns), 2)

    async def test_r2_shadow_grading_exports_patch_on_false_reject_and_compares_with_g1(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = _task()
            target = ModelRequestTarget("fake", "fake-coder")

            class _PassingGrader:
                async def evaluate(
                    self, t: CodingTask, prediction: Path | None, out: Path, *, gold: bool = False
                ) -> GradeResult:
                    del t, gold
                    out.mkdir(parents=True, exist_ok=True)
                    resolved = prediction is not None and prediction.is_file()
                    return GradeResult("graded" if resolved else "no_prediction", resolved, str(out), resolved)

            # 1. Run r2_fresh_verifier where verifier rejects on attempt 1 (max_rework_rounds=0)
            #    Shadow grading MUST still submit the clean patch to OfficialGrader!
            r2_provider = FakeProvider(
                [
                    [
                        ToolCall(
                            "e1",
                            "edit",
                            {
                                "path": "src/marshmallow/fields.py",
                                "expected_sha256": "0" * 64,
                                "old_text": "schema.opts",
                                "new_text": "self.root.opts",
                            },
                        ),
                        Finish("tool_calls"),
                    ],
                    [
                        ToolCall("v1", "verify", {"script": "assert True"}),
                        Finish("tool_calls"),
                    ],
                    [TokenUsage(80, 20, 100), TextDelta("Done"), Finish("stop")],
                    # Verifier falsely rejects the valid patch:
                    [
                        TokenUsage(40, 15, 55),
                        TextDelta(
                            json.dumps(
                                {
                                    "accepted": False,
                                    "review_ready": False,
                                    "defects": ["False alarm on formatting"],
                                    "summary": "Rejected",
                                }
                            )
                        ),
                        Finish("stop"),
                    ],
                ]
            )

            async def r2_runner(*args: Any, **kwargs: Any) -> dict[str, object]:
                return await run_repair_task(
                    *args,
                    **kwargs,
                    repair_config=RepairEvalConfig(
                        max_rework_rounds=0, enable_fresh_verifier=True
                    ),
                )

            r2_dir = root / "arm-r2"
            r2_batch = await run_batch(
                [task],
                lambda: _FakeSweEnv(),
                r2_provider,
                target,
                _PassingGrader(),
                r2_dir,
                budget=BudgetConfig(max_requests=10, timeout_seconds=120),
                context_config=ContextConfig(name="r2_fresh_verifier"),
                source={"dataset": "swebench-lite"},
                code_commit="deadbeef",
                grading_data_sha256="c" * 64,
                task_runner=r2_runner,
            )
            r2_row = r2_batch["rows"][task.instance_id]
            self.assertTrue(r2_row["resolved"], msg=repr(r2_row))
            case_report = json.loads(
                (Path(r2_row["case_path"]) / "report.json").read_text(encoding="utf-8")
            )
            # Repair blocked it, yet Shadow Grading proved the patch resolved the official test!
            self.assertFalse(case_report["repair_accepted"])
            self.assertEqual(case_report["repair_state"], State.REJECTED.value)
            self.assertEqual(case_report["verifier_requests"], 1)

            # 2. Run a paired g1 baseline arm and verify compare_batches() pairs them cleanly.
            g1_dir = root / "arm-g1"

            async def g1_stub_runner(
                t: CodingTask,
                env: Any,
                prov: Any,
                tgt: ModelRequestTarget,
                out: Path,
                **kw: Any,
            ) -> dict[str, object]:
                del env, prov, tgt, kw
                out.mkdir(parents=True, exist_ok=True)
                (out / "predictions.jsonl").write_text(
                    json.dumps({"instance_id": t.instance_id, "model_patch": "+x\n"}) + "\n",
                    encoding="utf-8",
                )
                return {"status": "completed", "empty_patch": False, "consumed_requests": 2}

            await run_batch(
                [task],
                lambda: _FakeSweEnv(),
                FakeProvider([]),
                target,
                _PassingGrader(),
                g1_dir,
                budget=BudgetConfig(max_requests=10, timeout_seconds=120),
                context_config=ContextConfig(name="g1_cache_friendly"),
                source={"dataset": "swebench-lite"},
                code_commit="deadbeef",
                grading_data_sha256="c" * 64,
                task_runner=g1_stub_runner,
            )
            comparison = compare_batches(
                [("g1", g1_dir), ("r2", r2_dir)], baseline="g1"
            )
            self.assertEqual(comparison["task_count"], 1)
            self.assertEqual(comparison["deltas"]["r2"]["resolved_delta"], 0)

    def test_recipe_report_computes_2x2_confusion_matrix_and_role_share(self) -> None:
        with TemporaryDirectory() as tmp:
            exp = Path(tmp) / "exp"
            exp.mkdir()
            (exp / "report.py").write_text(
                REPORT_SCRIPT.read_text(encoding="utf-8"), encoding="utf-8"
            )
            instances = ["i1", "i2", "i3", "i4"]
            (exp / "selection.json").write_text(
                json.dumps(
                    {
                        "code_commit": "deadbeef",
                        "source": {"revision": "rev1"},
                        "max_tokens": 4096,
                        "selected": [{"instance_id": i} for i in instances],
                    }
                ),
                encoding="utf-8",
            )
            (exp / "policy.json").write_text(
                json.dumps(
                    {
                        "max_requests": 20,
                        "timeout_seconds": 600,
                        "verification_timeout_seconds": 120,
                    }
                ),
                encoding="utf-8",
            )
            # 4 rows covering all 4 cells of the 2x2 matrix:
            # i1: accepted + resolved + prior_gate_rejection (recovered!)
            # i2: accepted + unresolved (false accept)
            # i3: blocked + resolved (false reject)
            # i4: blocked + unresolved (true reject)
            specs = [
                ("i1", True, True, True),
                ("i2", True, False, False),
                ("i3", False, True, False),
                ("i4", False, False, False),
            ]
            rows = {}
            for idx, (iid, accepted, resolved, prior) in enumerate(specs, 1):
                rows[iid] = {
                    "index": idx,
                    "instance_id": iid,
                    "execution_status": "completed",
                    "grade_status": "graded",
                    "tests_executed": True,
                    "resolved": resolved,
                    "gold_passed": True,
                    "finished": True,
                    "repair_accepted": accepted,
                    "prior_gate_rejection": prior,
                    "role_requests": {"builder": 4, "verifier": 1, "compaction": 0},
                }
            (exp / "summary.json").write_text(
                json.dumps(
                    {
                        "status": "finished",
                        "finished_instances": 4,
                        "resolved_instances": 2,
                        "prior_calibration_accounted_cny": 0.0,
                        "formal_cost_accounting": {"budget_accounted_cny": 0.1},
                        "rows": rows,
                    }
                ),
                encoding="utf-8",
            )
            runpy.run_path(str(exp / "report.py"))
            analysis = json.loads((exp / "analysis.json").read_text(encoding="utf-8"))
            repair = analysis["summary"]["repair"]
            self.assertEqual(
                repair["confusion_matrix"],
                {
                    "accepted": {"resolved": 1, "unresolved": 1},
                    "blocked": {"resolved": 1, "unresolved": 1},
                },
            )
            self.assertEqual(repair["true_rejects"], 1)
            self.assertEqual(repair["false_rejects"], 1)
            self.assertEqual(repair["false_accepts"], 1)
            self.assertEqual(repair["resolved_after_rework"], 1)
            self.assertEqual(repair["false_reject_rate"], 0.5)
            self.assertEqual(repair["false_accept_rate"], 0.5)
            self.assertEqual(repair["role_requests"], {"builder": 16, "verifier": 4, "compaction": 0})
            self.assertAlmostEqual(repair["role_request_share"]["verifier"], 0.2)
            report_txt = (exp / "REPORT.txt").read_text(encoding="utf-8")
            self.assertIn("Repair | Official Resolved | Official Unresolved", report_txt)

    async def test_r1_repeated_unverified_patch_still_stops_and_exports_shadow_patch(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "case-repeated"
            task = _task()
            env = _FakeSweEnv()
            target = ModelRequestTarget("fake", "fake-coder")

            # Builder edits once, ignores the verify feedback, and resubmits the same unverified patch.
            provider = FakeProvider(
                [
                    [
                        ToolCall(
                            "e1",
                            "edit",
                            {
                                "path": "src/marshmallow/fields.py",
                                "expected_sha256": "0" * 64,
                                "old_text": "schema.opts",
                                "new_text": "self.root.opts",
                            },
                        ),
                        Finish("tool_calls"),
                    ],
                    [TokenUsage(50, 10, 60), TextDelta("Submitted v1"), Finish("stop")],
                    [TokenUsage(60, 10, 70), TextDelta("Still no verify"), Finish("stop")],
                ]
            )
            report = await run_repair_task(
                task,
                env,
                provider,
                target,
                output,
                source={"dataset": "swebench-lite"},
                code_commit="deadbeef",
                budget=BudgetConfig(max_requests=10, timeout_seconds=120),
                context_config=ContextConfig(name="r1_gate_only"),
                environment_factory=lambda: _FakeSweEnv(),
                repair_config=REPAIR_VARIANTS["r1_gate_only"],
            )
            self.assertEqual(report["status"], "completed", msg=repr(report))
            self.assertEqual(report["repair_state"], State.REJECTED.value)
            self.assertEqual(report["repair_reason"], "repeated_patch")
            self.assertFalse(report["repair_accepted"])
            # Even when rejected for repeated unverified patch, shadow grading exports the clean patch.
            self.assertFalse(report["empty_patch"])
            self.assertTrue((output / "patch.diff").is_file())
            self.assertTrue((output / "predictions.jsonl").is_file())
