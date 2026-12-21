"""Offline evidence projection. No provider, test runner or repository access."""

from dataclasses import asdict
from hashlib import sha256
from importlib.resources import files
import json
from pathlib import Path
from uuid import uuid4

from ...domain import JSONValue
from ...observability.inspection import build_trajectory_inspection
from ..inspection import _escape_json_for_html_script, render_inspection_payload
from .journal import replay


def _file(root: Path, name: str) -> Path:
    path = root / name
    if path.resolve() != path:
        raise ValueError("linked run artifacts are not allowed")
    return path


def _read(root: Path, name: str, *, optional: bool = False) -> dict[str, JSONValue]:
    path = _file(root, name)
    if optional and not path.exists():
        return {}
    record = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(record, dict):
        raise ValueError("invalid run record")
    return record


def inspect_run(run_dir: Path) -> dict[str, JSONValue]:
    root = run_dir.resolve(strict=True)
    manifest = _read(root, "manifest.json")
    journal = _file(root, "workflow.jsonl")
    result = replay(journal)
    if any(
        manifest.get(k) != getattr(result, k)
        for k in ("ticket_id", "run_id", "base_commit")
    ):
        raise ValueError("workflow and manifest disagree")
    events = [
        json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()
    ]
    issues: list[JSONValue] = []
    if not result.settled:
        issues.append("workflow interrupted before settlement")
    tests: dict[str, JSONValue] = {}
    review: dict[str, JSONValue] = {}
    attempts: list[JSONValue] = []
    for number in range(1, result.attempt + 1):
        folder = f"attempts/{number:02d}/"
        meta = _read(root, folder + "patch.json", optional=True)
        tests = _read(root, folder + "tests.json", optional=True)
        review = _read(root, folder + "review.json", optional=True)
        diff = _file(root, folder + "patch.diff")
        data = diff.read_bytes() if diff.exists() else b""
        expected = next(
            (
                e["patch_sha256"]
                for e in events
                if e["attempt"] == number and e["patch_sha256"]
            ),
            None,
        )
        if expected and (
            not meta
            or sha256(data).hexdigest() != expected
            or any(
                row and row.get("patch_sha256") != expected
                for row in (meta, tests, review)
            )
        ):
            issues.append(f"attempt {number}: patch evidence mismatch")
        if tests and (
            tests.get("base_commit") != result.base_commit
            or tests.get("phase") != "verify"
        ):
            issues.append(f"attempt {number}: test identity mismatch")
        if review and review.get("attempt") != number:
            issues.append(f"attempt {number}: review identity mismatch")
        attempts.append(
            {
                "attempt": number,
                "patch": meta,
                "diff": data.decode("utf-8"),
                "tests": tests,
                "review": review,
            }
        )
    grade = _read(root, "final/grade.json", optional=True)
    acceptance = _read(root, "final/acceptance.json", optional=True)
    final = _file(root, "final/patch.diff")
    if final.exists() and sha256(final.read_bytes()).hexdigest() != result.patch_sha256:
        issues.append("final patch digest mismatch")
    if acceptance and any(acceptance.get(k) != v for k, v in asdict(result).items()):
        issues.append("terminal record disagrees with workflow")
    if result.reason == "grade_passed":
        if (
            not final.exists()
            or acceptance.get("accepted") is not True
            or grade.get("passed") is not True
            or grade.get("outcome") != "passed"
            or not grade.get("executed")
            or grade.get("passed_count") != grade.get("executed")
            or not grade.get("suite_sha256")
            or grade.get("phase") != "grade"
            or grade.get("base_commit") != result.base_commit
            or grade.get("patch_sha256") != result.patch_sha256
        ):
            issues.append("final acceptance evidence incomplete")
        if (
            tests.get("passed") is not True
            or tests.get("outcome") != "passed"
            or review.get("accepted") is not True
            or review.get("review_ready") is not True
            or review.get("verification_error")
            or review.get("defects")
        ):
            issues.append("missing successful verification or review")
    return {
        "manifest": manifest,
        "result": asdict(result),
        "events": events,
        "attempts": attempts,
        "grade": grade,
        "acceptance": acceptance,
        "usage": _read(root, "usage.json", optional=True),
        "issues": issues,
    }


def format_summary(report: dict[str, JSONValue]) -> str:
    """Compact terminal projection. Escape control characters in imported text."""

    def record(value: JSONValue) -> dict[str, JSONValue]:
        return value if isinstance(value, dict) else {}

    result = record(report["result"])
    usage = record(report["usage"])
    grade = record(report["grade"])
    lines = [
        f"{result.get('ticket_id')}  {result.get('state')}  reason={result.get('reason')}",
        f"base={result.get('base_commit')}  requests={usage.get('model_requests')}/{usage.get('max_model_requests')}  USD={usage.get('estimated_cost_usd') or 'unknown'}",
    ]
    attempts = report["attempts"]
    if isinstance(attempts, list):
        for entry in attempts:
            item = record(entry)
            tests = record(item.get("tests"))
            review = record(item.get("review"))
            decision = (
                "error"
                if review.get("verification_error")
                else review.get("accepted", "-")
            )
            lines.append(
                f"v{item.get('attempt')}  patch={record(item.get('patch')).get('patch_sha256')}  tests={tests.get('outcome', '-')}  accepted={decision}"
            )
            if review.get("defects"):
                lines.append("  " + json.dumps(review["defects"], ensure_ascii=False))
    lines.append(
        f"grade={grade.get('outcome', '-')}  passed={grade.get('passed_count', '-')}/{grade.get('executed', '-')}  suite={grade.get('suite_sha256', '-')}"
    )
    for errors in (report["issues"], record(report["acceptance"]).get("report_errors")):
        if errors:
            lines.append("warning " + json.dumps(errors))
    return "\n".join(
        "".join(c if c.isprintable() else "?" for c in line) for line in lines
    )


def _publish(path: Path, text: str) -> None:
    temp = path.with_name(f".{path.name}.{uuid4().hex}")
    try:
        temp.write_bytes(text.encode("utf-8"))
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def rebuild_report(run_dir: Path) -> Path:
    root = run_dir.resolve(strict=True)
    payload = inspect_run(root)
    template = (
        files("pi_agent_py.application")
        .joinpath("assets/repair_report.html")
        .read_text(encoding="utf-8")
    )
    html = template.replace(
        "__SAFE_JSON_PAYLOAD__", _escape_json_for_html_script(payload)
    )
    trajectory = _read(root, "final/trajectory.json", optional=True)
    if not trajectory:
        trajectory = build_trajectory_inspection("unavailable", ()).to_dict()
    trajectory.update(
        topology="explicit_files",
        source_label="Builder",
        segment_count=1,
        case_metadata={},
    )
    time_travel = render_inspection_payload(
        trajectory, title="Repair · Builder trajectory"
    )
    _publish(
        root / "report.json",
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False),
    )
    _publish(root / "trajectory.html", time_travel)
    _publish(root / "report.html", html)
    # Preserve the caller's path spelling (including Windows short names).
    return run_dir.absolute() / "report.html"
