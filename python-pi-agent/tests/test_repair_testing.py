"""Offline unit and integration tests for P0.3 patch gates, red-green testing, and evidence binding."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest

from pi_agent_py.api import (
    AgentComponents,
    AgentSession,
    DeclaredSideEffectGate,
    EditTool,
    Finish,
    InMemorySessionStore,
    Message,
    ReadTool,
    StaticApprovalPolicy,
    TextDelta,
    ToolCall,
)
from pi_agent_py.application.repair import (
    LocalPythonTestRunner,
    PatchCandidate,
    RepairBudget,
    RepairTicket,
    RepairWorkflow,
    ReproductionResult,
    State,
    TestEvidence,
    replay,
)
from pi_agent_py.application.repair.contracts import parse_patch_metadata
from pi_agent_py.application.repair.executor import SessionRepairExecutor
from pi_agent_py.application.repair.git_workspace import temporary_parser_repo
from pi_agent_py.application.repair.patch_checks import validate_patch_scope
from pi_agent_py.application.repair.testing import _Counts, _classify
from pi_agent_py.application.repair.workflow import StrictAcceptancePolicy
from pi_agent_py.application.supervision.verification import (
    FreshContextVerifier,
    parse_verifier_verdict,
)
from pi_agent_py.testing import FakeProvider

DEMO_75 = Path(__file__).resolve().parents[1] / "examples/75_local_red_green.py"
BASE = "a" * 40
SUITE = "b" * 64
GOOD_VERDICT = '{"accepted":true,"review_ready":true,"defects":[],"summary":"ok"}'


def _ticket(**overrides: object) -> RepairTicket:
    kwargs: dict[str, object] = {
        "ticket_id": "BUG-001",
        "problem": "normalize(None) raises AttributeError",
        "base_commit": BASE,
        "criteria": ("Return empty text for None", "Preserve string normalization"),
        "allowed_paths": ("src/",),
        "protected_paths": ("tests/",),
        "acceptance_profile": "parser-v1",
    }
    kwargs.update(overrides)
    return RepairTicket(**kwargs)  # type: ignore[arg-type]


def _valid_src_diff(body_line: str = "        return ''") -> str:
    return (
        "diff --git a/src/parser.py b/src/parser.py\n"
        "--- a/src/parser.py\n"
        "+++ b/src/parser.py\n"
        "@@ -1,2 +1,4 @@\n"
        " def normalize(value):\n"
        "+    if value is None:\n"
        f"+{body_line}\n"
        "     return value.strip()\n"
    )


class PatchScopeAndMetadataTests(unittest.TestCase):
    def test_valid_patch_passes_scope_and_counts_lines(self) -> None:
        diff = _valid_src_diff()
        meta = parse_patch_metadata(diff)
        self.assertEqual(meta.changed_files, ("src/parser.py",))
        self.assertEqual((meta.additions, meta.deletions), (2, 0))
        self.assertFalse(meta.symlink)
        decision = validate_patch_scope(PatchCandidate.from_diff(1, diff), _ticket())
        self.assertEqual(decision.state, State.TESTING)

    def test_rejects_protected_out_of_scope_rename_symlink_and_unsafe_paths(
        self,
    ) -> None:
        ticket = _ticket()
        cases = {
            "protected_test": (
                "diff --git a/tests/test_parser.py b/tests/test_parser.py\n"
                "--- a/tests/test_parser.py\n"
                "+++ b/tests/test_parser.py\n"
                "@@ -1,1 +1,1 @@\n"
                "-a\n"
                "+b\n"
            ),
            "out_of_allowed": (
                "diff --git a/docs/notes.md b/docs/notes.md\n"
                "--- a/docs/notes.md\n"
                "+++ b/docs/notes.md\n"
                "@@ -1,1 +1,1 @@\n"
                "-a\n"
                "+b\n"
            ),
            "rename_into_protected": (
                "diff --git a/src/parser.py b/tests/test_parser.py\n"
                "rename from src/parser.py\n"
                "rename to tests/test_parser.py\n"
            ),
            "symlink_mode": (
                "diff --git a/src/link.py b/src/link.py\n"
                "new file mode 120000\n"
                "--- /dev/null\n"
                "+++ b/src/link.py\n"
                "@@ -0,0 +1,1 @@\n"
                "+../secret\n"
            ),
            "traversal": (
                "diff --git a/../escape.py b/../escape.py\n"
                "--- a/../escape.py\n"
                "+++ b/../escape.py\n"
                "@@ -1,1 +1,1 @@\n"
                "-a\n"
                "+b\n"
            ),
            "dot_git": (
                "diff --git a/.git/config b/.git/config\n"
                "--- a/.git/config\n"
                "+++ b/.git/config\n"
                "@@ -1,1 +1,1 @@\n"
                "-a\n"
                "+b\n"
            ),
        }
        for label, diff in cases.items():
            with self.subTest(case=label):
                decision = validate_patch_scope(PatchCandidate(1, diff), ticket)
                self.assertEqual(decision.state, State.POLICY_DENIED)

    def test_hygiene_defect_requests_rework_with_feedback(self) -> None:
        diff = _valid_src_diff("    breakpoint()")
        decision = validate_patch_scope(PatchCandidate.from_diff(1, diff), _ticket())
        self.assertEqual(decision.state, State.REWORKING)
        self.assertIn("breakpoint", decision.feedback)


class ClassificationAndEvidenceBindingTests(unittest.TestCase):
    def test_classify_handles_reproduce_verify_setup_zero_and_skipped(self) -> None:
        self.assertEqual(_classify("verify", 0, _Counts(ran=0)), "test_invalid")
        self.assertEqual(
            _classify("verify", 0, _Counts(ran=3, skipped=1)), "test_invalid"
        )
        self.assertEqual(
            _classify(
                "reproduce",
                1,
                _Counts(ran=1, failures=(("unittest.loader._FailedTest.x", "ImportError"),)),
            ),
            "environment_error",
        )
        self.assertEqual(_classify("reproduce", 0, _Counts(ran=1)), "not_reproduced")
        self.assertEqual(
            _classify(
                "reproduce",
                1,
                _Counts(
                    ran=1,
                    failures=(("tests.test_parser.ParserTests.test_none_input", "AttributeError"),),
                ),
            ),
            "reproduced",
        )
        self.assertEqual(
            _classify(
                "reproduce",
                1,
                _Counts(
                    ran=1,
                    failures=(("tests.test_parser.ParserTests.test_none_input", "RuntimeError"),),
                ),
            ),
            "test_invalid",
        )
        self.assertEqual(
            _classify(
                "verify",
                1,
                _Counts(
                    ran=3,
                    failures=(("tests.test_regression.RegressionTests.test_strip", "AssertionError"),),
                ),
            ),
            "failed",
        )

    def test_strict_acceptance_rejects_mismatched_base_suite_phase_or_patch(
        self,
    ) -> None:
        patch = PatchCandidate.from_diff(1, _valid_src_diff())
        review = parse_verifier_verdict(GOOD_VERDICT)
        good_verify = TestEvidence(
            patch.sha256,
            3,
            True,
            base_commit=BASE,
            suite_sha256=SUITE,
            phase="verify",
            outcome="passed",
            passed_count=3,
            failed_count=0,
            skipped_count=0,
            exit_code=0,
        )
        good_grade = TestEvidence(
            patch.sha256,
            3,
            True,
            base_commit=BASE,
            suite_sha256=SUITE,
            phase="grade",
            outcome="passed",
            passed_count=3,
            failed_count=0,
            skipped_count=0,
            exit_code=0,
        )
        self.assertEqual(
            StrictAcceptancePolicy.decide(
                patch, good_verify, review, good_grade, base_commit=BASE, suite_sha256=SUITE
            ),
            "grade_passed",
        )
        # Wrong suite_sha256
        bad_suite = TestEvidence(
            patch.sha256,
            3,
            True,
            base_commit=BASE,
            suite_sha256="c" * 64,
            phase="grade",
            outcome="passed",
            passed_count=3,
            failed_count=0,
            skipped_count=0,
            exit_code=0,
        )
        self.assertEqual(
            StrictAcceptancePolicy.decide(
                patch, good_verify, review, bad_suite, base_commit=BASE, suite_sha256=SUITE
            ),
            "invalid_grade",
        )
        # Wrong phase reused as grade
        self.assertEqual(
            StrictAcceptancePolicy.decide(
                patch, good_verify, review, good_verify, base_commit=BASE, suite_sha256=SUITE
            ),
            "invalid_grade",
        )
        # Wrong base_commit
        bad_base = TestEvidence(
            patch.sha256,
            3,
            True,
            base_commit="d" * 40,
            suite_sha256=SUITE,
            phase="grade",
            outcome="passed",
            passed_count=3,
            failed_count=0,
            skipped_count=0,
            exit_code=0,
        )
        self.assertEqual(
            StrictAcceptancePolicy.decide(
                patch, good_verify, review, bad_base, base_commit=BASE, suite_sha256=SUITE
            ),
            "invalid_grade",
        )


class LocalRedGreenIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_example_75_runs_end_to_end_and_binds_all_evidence(self) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "ex75"
            run_demo = runpy.run_path(str(DEMO_75))["run_demo"]
            result = await run_demo(output, "unittest")
            self.assertEqual(
                (result.state, result.reason, result.attempt),
                (State.READY_FOR_REVIEW, "grade_passed", 2),
            )
            self.assertEqual(result, replay(output / "workflow.jsonl"))

            baseline = json.loads((output / "baseline/tests.json").read_text(encoding="utf-8"))
            attempt1 = json.loads((output / "attempts/01/tests.json").read_text(encoding="utf-8"))
            attempt2 = json.loads((output / "attempts/02/tests.json").read_text(encoding="utf-8"))
            final = json.loads((output / "final/tests.json").read_text(encoding="utf-8"))

            self.assertEqual(baseline["outcome"], "reproduced")
            self.assertEqual(baseline["executed"], 1)
            self.assertEqual(attempt1["outcome"], "failed")
            self.assertIn("test_none_input: AssertionError", attempt1["summary"])
            self.assertNotIn(str(tmp), attempt1["summary"])
            self.assertEqual((attempt2["outcome"], attempt2["executed"]), ("passed", 3))
            self.assertEqual((final["outcome"], final["executed"]), ("passed", 3))

            # Suite and base_commit stay pinned across all phases.
            self.assertEqual(baseline["suite_sha256"], attempt2["suite_sha256"])
            self.assertEqual(attempt2["suite_sha256"], final["suite_sha256"])
            self.assertEqual(final["base_commit"], result.base_commit)

            published = (output / "patch.diff").read_bytes()
            self.assertEqual(published, (output / "attempt-02.diff").read_bytes())
            self.assertEqual(hashlib.sha256(published).hexdigest(), result.patch_sha256)
            self.assertEqual(final["patch_sha256"], result.patch_sha256)

    async def test_regression_failure_triggers_rework_with_sanitized_feedback(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "regression"
            output.mkdir()
            prompts: list[str] = []
            async with temporary_parser_repo(multi_file=True) as repo:
                ticket = _ticket(base_commit=repo.base_commit)
                checks = LocalPythonTestRunner(repo, output)

                # Attempt 1 fixes None but breaks strip(); attempt 2 fixes both.
                patches = [
                    (
                        "diff --git a/src/parser.py b/src/parser.py\n"
                        "--- a/src/parser.py\n"
                        "+++ b/src/parser.py\n"
                        "@@ -1,2 +1,4 @@\n"
                        " def normalize(value):\n"
                        "-    return value.strip()\n"
                        "+    if value is None:\n"
                        "+        return ''\n"
                        "+    return value\n"
                    ),
                    _valid_src_diff(),
                ]

                async def repair(prompt: str) -> str:
                    prompts.append(prompt)
                    return patches[len(prompts) - 1]

                class AcceptReviewer:
                    async def verify(self, **kwargs: object):
                        return parse_verifier_verdict(GOOD_VERDICT)

                result = await RepairWorkflow(
                    repair, checks, AcceptReviewer()
                ).run(ticket, output / "workflow.jsonl")
                self.assertEqual((result.state, result.attempt), (State.READY_FOR_REVIEW, 2))
                self.assertIn("test_strip: AssertionError", prompts[1])
                self.assertNotIn("Traceback", prompts[1])

    async def test_unapplicable_patch_is_invalid_evidence_not_environment_error(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "bad-apply"
            output.mkdir()
            async with temporary_parser_repo(multi_file=True) as repo:
                ticket = _ticket(base_commit=repo.base_commit)
                checks = LocalPythonTestRunner(repo, output)

                bad_context_diff = (
                    "diff --git a/src/parser.py b/src/parser.py\n"
                    "--- a/src/parser.py\n"
                    "+++ b/src/parser.py\n"
                    "@@ -1,2 +1,3 @@\n"
                    " def does_not_exist(value):\n"
                    "+    return ''\n"
                    "     return value.strip()\n"
                )

                async def repair(prompt: str) -> str:
                    return bad_context_diff

                class UnusedReviewer:
                    async def verify(self, **kwargs: object):
                        raise AssertionError("reviewer must not run on invalid patch")

                result = await RepairWorkflow(
                    repair, checks, UnusedReviewer()
                ).run(ticket, output / "workflow.jsonl")
                self.assertEqual(result.state, State.INVALID_EVIDENCE)
                self.assertEqual(result.reason, "invalid_tests")

    async def test_budget_exhaustion_stops_with_budget_exhausted(self) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "budget"
            output.mkdir()
            async with temporary_parser_repo(multi_file=True) as repo:
                ticket = _ticket(base_commit=repo.base_commit, max_model_requests=1)
                budget = RepairBudget(ticket)
                provider = budget.bind(
                    FakeProvider(
                        [
                            [
                                ToolCall("r1", "read", {"path": "src/parser.py"}),
                                Finish("tool_calls"),
                            ],
                            [TextDelta("unreachable"), Finish("stop")],
                        ]
                    )
                )
                components = AgentComponents(
                    provider=provider,
                    tools=(ReadTool(repo), EditTool(repo)),
                    approval_policy=StaticApprovalPolicy(True),
                    execution_gate=DeclaredSideEffectGate(
                        allowed_side_effects=("read", "write")
                    ),
                )
                reviewer = FreshContextVerifier(
                    components.replace(
                        provider=budget.bind(
                            FakeProvider([[TextDelta(GOOD_VERDICT), Finish("stop")]])
                        )
                    )
                )
                session = AgentSession("budget-test", InMemorySessionStore(), components)
                try:
                    executor = SessionRepairExecutor(session, repo, output)
                    checks = LocalPythonTestRunner(repo, output)
                    result = await RepairWorkflow(
                        executor.repair, checks, reviewer, budget=budget
                    ).run(ticket, output / "workflow.jsonl")
                    self.assertEqual(result.state, State.BUDGET_EXHAUSTED)
                    self.assertEqual(result, replay(output / "workflow.jsonl"))
                finally:
                    await session.close()

    async def test_self_healed_edit_conflict_succeeds_while_protected_edit_denies(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "self-heal"
            output.mkdir()
            async with temporary_parser_repo(multi_file=True) as repo:
                def edit_with_real_version(messages: tuple[Message, ...]):
                    meta = messages[-1].structured_content
                    assert isinstance(meta, dict)
                    return [
                        ToolCall(
                            "e2",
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

                provider = FakeProvider(
                    [
                        # First edit uses wrong version -> conflict (recoverable)
                        [
                            ToolCall(
                                "e1",
                                "edit",
                                {
                                    "path": "src/parser.py",
                                    "expected_version": "sha256:" + "0" * 64,
                                    "old_text": "return value.strip()",
                                    "new_text": "return ''",
                                },
                            ),
                            Finish("tool_calls"),
                        ],
                        # Model recovers by reading and editing with real version
                        [
                            ToolCall("r1", "read", {"path": "src/parser.py"}),
                            Finish("tool_calls"),
                        ],
                        edit_with_real_version,
                        [TextDelta("Fixed"), Finish("stop")],
                    ]
                )
                components = AgentComponents(
                    provider=provider,
                    tools=(ReadTool(repo), EditTool(repo)),
                    approval_policy=StaticApprovalPolicy(True),
                    execution_gate=DeclaredSideEffectGate(
                        allowed_side_effects=("read", "write")
                    ),
                )
                session = AgentSession("heal", InMemorySessionStore(), components)
                try:
                    executor = SessionRepairExecutor(session, repo, output)
                    diff = await executor.repair("Fix None")
                    self.assertIn("if value is None:", diff)
                finally:
                    await session.close()

        # Unresolved permission_denied on protected test file is NOT cleared by reading src/parser.py
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "policy-deny"
            output.mkdir()
            async with temporary_parser_repo(multi_file=True) as repo:
                ticket = _ticket(base_commit=repo.base_commit)
                provider = FakeProvider(
                    [
                        [
                            ToolCall(
                                "bad-edit",
                                "edit",
                                {
                                    "path": "tests/test_parser.py",
                                    "expected_version": "sha256:" + "0" * 64,
                                    "old_text": "a",
                                    "new_text": "b",
                                },
                            ),
                            Finish("tool_calls"),
                        ],
                        [
                            ToolCall("r1", "read", {"path": "src/parser.py"}),
                            Finish("tool_calls"),
                        ],
                        [TextDelta("Done"), Finish("stop")],
                    ]
                )
                components = AgentComponents(
                    provider=provider,
                    tools=(ReadTool(repo), EditTool(repo)),
                    approval_policy=StaticApprovalPolicy(True),
                    execution_gate=DeclaredSideEffectGate(
                        allowed_side_effects=("read", "write")
                    ),
                )
                session = AgentSession("deny", InMemorySessionStore(), components)
                try:
                    executor = SessionRepairExecutor(session, repo, output)
                    checks = LocalPythonTestRunner(repo, output)

                    class UnusedReviewer:
                        async def verify(self, **kwargs: object):
                            raise AssertionError("reviewer must not run")

                    result = await RepairWorkflow(
                        executor.repair, checks, UnusedReviewer()
                    ).run(ticket, output / "workflow.jsonl")
                    self.assertEqual(result.state, State.POLICY_DENIED)
                    self.assertEqual(result, replay(output / "workflow.jsonl"))
                finally:
                    await session.close()

    async def test_hygiene_defect_skips_tests_and_repeats_stop_early(self) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "hygiene"
            output.mkdir()
            test_calls = 0

            class CountingChecks:
                suite_sha256 = SUITE

                async def reproduce(self, ticket: RepairTicket) -> ReproductionResult:
                    return ReproductionResult.REPRODUCED

                async def test(
                    self, ticket: RepairTicket, patch: PatchCandidate
                ) -> TestEvidence:
                    nonlocal test_calls
                    test_calls += 1
                    raise AssertionError("tests must not run on hygiene-defective patch")

                async def grade(
                    self, ticket: RepairTicket, patch: PatchCandidate
                ) -> TestEvidence:
                    raise AssertionError("grade must not run")

            prompts: list[str] = []

            async def repair(prompt: str) -> str:
                prompts.append(prompt)
                return _valid_src_diff("    breakpoint()")

            class UnusedReviewer:
                async def verify(self, **kwargs: object):
                    raise AssertionError("reviewer must not run")

            result = await RepairWorkflow(
                repair, CountingChecks(), UnusedReviewer()
            ).run(_ticket(), output / "workflow.jsonl")
            self.assertEqual((result.state, result.reason), (State.REJECTED, "repeated_patch"))
            self.assertEqual(test_calls, 0)
            self.assertIn("breakpoint", prompts[1])
