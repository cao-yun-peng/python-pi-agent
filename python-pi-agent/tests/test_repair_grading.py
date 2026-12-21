"""Offline unit and integration tests for P0.5 clean-baseline grading, SWE-bench adapter, Docker lifecycle, and artifacts."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from typing import Any
import unittest

from pi_agent_py.application.evaluation.batch import GradeResult
from pi_agent_py.application.evaluation.docker import CodingTask
from pi_agent_py.application.repair import (
    DockerRepairEnvironment,
    LocalCleanGrader,
    PatchCandidate,
    RepairArtifacts,
    RepairTicket,
    RepairWorkflow,
    ReproductionResult,
    SWEbenchGraderAdapter,
    State,
    TestEvidence,
    replay,
)
from pi_agent_py.application.repair.git_workspace import temporary_parser_repo
from pi_agent_py.application.supervision.verification import parse_verifier_verdict

DEMO_75 = Path(__file__).resolve().parents[1] / "examples/75_local_red_green.py"
GOOD_VERDICT = '{"accepted":true,"review_ready":true,"defects":[],"summary":"ok"}'
HIDDEN_ID = "test_hidden.HiddenTests.test_tabs_and_newlines"
HIDDEN_FILE = (
    b"import unittest\nfrom parser import normalize\n\n"
    b"class HiddenTests(unittest.TestCase):\n"
    b"    def test_tabs_and_newlines(self):\n"
    b"        self.assertEqual(normalize('\\t hi \\n'), 'hi')\n"
)


def _ticket(base_commit: str, **overrides: object) -> RepairTicket:
    kwargs: dict[str, object] = {
        "ticket_id": "BUG-001",
        "problem": "normalize(None) raises AttributeError",
        "base_commit": base_commit,
        "criteria": ("Return empty text for None", "Preserve all whitespace stripping"),
        "allowed_paths": ("src/",),
        "protected_paths": ("tests/",),
        "acceptance_profile": "parser-v1",
    }
    kwargs.update(overrides)
    return RepairTicket(**kwargs)  # type: ignore[arg-type]


def _patch(body: str) -> str:
    return (
        "diff --git a/src/parser.py b/src/parser.py\n"
        "--- a/src/parser.py\n"
        "+++ b/src/parser.py\n"
        "@@ -1,2 +1,4 @@\n"
        " def normalize(value):\n"
        "-    return value.strip()\n"
        f"{body}"
    )


class _AcceptReviewer:
    async def verify(self, **kwargs: object):
        return parse_verifier_verdict(GOOD_VERDICT)


class LocalCleanGraderTests(unittest.IsolatedAsyncioTestCase):
    async def test_hidden_acceptance_failure_rejects_without_rework(self) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp)
            async with temporary_parser_repo(multi_file=True) as repo:
                ticket = _ticket(repo.base_commit)
                artifacts = RepairArtifacts.create(output, ticket)
                grader = LocalCleanGrader(
                    repo,
                    artifacts.root,
                    hidden_ids=(HIDDEN_ID,),
                    hidden_files={"tests/test_hidden.py": HIDDEN_FILE},
                )
                repair_calls = 0

                async def repair(prompt: str) -> str:
                    nonlocal repair_calls
                    repair_calls += 1
                    # Passes all 3 public tests, fails hidden tabs/newlines test.
                    return _patch(
                        "+    if value is None:\n"
                        "+        return ''\n"
                        "+    return value.strip(' ')\n"
                    )

                result = await RepairWorkflow(
                    repair, grader, _AcceptReviewer()
                ).run(ticket, artifacts)
                self.assertEqual(
                    (result.state, result.reason), (State.REJECTED, "grade_failed")
                )
                # Hidden grading failure must never feed back into rework.
                self.assertEqual(repair_calls, 1)
                self.assertEqual(result, replay(artifacts.root / "workflow.jsonl"))
                grade_json = json.loads(
                    (artifacts.root / "final/grade.json").read_text(encoding="utf-8")
                )
                self.assertEqual(grade_json["outcome"], "failed")
                self.assertEqual(grade_json["executed"], 4)
                self.assertNotIn("test_tabs_and_newlines", grade_json["summary"])
                acceptance = json.loads(
                    (artifacts.root / "final/acceptance.json").read_text(encoding="utf-8")
                )
                self.assertFalse(acceptance["accepted"])

    async def test_untracked_workspace_helper_is_absent_in_clean_grade(self) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp)
            async with temporary_parser_repo(multi_file=True) as repo:
                # Pollute builder's working tree with an untracked helper module.
                (repo.root / "src" / "helper.py").write_text(
                    "def clean(v):\n    return '' if v is None else v.strip()\n",
                    encoding="utf-8",
                )
                ticket = _ticket(repo.base_commit)
                artifacts = RepairArtifacts.create(output, ticket)
                grader = LocalCleanGrader(repo, artifacts.root)

                async def repair(prompt: str) -> str:
                    return _patch(
                        "+    from helper import clean\n"
                        "+    return clean(value)\n"
                        "+    # depends on untracked file\n"
                    )

                # Even verify uses committed snapshot, so untracked helper is missing and fails cleanly.
                result = await RepairWorkflow(
                    repair, grader, _AcceptReviewer()
                ).run(ticket, artifacts)
                self.assertEqual(result.state, State.ENVIRONMENT_ERROR)

    async def test_unapplicable_patch_during_grade_is_rejected_not_env_error(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp)
            async with temporary_parser_repo(multi_file=True) as repo:
                ticket = _ticket(repo.base_commit)
                artifacts = RepairArtifacts.create(output, ticket)
                clean_grader = LocalCleanGrader(repo, artifacts.root)
                # Run reproduce once so clean_grader pins its suite digest.
                self.assertEqual(
                    await clean_grader.reproduce(ticket), ReproductionResult.REPRODUCED
                )
                bad_diff = (
                    "diff --git a/src/parser.py b/src/parser.py\n"
                    "--- a/src/parser.py\n"
                    "+++ b/src/parser.py\n"
                    "@@ -1,2 +1,3 @@\n"
                    " def wrong_context(value):\n"
                    "+    return ''\n"
                    "     return value.strip()\n"
                )

                class PassingPublicChecks:
                    suite_sha256 = clean_grader.suite_sha256

                    async def reproduce(self, t: RepairTicket) -> ReproductionResult:
                        return ReproductionResult.REPRODUCED

                    async def test(
                        self, t: RepairTicket, p: PatchCandidate
                    ) -> TestEvidence:
                        return TestEvidence(
                            p.sha256,
                            3,
                            True,
                            t.base_commit,
                            self.suite_sha256,
                            "verify",
                            "passed",
                            3,
                            0,
                            0,
                            0,
                            acceptance_profile="parser-v1",
                            case_ids=tuple(sorted(clean_grader.profile.required_ids)),
                        )

                    async def grade(
                        self, t: RepairTicket, p: PatchCandidate
                    ) -> TestEvidence:
                        raise AssertionError("independent grader must be used")

                async def repair(prompt: str) -> str:
                    return bad_diff

                result = await RepairWorkflow(
                    repair, PassingPublicChecks(), _AcceptReviewer(), grader=clean_grader
                ).run(ticket, artifacts)
                self.assertEqual(
                    (result.state, result.reason), (State.REJECTED, "grade_failed")
                )
                grade_json = json.loads(
                    (artifacts.root / "final/grade.json").read_text(encoding="utf-8")
                )
                self.assertEqual(grade_json["outcome"], "apply_failed")

    def test_hidden_file_validation_rejects_mismatched_module_names(self) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp)
            # LocalCleanGrader rejects hidden_ids without matching hidden_files module.
            import asyncio

            async def check() -> None:
                async with temporary_parser_repo(multi_file=True) as repo:
                    with self.assertRaises(ValueError):
                        LocalCleanGrader(
                            repo,
                            output,
                            hidden_ids=(HIDDEN_ID,),
                            hidden_files={"tests/test_other.py": HIDDEN_FILE},
                        )

            asyncio.run(check())


class SWEbenchAndDockerAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_swebench_adapter_outcomes_and_timeout_classification(self) -> None:
        base = "a" * 40
        task = CodingTask("BUG-001", "example/parser", base, "Fix None", "img:v1")
        ticket = _ticket(base, acceptance_profile=None)
        patch = PatchCandidate.from_diff(
            1,
            _patch("+    if value is None:\n+        return ''\n+    return value.strip()\n"),
        )

        class FakeOfficialGrader:
            data_sha256 = "d" * 64
            split = "test"

            def __init__(self, outcome: GradeResult | Exception) -> None:
                self._outcome = outcome

            async def evaluate(
                self, t: CodingTask, predictions: Path, out: Path
            ) -> GradeResult:
                self.seen_prediction = json.loads(predictions.read_text(encoding="utf-8"))
                if isinstance(self._outcome, Exception):
                    raise self._outcome
                return self._outcome

        cases: list[tuple[str, GradeResult | Exception, str, bool]] = [
            (
                "resolved",
                GradeResult("graded", True, "ok", True),
                "passed",
                True,
            ),
            (
                "unresolved",
                GradeResult("graded", False, "fail", True),
                "failed",
                False,
            ),
            (
                "empty_patch",
                GradeResult("empty_patch", False, "empty", False),
                "apply_failed",
                False,
            ),
            (
                "missing_execution",
                GradeResult("graded", True, "no tests", False),
                "environment_error",
                False,
            ),
            (
                "grader_exception",
                RuntimeError("docker daemon down"),
                "environment_error",
                False,
            ),
            (
                "grader_timeout",
                TimeoutError("grade timed out"),
                "timeout",
                False,
            ),
        ]
        for label, result_or_exc, expected_outcome, expected_passed in cases:
            with self.subTest(case=label):
                with TemporaryDirectory() as tmp:
                    fake: Any = FakeOfficialGrader(result_or_exc)
                    adapter = SWEbenchGraderAdapter(task, fake, Path(tmp))
                    evidence = await adapter.grade(ticket, patch)
                    self.assertEqual(evidence.outcome, expected_outcome)
                    self.assertEqual(evidence.passed, expected_passed)
                    self.assertEqual(evidence.suite_sha256, adapter.grade_spec.suite_sha256)
                    self.assertEqual(fake.seen_prediction["instance_id"], "BUG-001")

        # Mismatched base_commit fails closed without invoking official grader.
        with TemporaryDirectory() as tmp:
            fake_unused: Any = FakeOfficialGrader(AssertionError("must not run"))
            adapter = SWEbenchGraderAdapter(task, fake_unused, Path(tmp))
            bad_ticket = _ticket("f" * 40, acceptance_profile=None)
            evidence = await adapter.grade(bad_ticket, patch)
            self.assertEqual(evidence.outcome, "test_invalid")

    async def test_swebench_adapter_records_duration_ms_and_archives_f2p_p2p_details(
        self,
    ) -> None:
        base = "a" * 40
        task = CodingTask("BUG-001", "example/parser", base, "Fix None", "img:v1")
        ticket = _ticket(base, acceptance_profile=None)
        patch = PatchCandidate.from_diff(
            1,
            _patch("+    if value is None:\n+        return ''\n+    return value.strip()\n"),
        )
        run_id = "eval-abc123"
        ticks = iter([100.0, 139.42])

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            eval_logs = root / "logs" / "run_evaluation"
            detail_path = eval_logs / run_id / "pi-repair" / "BUG-001" / "report.json"
            detail_path.parent.mkdir(parents=True)
            detail_path.write_text(
                json.dumps(
                    {
                        "BUG-001": {
                            "patch_successfully_applied": True,
                            "resolved": True,
                            "tests_status": {
                                "FAIL_TO_PASS": {
                                    "success": ["tests/test_fields.py::test_bug"],
                                    "failure": [],
                                },
                                "PASS_TO_PASS": {
                                    "success": [f"tests/test_fields.py::test_{i}" for i in range(76)],
                                    "failure": [],
                                },
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )

            class FakeTimedGrader:
                data_sha256 = "d" * 64
                split = "dev"

                async def evaluate(
                    self, t: CodingTask, predictions: Path, out: Path
                ) -> GradeResult:
                    return GradeResult(
                        "graded", True, str(out / f"pi-repair.{run_id}.json"), True
                    )

            out_dir = root / "run"
            adapter = SWEbenchGraderAdapter(
                task,
                FakeTimedGrader(),  # type: ignore[arg-type]
                out_dir,
                eval_logs_root=eval_logs,
                clock=lambda: next(ticks),
            )
            evidence = await adapter.grade(ticket, patch)
            self.assertEqual(evidence.duration_ms, 39420)
            self.assertEqual(evidence.log_ref, "final/official-details.json")
            self.assertIn("FAIL_TO_PASS 1/1", evidence.summary)
            self.assertIn("PASS_TO_PASS 76/76", evidence.summary)
            self.assertIn("77/77 tests", evidence.summary)

            archived = json.loads(
                (out_dir / "final" / "official-details.json").read_text(encoding="utf-8")
            )
            self.assertEqual(archived["official_run_id"], run_id)
            self.assertEqual(archived["fail_to_pass"]["passed"], 1)
            self.assertEqual(archived["pass_to_pass"]["passed"], 76)
            self.assertEqual(archived["total_tests"], 77)

    async def test_reproduction_unavailable_is_honest_for_unprofiled_and_denied_for_profiled(
        self,
    ) -> None:
        base = "a" * 40
        suite = "b" * 64
        valid_diff = _patch(
            "+    if value is None:\n+        return ''\n+    return value.strip()\n"
        )

        class UnavailableReproChecks:
            suite_sha256 = suite

            async def reproduce(self, t: RepairTicket) -> ReproductionResult:
                return ReproductionResult.REPRODUCTION_UNAVAILABLE

            async def test(self, t: RepairTicket, p: PatchCandidate) -> TestEvidence:
                return TestEvidence(
                    p.sha256,
                    1,
                    True,
                    base_commit=t.base_commit,
                    suite_sha256=suite,
                    phase="verify",
                    outcome="passed",
                    passed_count=1,
                    failed_count=0,
                    skipped_count=0,
                    exit_code=0,
                )

            async def grade(self, t: RepairTicket, p: PatchCandidate) -> TestEvidence:
                return TestEvidence(
                    p.sha256,
                    1,
                    True,
                    base_commit=t.base_commit,
                    suite_sha256=suite,
                    phase="grade",
                    outcome="passed",
                    passed_count=1,
                    failed_count=0,
                    skipped_count=0,
                    exit_code=0,
                )

        async def repair(prompt: str) -> str:
            return valid_diff

        # 1. Unprofiled ticket (e.g. SWE-bench): honestly records reproduction_unavailable and proceeds.
        with TemporaryDirectory() as tmp:
            ticket = _ticket(base, acceptance_profile=None)
            artifacts = RepairArtifacts.create(Path(tmp), ticket)
            result = await RepairWorkflow(
                repair, UnavailableReproChecks(), _AcceptReviewer()
            ).run(ticket, artifacts)
            self.assertEqual(result.state, State.READY_FOR_REVIEW)
            self.assertEqual(result, replay(artifacts.root / "workflow.jsonl"))
            events = [
                json.loads(line)
                for line in (artifacts.root / "workflow.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
            ]
            reasons = [e["reason"] for e in events]
            self.assertIn("reproduction_unavailable", reasons)
            self.assertNotIn("reproduced", reasons)
            repro = json.loads(
                (artifacts.root / "baseline/reproduction.json").read_text(encoding="utf-8")
            )
            self.assertEqual(repro["result"], "reproduction_unavailable")

        # 2. Profiled ticket (e.g. parser-v1): cannot skip reproduction -> INVALID_EVIDENCE.
        with TemporaryDirectory() as tmp:
            ticket = _ticket(base, acceptance_profile="parser-v1")
            artifacts = RepairArtifacts.create(Path(tmp), ticket)
            result = await RepairWorkflow(
                repair, UnavailableReproChecks(), _AcceptReviewer()
            ).run(ticket, artifacts)
            self.assertEqual(
                (result.state, result.reason),
                (State.INVALID_EVIDENCE, "reproduction_invalid"),
            )

    async def test_docker_environment_closes_before_grading_and_isolates_cleanup_errors(
        self,
    ) -> None:
        base = "a" * 40
        ticket = _ticket(base, acceptance_profile=None)
        events: list[str] = []

        class FakeDockerEnv:
            def __init__(self, *, fail_start: bool = False, fail_close: bool = False):
                self.fail_start = fail_start
                self.fail_close = fail_close

            async def start(self, task: CodingTask) -> str:
                events.append("docker_start")
                if self.fail_start:
                    raise RuntimeError("daemon unavailable")
                return "sha256:fake-image"

            async def export_patch(self) -> str:
                return _patch("+    if value is None:\n+        return ''\n+    return value.strip()\n")

            async def close(self) -> None:
                events.append("docker_close")
                if self.fail_close:
                    raise RuntimeError("cleanup boom")

        # 1. Startup failure -> ENVIRONMENT_ERROR
        with TemporaryDirectory() as tmp:
            artifacts = RepairArtifacts.create(Path(tmp), ticket)
            env = DockerRepairEnvironment(
                CodingTask(ticket.ticket_id, "example/parser", base, ticket.prompt, "img:v1"),
                environment=FakeDockerEnv(fail_start=True),  # type: ignore[arg-type]
            )

            class UnusedChecks:
                async def reproduce(self, t: RepairTicket) -> bool:
                    raise AssertionError("must not run")

                async def test(self, t: RepairTicket, p: PatchCandidate) -> TestEvidence:
                    raise AssertionError("must not run")

                async def grade(self, t: RepairTicket, p: PatchCandidate) -> TestEvidence:
                    raise AssertionError("must not run")

            async def unused_repair(prompt: str) -> str:
                raise AssertionError("must not run")

            result = await RepairWorkflow(
                unused_repair, UnusedChecks(), _AcceptReviewer(), environment=env
            ).run(ticket, artifacts)
            self.assertEqual(result.state, State.ENVIRONMENT_ERROR)

        # 2. Normal flow: docker closes BEFORE grade() runs; cleanup error does not corrupt READY_FOR_REVIEW
        events.clear()
        with TemporaryDirectory() as tmp:
            artifacts = RepairArtifacts.create(Path(tmp), ticket)
            docker_env = DockerRepairEnvironment.for_ticket(
                ticket, repo="example/parser", image="img:v1"
            )
            docker_env.environment = FakeDockerEnv(fail_close=False)  # type: ignore[assignment]

            class OrderedChecks:
                async def reproduce(self, t: RepairTicket) -> bool:
                    return True

                async def test(self, t: RepairTicket, p: PatchCandidate) -> TestEvidence:
                    return TestEvidence(p.sha256, 1, True)

                async def grade(self, t: RepairTicket, p: PatchCandidate) -> TestEvidence:
                    events.append("grade")
                    return TestEvidence(p.sha256, 1, True)

            async def repair(prompt: str) -> str:
                return await docker_env.export_patch()

            result = await RepairWorkflow(
                repair, OrderedChecks(), _AcceptReviewer(), environment=docker_env
            ).run(ticket, artifacts)
            self.assertEqual(result.state, State.READY_FOR_REVIEW)
            self.assertEqual(events, ["docker_start", "docker_close", "grade"])


class RepairArtifactsAndLayoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_runs_layout_creates_full_artifact_tree_and_matches_run_id(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            runs_root = Path(tmp) / "runs"
            run_demo = runpy.run_path(str(DEMO_75))["run_demo"]
            result = await run_demo(
                runs_root, "unittest", review_rework=True, runs_layout=True
            )
            self.assertEqual(result.state, State.READY_FOR_REVIEW)
            run_dir = runs_root / "BUG-001" / result.run_id
            self.assertTrue(run_dir.is_dir())
            expected_files = (
                "manifest.json",
                "ticket.json",
                "usage.json",
                "workflow.jsonl",
                "baseline/reproduction.json",
                "baseline/tests.json",
                "builder/session.jsonl",
                "builder/trace.jsonl",
                "attempts/01/patch.diff",
                "attempts/01/patch.json",
                "attempts/01/tests.json",
                "attempts/01/review.json",
                "attempts/02/patch.diff",
                "attempts/02/patch.json",
                "attempts/02/tests.json",
                "attempts/02/review.json",
                "final/patch.diff",
                "final/grade.json",
                "final/acceptance.json",
            )
            for rel in expected_files:
                self.assertTrue((run_dir / rel).is_file(), f"missing {rel}")

            manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
            acceptance = json.loads(
                (run_dir / "final/acceptance.json").read_text(encoding="utf-8")
            )
            self.assertEqual(manifest["run_id"], result.run_id)
            self.assertEqual(acceptance["run_id"], result.run_id)
            self.assertTrue(acceptance["accepted"])
            self.assertEqual(acceptance["report_errors"], [])
            final_bytes = (run_dir / "final/patch.diff").read_bytes()
            self.assertEqual(
                hashlib.sha256(final_bytes).hexdigest(), result.patch_sha256
            )

    def test_stage_final_detects_tampering_and_report_errors_stay_separate(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            ticket = _ticket("a" * 40)
            artifacts = RepairArtifacts.create(Path(tmp), ticket)
            patch = PatchCandidate.from_diff(
                1,
                _patch("+    if value is None:\n+        return ''\n+    return value.strip()\n"),
            )
            artifacts.record_patch(patch)
            # Tamper with stored patch before stage_final
            (artifacts.root / "attempts/01/patch.diff").write_text(
                patch.diff + "\n# tampered", encoding="utf-8"
            )
            with self.assertRaisesRegex(ValueError, "changed"):
                artifacts.stage_final(patch)

            # Reporting error (e.g. colliding usage.json) does not lose READY_FOR_REVIEW.
            (artifacts.root / "usage.json").write_text("preexisting", encoding="utf-8")
            from pi_agent_py.application.repair.journal import RunEvent

            settled = RunEvent(
                ticket.ticket_id,
                artifacts.run_id,
                ticket.base_commit,
                ticket.max_rework_rounds,
                sequence=9,
                state=State.READY_FOR_REVIEW,
                reason="grade_passed",
                attempt=1,
                patch_sha256=patch.sha256,
            )
            artifacts.finish(settled, used=4)
            acceptance = json.loads(
                (artifacts.root / "final/acceptance.json").read_text(encoding="utf-8")
            )
            self.assertTrue(acceptance["accepted"])
            self.assertTrue(
                any(err.startswith("usage.json:") for err in acceptance["report_errors"])
            )
            self.assertTrue((artifacts.root / "report-errors.json").is_file())
