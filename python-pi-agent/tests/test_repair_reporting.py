"""Offline tests for P0.6 YAML ticket validation, usage accounting, XSS-safe HTML, and report rebuild."""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest

from pi_agent_py.api import Finish, Message, ProviderRequestContext, TextDelta, TokenUsage
from pi_agent_py.application.repair import assembly
from pi_agent_py.application.repair.config import PARSER_BASE, load_repair_ticket
from pi_agent_py.application.repair.reporting import (
    format_summary,
    inspect_run,
    rebuild_report,
)
from pi_agent_py.application.repair.usage import MeteredProvider, RepairUsage
from pi_agent_py.observability.usage import ModelPrice, PricingTable
from pi_agent_py.testing import FakeProvider

BUILTIN_TICKET = (
    Path(__file__).resolve().parents[1]
    / "evaluation/domains/coding_repair/tickets/BUG-001.yaml"
)


class RepairTicketConfigTests(unittest.TestCase):
    def test_loads_builtin_bug_001_ticket(self) -> None:
        ticket = load_repair_ticket(BUILTIN_TICKET)
        self.assertEqual(ticket.ticket_id, "BUG-001")
        self.assertEqual(ticket.base_commit, PARSER_BASE)
        self.assertEqual(ticket.acceptance_profile, "parser-v1")
        self.assertEqual(ticket.allowed_paths, ("src",))
        self.assertEqual(ticket.protected_paths, ("tests",))
        self.assertEqual(ticket.max_model_requests, 30)
        self.assertEqual(ticket.max_rework_rounds, 2)
        self.assertEqual(ticket.timeout_seconds, 600)

    def test_rejects_unknown_fields_bad_profiles_paths_and_budgets(self) -> None:
        base_yaml = (
            "schema_version: 1\n"
            "ticket_id: BUG-001\n"
            f'base_commit: "{PARSER_BASE}"\n'
            "problem: normalize(None) fails\n"
            "criteria:\n"
            "  - Handle None\n"
            "allowed_paths: [src/]\n"
            "protected_paths: [tests/]\n"
            "acceptance:\n"
            "  profile: parser-v1\n"
        )
        invalid_variants = {
            "unknown_shell_field": base_yaml + 'shell_command: "rm -rf /"\n',
            "bad_schema_version": base_yaml.replace("schema_version: 1", "schema_version: 2"),
            "unknown_profile": base_yaml.replace("profile: parser-v1", "profile: arbitrary-sh"),
            "path_traversal": base_yaml.replace("[src/]", "[../src]"),
            "home_path": base_yaml.replace("[src/]", "[~/src]"),
            "duplicate_path": base_yaml.replace("[src/]", "[src, src/]"),
            "wrong_base_commit": base_yaml.replace(PARSER_BASE, "0" * 40),
            "protected_src_conflict": base_yaml.replace("[tests/]", "[tests/, src/]"),
            "missing_tests_protection": base_yaml.replace("[tests/]", "[docs/]"),
            "zero_budget": base_yaml + "budget:\n  max_model_requests: 0\n",
            "negative_rework": base_yaml + "budget:\n  max_rework_rounds: -1\n",
        }
        with TemporaryDirectory() as tmp:
            for label, content in invalid_variants.items():
                with self.subTest(case=label):
                    path = Path(tmp) / f"{label}.yaml"
                    path.write_text(content, encoding="utf-8")
                    with self.assertRaises(ValueError):
                        load_repair_ticket(path)


class RepairUsageAccountingTests(unittest.IsolatedAsyncioTestCase):
    async def test_metered_provider_splits_roles_and_marks_unpriced_as_unknown(
        self,
    ) -> None:
        async def dispatch(provider: MeteredProvider, purpose: str) -> None:
            ctx = ProviderRequestContext(
                request_id=f"req-{purpose}",
                attempt_id=f"att-{purpose}",
                purpose="compaction" if purpose == "compaction" else "agent_turn",
                request_number=1,
                run_id="run-1" if purpose != "compaction" else None,
                turn_id="run-1:turn:1" if purpose != "compaction" else None,
            )
            async for _ in provider.stream(
                [Message(role="user", content="hi")], context=ctx
            ):
                pass

        # 1. Offline usage -> cost is "0"
        offline = RepairUsage("fake-model", offline=True)
        await dispatch(
            MeteredProvider(
                FakeProvider([[TextDelta("ok"), Finish("stop")]]), offline, "builder"
            ),
            "builder",
        )
        self.assertEqual(offline.summary()["estimated_cost_usd"], "0")

        # 2. Online without pricing table -> cost is None ("unknown" in summary)
        unpriced = RepairUsage("deepseek-chat", pricing=None, offline=False)
        await dispatch(
            MeteredProvider(
                FakeProvider(
                    [[TokenUsage(100, 50, 150), TextDelta("ok"), Finish("stop")]]
                ),
                unpriced,
                "builder",
            ),
            "builder",
        )
        self.assertIsNone(unpriced.summary()["estimated_cost_usd"])

        # 3. Online with pricing table -> splits builder, verifier, compaction
        pricing = PricingTable(
            {
                "deepseek-chat": ModelPrice(
                    input=Decimal("1.0"),
                    output=Decimal("2.0"),
                )
            }
        )
        priced = RepairUsage("deepseek-chat", pricing=pricing, offline=False)
        for role in ("builder", "verifier", "compaction"):
            await dispatch(
                MeteredProvider(
                    FakeProvider(
                        [[TokenUsage(1000, 500, 1500), TextDelta("ok"), Finish("stop")]]
                    ),
                    priced,
                    "builder" if role == "compaction" else role,
                ),
                role,
            )
        summary = priced.summary()
        roles = summary["roles"]
        assert isinstance(roles, dict)
        for role in ("builder", "verifier", "compaction"):
            self.assertEqual(roles[role]["requests"], 1)
        self.assertIsNotNone(summary["estimated_cost_usd"])


class RepairReportingAndSecurityTests(unittest.IsolatedAsyncioTestCase):
    async def test_rebuild_report_is_offline_and_detects_tampering(self) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "runs"
            result, artifacts = await assembly.run_demo(output, lambda _e: None)
            self.assertEqual(result.state, assembly.State.READY_FOR_REVIEW)

            before = json.loads(
                (artifacts.root / "report.json").read_text(encoding="utf-8")
            )
            self.assertEqual(before["issues"], [])

            # Delete generated report artifacts and rebuild purely from durable evidence.
            for name in ("report.json", "report.html", "trajectory.html"):
                (artifacts.root / name).unlink()
            rebuilt_path = rebuild_report(artifacts.root)
            self.assertEqual(rebuilt_path, artifacts.root / "report.html")
            self.assertTrue((artifacts.root / "trajectory.html").is_file())
            after = json.loads(
                (artifacts.root / "report.json").read_text(encoding="utf-8")
            )
            self.assertEqual(before, after)

            # Tamper with final/patch.diff -> inspect_run flags mismatch.
            final_patch = artifacts.root / "final/patch.diff"
            original_bytes = final_patch.read_bytes()
            final_patch.write_bytes(original_bytes + b"\n# tampered\n")
            tampered = inspect_run(artifacts.root)
            self.assertIn("final patch digest mismatch", tampered["issues"])

            # Restore final patch and tamper with manifest run_id -> raises ValueError.
            final_patch.write_bytes(original_bytes)
            manifest_path = artifacts.root / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["run_id"] = "0" * 32
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "disagree"):
                inspect_run(artifacts.root)

    async def test_xss_payload_is_escaped_and_csp_enforced_in_report_html(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "xss"
            _, artifacts = await assembly.run_demo(output, lambda _e: None)

            xss = "</script><img src=x onerror=alert(1)>\u2028\u2029\x1b[31mBOOM"
            manifest_path = artifacts.root / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["problem"] = xss
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            review_path = artifacts.root / "attempts/01/review.json"
            review = json.loads(review_path.read_text(encoding="utf-8"))
            review["defects"] = [xss]
            review_path.write_text(json.dumps(review), encoding="utf-8")

            html_path = rebuild_report(artifacts.root)
            html_text = html_path.read_text(encoding="utf-8")
            self.assertIn("default-src 'none'", html_text)
            self.assertNotIn("</script><img", html_text)
            self.assertNotIn("<img src=x", html_text)
            self.assertNotIn("\u2028", html_text)
            self.assertNotIn("\u2029", html_text)

            match = re.search(
                r'<script type="application/json" id="data">(.*?)</script>',
                html_text,
                re.DOTALL,
            )
            self.assertIsNotNone(match)
            assert match is not None
            decoded = json.loads(match.group(1))
            self.assertEqual(decoded["manifest"]["problem"], xss)

            summary = format_summary(decoded)
            self.assertNotIn("\x1b", summary)
