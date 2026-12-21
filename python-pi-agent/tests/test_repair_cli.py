"""Offline CLI tests for `pi-agent-py repair` subcommands (check, demo, inspect, report)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pi_agent_py.cli import CliServices, run_cli

BUILTIN_TICKET = (
    Path(__file__).resolve().parents[1]
    / "evaluation/domains/coding_repair/tickets/BUG-001.yaml"
)


def _invoke(*argv: str) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    code = run_cli(
        list(argv),
        services=CliServices(
            stdout=stdout,
            stderr=stderr,
            install_signal_handlers=False,
        ),
    )
    return code, stdout.getvalue(), stderr.getvalue()


class RepairCliTests(unittest.TestCase):
    def test_repair_check_valid_and_invalid_tickets(self) -> None:
        code, out, err = _invoke("repair", "check", str(BUILTIN_TICKET))
        self.assertEqual(code, 0)
        self.assertIn("OK BUG-001", out)
        self.assertIn("profile=parser-v1", out)
        self.assertEqual(err, "")

        with TemporaryDirectory() as tmp:
            bad_ticket = Path(tmp) / "bad.yaml"
            bad_ticket.write_text("schema_version: 99\n", encoding="utf-8")
            code, out, err = _invoke("repair", "check", str(bad_ticket))
            self.assertEqual(code, 2)
            self.assertEqual(out, "")
            self.assertIn("repair check failed:", err)

            # --env-file without --config must fail cleanly.
            env_file = Path(tmp) / ".env"
            env_file.write_text("KEY=secret\n", encoding="utf-8")
            code, out, err = _invoke(
                "repair", "check", str(BUILTIN_TICKET), "--env-file", str(env_file)
            )
            self.assertEqual(code, 2)
            self.assertIn("--env-file requires --config", err)

            # Provider config containing capabilities must be rejected for repair.
            cap_cfg = Path(tmp) / "agent.yaml"
            cap_cfg.write_text(
                "version: 1\n"
                "provider:\n"
                "  name: deepseek\n"
                "  api_key_env: DEEPSEEK_API_KEY\n"
                "capabilities:\n"
                "  bash:\n"
                "    workspace: .\n"
                "    image: python:3.11\n",
                encoding="utf-8",
            )
            code, out, err = _invoke(
                "repair",
                "check",
                str(BUILTIN_TICKET),
                "--config",
                str(cap_cfg),
            )
            self.assertEqual(code, 2)
            self.assertNotIn("secret", err)

    def test_repair_demo_inspect_and_report_end_to_end(self) -> None:
        with TemporaryDirectory() as tmp:
            runs_root = Path(tmp) / "runs"
            code, out, err = _invoke("repair", "demo", "--output", str(runs_root))
            self.assertEqual(code, 0, msg=err)
            self.assertIn("ready_for_review", out)
            self.assertIn("grade_passed", out)
            self.assertEqual(err, "")

            ticket_dir = runs_root / "BUG-001"
            run_dirs = [p for p in ticket_dir.iterdir() if p.is_dir()]
            self.assertEqual(len(run_dirs), 1)
            run_dir = run_dirs[0]

            for deliverable in (
                "final/patch.diff",
                "final/acceptance.json",
                "report.json",
                "report.html",
                "trajectory.html",
            ):
                self.assertTrue((run_dir / deliverable).is_file(), f"missing {deliverable}")

            acceptance = json.loads(
                (run_dir / "final/acceptance.json").read_text(encoding="utf-8")
            )
            self.assertTrue(acceptance["accepted"])

            # `repair inspect` exits 0 on clean run.
            code, out, err = _invoke("repair", "inspect", str(run_dir))
            self.assertEqual(code, 0)
            self.assertIn("BUG-001", out)
            self.assertIn("ready_for_review", out)
            self.assertIn("grade=passed", out)
            self.assertEqual(err, "")

            # `repair report` rebuilds HTML reports offline and prints both paths.
            (run_dir / "report.html").unlink()
            (run_dir / "trajectory.html").unlink()
            code, out, err = _invoke("repair", "report", str(run_dir))
            self.assertEqual(code, 0)
            self.assertTrue((run_dir / "report.html").is_file())
            self.assertTrue((run_dir / "trajectory.html").is_file())
            lines = [line.strip() for line in out.strip().splitlines()]
            self.assertEqual(len(lines), 2)
            self.assertEqual(Path(lines[0]).name, "report.html")
            self.assertEqual(Path(lines[1]).name, "trajectory.html")
            self.assertEqual(Path(lines[0]).parent, Path(lines[1]).parent)

            # Tampering with final/patch.diff makes `repair inspect` exit 1 with warning.
            (run_dir / "final/patch.diff").write_bytes(b"tampered")
            code, out, err = _invoke("repair", "inspect", str(run_dir))
            self.assertEqual(code, 1)
            self.assertIn("final patch digest mismatch", out)
