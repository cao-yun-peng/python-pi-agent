"""Repair commands use only the explicit application assembly boundary."""

import argparse
from pathlib import Path
from typing import TextIO

from pi_agent_py.application.repair import assembly


def register_repair(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="action", required=True)
    for name, description in (
        (
            "check",
            "validate ticket and optional provider credentials without executing",
        ),
        ("demo", "run the offline parser demo"),
        (
            "run",
            "repair a parser ticket with a real provider and isolated Docker tests",
        ),
        ("inspect", "summarize existing evidence without writing"),
        ("report", "rebuild offline reports from evidence"),
    ):
        sub = commands.add_parser(name, help=description)
        if name in ("check", "run"):
            sub.add_argument("ticket", type=Path)
            sub.add_argument("--config", type=Path, required=name == "run")
            sub.add_argument("--env-file", type=Path)
        if name in ("demo", "run"):
            sub.add_argument(
                "--output", type=Path, default=Path("runs"), required=name == "run"
            )
        if name in ("inspect", "report"):
            sub.add_argument("run_dir", type=Path)


async def repair_command(
    args: argparse.Namespace, stdout: TextIO, stderr: TextIO
) -> int:
    def progress(event: assembly.RunEvent) -> None:
        print(
            f"{event.sequence:02}  v{event.attempt}  {event.state}  {event.reason}",
            file=stdout,
            flush=True,
        )

    try:
        if args.action == "report":
            report_path = assembly.rebuild_report(args.run_dir)
            print(report_path, file=stdout)
            print(report_path.with_name("trajectory.html"), file=stdout)
            return 0
        if args.action == "inspect":
            report = assembly.inspect_run(args.run_dir)
            print(assembly.format_summary(report), file=stdout)
            return int(bool(report["issues"]))
        if args.action == "demo":
            result, artifacts = await assembly.run_demo(args.output, progress)
        else:
            ticket = assembly.load_repair_ticket(args.ticket)
            if args.env_file and not args.config:
                raise ValueError("--env-file requires --config")
            loaded = (
                assembly.check_model(args.config, args.env_file)
                if args.config
                else None
            )
            if args.action == "check":
                model = (
                    loaded.provider_config.model if loaded else "offline FakeProvider"
                )
                print(
                    f"OK {ticket.ticket_id} profile={ticket.acceptance_profile} requests={ticket.max_model_requests} rework={ticket.max_rework_rounds} timeout={ticket.timeout_seconds}s model={model}",
                    file=stdout,
                )
                return 0
            if loaded is None:
                raise ValueError("provider config required")
            result, artifacts = await assembly.run_repair(
                ticket, loaded, args.output, progress
            )
        print(artifacts.root, file=stdout)
        for name in ("report.html", "trajectory.html"):
            if (artifacts.root / name).is_file():
                print(artifacts.root / name, file=stdout)
        if artifacts.report_errors:
            print("Reporting errors", *artifacts.report_errors, file=stderr)
        return 0 if result.state == assembly.State.READY_FOR_REVIEW else 1
    except Exception as exc:
        # Do not expose credential values, tool arguments, provider errors or YAML contents.
        detail = (
            str(exc)
            if type(exc) is ValueError and args.action == "check"
            else type(exc).__name__
        )
        print(f"repair {args.action} failed: {detail}", file=stderr)
        return 2 if args.action == "check" else 1
