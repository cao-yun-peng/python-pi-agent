"""Offline unit and integration tests for P0.4 isolated fresh-context review and shared budgets."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest

from pi_agent_py.api import (
    AgentComponents,
    CompactionComponents,
    DeclaredSideEffectGate,
    EditTool,
    Finish,
    Message,
    ModelCompactionStrategy,
    ReadTool,
    StaticApprovalPolicy,
    TextDelta,
    TokenThresholdCompactionPolicy,
    ToolCall,
)
from pi_agent_py.application.repair import (
    FreshVerifierReviewer,
    LocalPythonTestRunner,
    PatchCandidate,
    RepairBudgetTracker,
    RepairTicket,
    RepairWorkflow,
    State,
    TestEvidence,
    replay,
)
from pi_agent_py.application.repair.executor import SessionRepairExecutor
from pi_agent_py.application.repair.git_workspace import temporary_parser_repo
from pi_agent_py.application.repair.review import evidence_summary
from pi_agent_py.testing import (
    FakeCompactionStrategy,
    FakeProvider,
    WaitUntilCancelled,
)

DEMO_75 = Path(__file__).resolve().parents[1] / "examples/75_local_red_green.py"
GOOD_VERDICT = json.dumps(
    {"accepted": True, "review_ready": True, "defects": [], "summary": "OK"}
)


def _ticket(base_commit: str, **overrides: object) -> RepairTicket:
    kwargs: dict[str, object] = {
        "ticket_id": "BUG-001",
        "problem": "normalize(None) raises AttributeError",
        "base_commit": base_commit,
        "criteria": (
            "Return empty text for None",
            "Preserve stripping of all whitespace",
        ),
        "allowed_paths": ("src/",),
        "protected_paths": ("tests/",),
        "acceptance_profile": "parser-v1",
        "max_model_requests": 30,
    }
    kwargs.update(overrides)
    return RepairTicket(**kwargs)  # type: ignore[arg-type]


def _good_src_diff() -> str:
    return (
        "diff --git a/src/parser.py b/src/parser.py\n"
        "--- a/src/parser.py\n"
        "+++ b/src/parser.py\n"
        "@@ -1,2 +1,4 @@\n"
        " def normalize(value):\n"
        "+    if value is None:\n"
        "+        return ''\n"
        "     return value.strip()\n"
    )


class FreshReviewUnitTests(unittest.IsolatedAsyncioTestCase):
    async def test_reviewer_rejects_mismatched_patch_digest_or_task_prompt(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp)
            ticket = _ticket("a" * 40)
            budget = RepairBudgetTracker(ticket)
            reviewer = FreshVerifierReviewer(FakeProvider([]), output, budget)
            patch = PatchCandidate.from_diff(1, _good_src_diff())
            tests = TestEvidence(
                patch.sha256,
                3,
                True,
                base_commit=ticket.base_commit,
                suite_sha256="b" * 64,
                phase="verify",
                outcome="passed",
                passed_count=3,
                failed_count=0,
                skipped_count=0,
                exit_code=0,
            )
            evidence = evidence_summary(patch, tests)
            with self.assertRaises(ValueError):
                await reviewer.verify(
                    task_description=ticket.prompt,
                    patch=_good_src_diff() + "\n",
                    deterministic_evidence=evidence,
                )
            with self.assertRaises(ValueError):
                await reviewer.verify(
                    task_description="wrong prompt",
                    patch=patch.diff,
                    deterministic_evidence=evidence,
                )
            self.assertEqual(budget.used, 0)

    def test_budget_binding_and_workflow_ownership_guards(self) -> None:
        ticket_a = _ticket("a" * 40)
        ticket_b = _ticket("b" * 40)
        budget_a = RepairBudgetTracker(ticket_a)
        budget_b = RepairBudgetTracker(ticket_b)

        # ModelCompactionStrategy supports dispatch binding; FakeCompactionStrategy does not.
        summary_provider = FakeProvider([])
        components = AgentComponents(
            provider=FakeProvider([]),
            compaction=CompactionComponents(
                strategy=ModelCompactionStrategy(summary_provider),
                policy=TokenThresholdCompactionPolicy(100),
            ),
        )
        bound = budget_a.bind_builder(components)
        self.assertIsNot(bound.provider, components.provider)
        assert bound.compaction is not None
        assert components.compaction is not None
        self.assertIsNot(bound.compaction.strategy, components.compaction.strategy)

        unsupported = AgentComponents(
            provider=FakeProvider([]),
            compaction=CompactionComponents(strategy=FakeCompactionStrategy("sum")),
        )
        with self.assertRaises(ValueError):
            budget_a.bind_builder(unsupported)

        with TemporaryDirectory() as tmp:
            reviewer = FreshVerifierReviewer(FakeProvider([]), Path(tmp), budget_a)

            class DummyChecks:
                async def reproduce(self, ticket: RepairTicket) -> bool:
                    return True

                async def test(
                    self, ticket: RepairTicket, patch: PatchCandidate
                ) -> TestEvidence:
                    return TestEvidence(patch.sha256, 1, True)

                async def grade(
                    self, ticket: RepairTicket, patch: PatchCandidate
                ) -> TestEvidence:
                    return TestEvidence(patch.sha256, 1, True)

            async def dummy_repair(prompt: str) -> str:
                return _good_src_diff()

            with self.assertRaises(ValueError):
                RepairWorkflow(
                    dummy_repair, DummyChecks(), reviewer, budget=budget_b
                )

            workflow = RepairWorkflow(dummy_repair, DummyChecks(), reviewer)
            self.assertIs(workflow.budget, budget_a)

    async def test_workflow_rejects_budget_for_different_ticket(self) -> None:
        with TemporaryDirectory() as tmp:
            ticket_a = _ticket("a" * 40)
            ticket_b = _ticket("b" * 40)
            budget_a = RepairBudgetTracker(ticket_a)
            reviewer = FreshVerifierReviewer(FakeProvider([]), Path(tmp), budget_a)

            class DummyChecks:
                async def reproduce(self, ticket: RepairTicket) -> bool:
                    return True

                async def test(
                    self, ticket: RepairTicket, patch: PatchCandidate
                ) -> TestEvidence:
                    return TestEvidence(patch.sha256, 1, True)

                async def grade(
                    self, ticket: RepairTicket, patch: PatchCandidate
                ) -> TestEvidence:
                    return TestEvidence(patch.sha256, 1, True)

            async def dummy_repair(prompt: str) -> str:
                return _good_src_diff()

            workflow = RepairWorkflow(dummy_repair, DummyChecks(), reviewer)
            with self.assertRaises(ValueError):
                await workflow.run(ticket_b, Path(tmp) / "workflow.jsonl")


class FreshReviewIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_example_75_review_rework_loop_and_artifacts(self) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "review-rework"
            run_demo = runpy.run_path(str(DEMO_75))["run_demo"]
            result = await run_demo(output, "unittest", review_rework=True)
            self.assertEqual(
                (result.state, result.reason, result.attempt),
                (State.READY_FOR_REVIEW, "grade_passed", 2),
            )
            self.assertEqual(result, replay(output / "workflow.jsonl"))

            r1 = json.loads(
                (output / "attempts/01/review.json").read_text(encoding="utf-8")
            )
            r2 = json.loads(
                (output / "attempts/02/review.json").read_text(encoding="utf-8")
            )
            self.assertFalse(r1["accepted"])
            self.assertFalse(r1["verification_error"])
            self.assertTrue(r1["defects"])
            self.assertIn("Restore strip()", r1["defects"][0])
            self.assertEqual(r1["verifier_requests"], 1)

            self.assertTrue(r2["accepted"])
            self.assertTrue(r2["review_ready"])
            self.assertFalse(r2["verification_error"])
            self.assertEqual(r2["defects"], [])
            self.assertEqual(r2["verifier_requests"], 1)
            self.assertGreater(r2["total_model_requests"], r1["total_model_requests"])
            # Each review runs in an independent fresh session.
            self.assertNotEqual(r1["verifier_session_id"], r2["verifier_session_id"])

            first_diff = (output / "attempt-01.diff").read_bytes()
            final_diff = (output / "patch.diff").read_bytes()
            self.assertIn(b"strip(' ')", first_diff)
            self.assertNotIn(b"strip(' ')", final_diff)
            self.assertEqual(
                hashlib.sha256(first_diff).hexdigest(), r1["patch_sha256"]
            )
            self.assertEqual(
                hashlib.sha256(final_diff).hexdigest(), r2["patch_sha256"]
            )

    async def test_verifier_context_is_isolated_from_builder_history_and_logs(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "isolation"
            output.mkdir()
            async with temporary_parser_repo(multi_file=True) as repo:
                ticket = _ticket(repo.base_commit)
                budget = RepairBudgetTracker(ticket)
                secret_builder_thought = "SECRET_BUILDER_INTERNAL_MONOLOGUE_42"

                def edit_step(messages: tuple[Message, ...]):
                    meta = messages[-1].structured_content
                    assert isinstance(meta, dict)
                    return [
                        ToolCall(
                            "e1",
                            "edit",
                            {
                                "path": "src/parser.py",
                                "expected_version": meta["version"],
                                "old_text": "    return value.strip()",
                                "new_text": "    if value is None:\n        return ''\n    return value.strip()",
                            },
                        ),
                        Finish("tool_calls"),
                    ]

                builder_provider = FakeProvider(
                    [
                        [
                            ToolCall("r1", "read", {"path": "src/parser.py"}),
                            Finish("tool_calls"),
                        ],
                        edit_step,
                        [TextDelta(secret_builder_thought), Finish("stop")],
                    ]
                )
                verifier_provider = FakeProvider(
                    [[TextDelta(GOOD_VERDICT), Finish("stop")]]
                )
                components = AgentComponents(
                    provider=builder_provider,
                    tools=(ReadTool(repo), EditTool(repo)),
                    approval_policy=StaticApprovalPolicy(True),
                    execution_gate=DeclaredSideEffectGate(
                        allowed_side_effects=("read", "write")
                    ),
                )
                reviewer = FreshVerifierReviewer(verifier_provider, output, budget)
                checks = LocalPythonTestRunner(repo, output)
                async with SessionRepairExecutor.budgeted(
                    components, repo, output, budget
                ) as executor:
                    result = await RepairWorkflow(
                        executor.repair, checks, reviewer, budget=budget
                    ).run(ticket, output / "workflow.jsonl")
                self.assertEqual(result.state, State.READY_FOR_REVIEW)
                self.assertEqual(len(verifier_provider.requests), 1)
                verifier_prompt = "\n".join(
                    m.content for m in verifier_provider.requests[0]
                )
                self.assertNotIn(secret_builder_thought, verifier_prompt)
                self.assertNotIn(str(tmp), verifier_prompt)
                self.assertNotIn("test_none_input", verifier_prompt)
                self.assertIn("if value is None:", verifier_prompt)
                self.assertEqual(budget.used, 4)

    async def test_malformed_and_inconsistent_verdicts_fail_closed_without_rework(
        self,
    ) -> None:
        bad_payloads = {
            "non_json": "LGTM, ship it!",
            "accepted_with_defects": json.dumps(
                {
                    "accepted": True,
                    "review_ready": True,
                    "defects": ["leftover bug"],
                    "summary": "contradictory",
                }
            ),
            "rejected_without_defects": json.dumps(
                {
                    "accepted": False,
                    "review_ready": False,
                    "defects": [],
                    "summary": "missing defects",
                }
            ),
            "rejected_but_review_ready": json.dumps(
                {
                    "accepted": False,
                    "review_ready": True,
                    "defects": ["bug"],
                    "summary": "contradictory readiness",
                }
            ),
            "blank_defect": json.dumps(
                {
                    "accepted": False,
                    "review_ready": False,
                    "defects": ["   "],
                    "summary": "empty defect string",
                }
            ),
        }
        for label, payload in bad_payloads.items():
            with self.subTest(case=label):
                with TemporaryDirectory() as tmp:
                    output = Path(tmp)
                    async with temporary_parser_repo(multi_file=True) as repo:
                        ticket = _ticket(repo.base_commit)
                        budget = RepairBudgetTracker(ticket)
                        repair_calls = 0

                        async def repair(prompt: str) -> str:
                            nonlocal repair_calls
                            repair_calls += 1
                            return _good_src_diff()

                        reviewer = FreshVerifierReviewer(
                            FakeProvider([[TextDelta(payload), Finish("stop")]]),
                            output,
                            budget,
                        )
                        checks = LocalPythonTestRunner(repo, output)
                        result = await RepairWorkflow(
                            repair, checks, reviewer, budget=budget
                        ).run(ticket, output / "workflow.jsonl")
                        self.assertEqual(result.state, State.VERIFIER_ERROR)
                        self.assertEqual(repair_calls, 1)
                        saved = json.loads(
                            (output / "attempts/01/review.json").read_text(
                                encoding="utf-8"
                            )
                        )
                        self.assertTrue(saved["verification_error"])
                        self.assertFalse(saved["accepted"])

    async def test_shared_budget_exhausted_during_review_vs_per_review_limit(
        self,
    ) -> None:
        # 1. Global ticket budget runs out right when Verifier dispatches -> BUDGET_EXHAUSTED
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "global-budget"
            run_demo = runpy.run_path(str(DEMO_75))["run_demo"]
            # Builder takes 3 requests (read, edit, stop) for attempt 1; 4th is Verifier.
            result = await run_demo(
                output, "unittest", review_rework=True, max_model_requests=3
            )
            self.assertEqual(result.state, State.BUDGET_EXHAUSTED)
            self.assertEqual(result, replay(output / "workflow.jsonl"))
            saved = json.loads(
                (output / "attempts/01/review.json").read_text(encoding="utf-8")
            )
            self.assertTrue(saved["verification_error"])
            self.assertEqual(saved["verifier_requests"], 0)
            self.assertEqual(saved["total_model_requests"], 3)

        # 2. Per-review max_model_requests=1 exhausted while global budget remains -> VERIFIER_ERROR
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "review-limit"
            output.mkdir()
            async with temporary_parser_repo(multi_file=True) as repo:
                ticket = _ticket(repo.base_commit, max_model_requests=20)
                budget = RepairBudgetTracker(ticket)

                async def repair(prompt: str) -> str:
                    return _good_src_diff()

                # Verifier tries to call a tool (takes 1 request) then needs a 2nd request -> hits per-review limit=1.
                verifier_provider = FakeProvider(
                    [
                        [
                            ToolCall("c1", "missing_tool", {}),
                            Finish("tool_calls"),
                        ],
                        [TextDelta(GOOD_VERDICT), Finish("stop")],
                    ]
                )
                reviewer = FreshVerifierReviewer(
                    verifier_provider, output, budget, max_model_requests=1
                )
                checks = LocalPythonTestRunner(repo, output)
                result = await RepairWorkflow(
                    repair, checks, reviewer, budget=budget
                ).run(ticket, output / "workflow.jsonl")
                self.assertEqual(result.state, State.VERIFIER_ERROR)
                self.assertFalse(budget.exhausted)
                saved = json.loads(
                    (output / "attempts/01/review.json").read_text(encoding="utf-8")
                )
                self.assertEqual(saved["verifier_requests"], 1)
                self.assertTrue(saved["verification_error"])

    async def test_cancellation_during_verifier_propagates_without_review_artifact(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "cancel-review"
            output.mkdir()
            async with temporary_parser_repo(multi_file=True) as repo:
                ticket = _ticket(repo.base_commit)
                budget = RepairBudgetTracker(ticket)
                verifier_provider = FakeProvider([[WaitUntilCancelled()]])

                async def repair(prompt: str) -> str:
                    return _good_src_diff()

                reviewer = FreshVerifierReviewer(
                    verifier_provider, output, budget
                )
                checks = LocalPythonTestRunner(repo, output)
                task = asyncio.create_task(
                    RepairWorkflow(repair, checks, reviewer, budget=budget).run(
                        ticket, output / "workflow.jsonl"
                    )
                )
                await asyncio.wait_for(verifier_provider.blocked.wait(), timeout=10)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertEqual(
                    replay(output / "workflow.jsonl").state, State.CANCELLED
                )
                self.assertFalse((output / "attempts/01/review.json").exists())
                self.assertFalse((output / "patch.diff").exists())
