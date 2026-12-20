"""Offline contract tests for single-ticket orchestration."""

import asyncio
import json
import runpy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pi_agent_py.application.repair import (
    RepairTicket,
    RepairWorkflow,
    State,
    TestEvidence as Evidence,
    replay,
)
from pi_agent_py.application.supervision.verification import parse_verifier_verdict

TICKET = RepairTicket("BUG-001", "Handle None", "a" * 40, ("Return empty text",))
GOOD = '{"accepted":true,"review_ready":true,"defects":[],"summary":"ok"}'


class Scenario:
    reproduced = True
    verdict = GOOD
    grade_ok = True
    stale = False
    fail_first = False
    count = 1

    def __init__(self):
        self.prompts = []
        self.grades = 0

    async def reproduce(self, ticket):
        return self.reproduced

    async def repair(self, prompt):
        self.prompts.append(prompt)
        return f"+++ b/parser.py\n+value = {len(self.prompts)}"

    async def test(self, ticket, patch):
        digest = "0" * 64 if self.stale else patch.sha256
        return Evidence(digest, self.count, not self.fail_first or patch.attempt > 1)

    async def verify(self, **kwargs):
        return parse_verifier_verdict(self.verdict)

    async def grade(self, ticket, patch):
        self.grades += 1
        return Evidence(patch.sha256, 1, self.grade_ok)


class RepairTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "workflow.jsonl"
        self.case = Scenario()

    async def run_ticket(self, **changes):
        workflow = RepairWorkflow(self.case.repair, self.case, self.case)
        result = await workflow.run(replace(TICKET, **changes), self.path)
        self.assertEqual(result, replay(self.path))
        return result

    async def test_red_then_green(self):
        self.case.fail_first = True
        result = await self.run_ticket()
        self.assertEqual((result.state, result.attempt), (State.READY_FOR_REVIEW, 2))
        self.assertIn("tests_failed", self.case.prompts[1])
        self.assertEqual(self.case.grades, 1)
        self.assertNotIn("+value", self.path.read_text(encoding="utf-8"))

    async def test_example_uses_real_fresh_review_and_replay(self):
        path = Path(__file__).resolve().parents[1] / "examples/73_offline_bug_repair.py"
        result = await runpy.run_path(str(path))["run_demo"](self.path)
        self.assertEqual(result, replay(self.path))
        self.assertEqual((result.state, result.attempt), (State.READY_FOR_REVIEW, 2))
        events = [json.loads(line) for line in self.path.read_text().splitlines()]
        self.assertIn("defects", [e["reason"] for e in events])
        self.assertEqual(
            len({e["patch_sha256"] for e in events if e["reason"] == "submitted"}), 2
        )

    async def test_repeated_candidate_stops_early(self):
        async def unchanged(prompt):
            return "+same"

        self.case.fail_first = True
        result = await RepairWorkflow(unchanged, self.case, self.case).run(
            TICKET, self.path
        )
        self.assertEqual(
            (result.state, result.reason), (State.REJECTED, "repeated_patch")
        )

    async def test_empty_patch_never_graded(self):
        async def empty(prompt):
            return " "

        result = await RepairWorkflow(empty, self.case, self.case).run(
            replace(TICKET, max_rework_rounds=0), self.path
        )
        self.assertEqual((result.state, result.attempt), (State.REJECTED, 1))
        self.assertEqual(self.case.grades, 0)

    async def test_failed_adapter_is_recorded_and_propagated(self):
        async def broken(prompt):
            raise RuntimeError("private")

        with self.assertRaises(RuntimeError):
            await RepairWorkflow(broken, self.case, self.case).run(TICKET, self.path)
        self.assertEqual(replay(self.path).state, State.INTERNAL_ERROR)
        self.assertNotIn("private", self.path.read_text())

    async def test_old_grade_never_accepted(self):
        class StaleGrade(Scenario):
            async def grade(self, ticket, patch):
                return Evidence("0" * 64, 1, True)

        self.case = StaleGrade()
        self.assertEqual((await self.run_ticket()).state, State.INVALID_EVIDENCE)

    async def test_no_reproduction(self):
        self.case.reproduced = False
        self.assertEqual((await self.run_ticket()).state, State.NOT_REPRODUCED)
        self.assertEqual(self.case.prompts, [])

    async def test_invalid_review_does_not_retry(self):
        self.case.verdict = "bad"
        self.assertEqual((await self.run_ticket()).state, State.VERIFIER_ERROR)
        self.assertEqual(len(self.case.prompts), 1)

    async def test_review_budget(self):
        self.case.verdict = GOOD.replace("true", "false")
        self.assertEqual(
            (await self.run_ticket(max_rework_rounds=1)).state, State.REJECTED
        )
        self.assertEqual(len(self.case.prompts), 2)
        self.assertEqual(self.case.grades, 0)

    async def test_independent_failure_is_final(self):
        self.case.grade_ok = False
        self.assertEqual((await self.run_ticket()).state, State.REJECTED)
        self.assertEqual(len(self.case.prompts), 1)

    async def test_stale_evidence(self):
        self.case.stale = True
        self.assertEqual((await self.run_ticket()).state, State.INVALID_EVIDENCE)
        self.assertEqual(self.case.grades, 0)

    async def test_no_tests(self):
        self.case.count = 0
        self.assertEqual((await self.run_ticket()).state, State.INVALID_EVIDENCE)

    async def test_cancellation_propagates(self):
        entered = asyncio.Event()

        async def block(prompt):
            entered.set()
            await asyncio.Future()

        task = asyncio.create_task(
            RepairWorkflow(block, self.case, self.case).run(TICKET, self.path)
        )
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(replay(self.path).state, State.CANCELLED)

    async def test_timeout(self):
        async def timeout(prompt):
            raise TimeoutError

        result = await RepairWorkflow(timeout, self.case, self.case).run(
            TICKET, self.path
        )
        self.assertEqual(result.state, State.TIMEOUT)
        self.assertEqual(result, replay(self.path))

    async def test_replay_rejects_skipped_stage_and_overwrite(self):
        await self.run_ticket()
        with self.assertRaises(FileExistsError):
            await self.run_ticket()
        events = [json.loads(line) for line in self.path.read_text().splitlines()]
        events[1]["state"] = State.READY_FOR_REVIEW
        self.path.write_text("\n".join(map(json.dumps, events)))
        with self.assertRaises(ValueError):
            replay(self.path)

    def test_ticket_validation(self):
        for changes in (
            {"ticket_id": "../bad"},
            {"base_commit": "abc"},
            {"criteria": ()},
            {"max_rework_rounds": True},
            {"timeout_seconds": 0},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(TICKET, **changes)
