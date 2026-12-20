"""Fresh-context independent verification and Default-FAIL rework orchestration.

Counteracts premature completion and self-grading bias by verifying candidate
patches from a clean context window that never sees the builder's transcript.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import uuid4

from ...domain import AgentResult, JSONValue
from ...storage.memory import InMemorySessionStore
from ..profiles import AgentProfile
from ..runtime import AgentRuntime
from .subagents import RestrictedSubagentFactory, SubagentProfile
from ...runtime.components import AgentComponents
from ...runtime.session import AgentSession
from ...tools.policy.approval import StaticApprovalPolicy
from ...tools.policy.gates import DeclaredSideEffectGate

_VERIFIER_SYSTEM_PROMPT = """You are an independent, adversarial code verifier.
You only see the original task, the candidate git diff, and deterministic test
evidence. You never trust unverified claims.
Inspect files with read-only tools if needed, then return ONLY a single JSON
object with keys:
{
  "accepted": true or false,
  "review_ready": true or false,
  "defects": ["concise actionable defect", ...],
  "summary": "one-sentence verdict"
}
Default to accepted=false if any requirement or edge case lacks evidence.
"""

_DEBUG_PATTERNS = (
    (re.compile(r"^\+.*\bbreakpoint\s*\("), "leftover breakpoint() call in diff"),
    (re.compile(r"^\+.*\bpdb\.set_trace\s*\("), "leftover pdb.set_trace() call in diff"),
    (re.compile(r"^\+.*\bprint\s*\(\s*['\"]DEBUG"), "leftover DEBUG print statement in diff"),
)
_TEMP_FILE_PATTERN = re.compile(r"^\+\+\+\s+b/(?:.*(?:tmp_|_tmp|debug_|scratch_).*\.(?:py|sh|txt))$")


@dataclass(frozen=True, slots=True)
class PatchHygieneReport:
    """Deterministic review-readiness check on a unified diff."""

    review_ready: bool
    issues: tuple[str, ...]

    def to_dict(self) -> dict[str, JSONValue]:
        return {
            "review_ready": self.review_ready,
            "issues": list(self.issues),
        }


def check_patch_review_ready(patch: str) -> PatchHygieneReport:
    """Deterministically detect empty patches, debug leftovers, or temp scripts."""
    issues: list[str] = []
    if not isinstance(patch, str) or not patch.strip():
        return PatchHygieneReport(review_ready=False, issues=("empty patch",))

    for line in patch.splitlines():
        if line.startswith("GIT binary patch") or line.startswith("Binary files "):
            issues.append("binary file modification in patch")
        if _TEMP_FILE_PATTERN.match(line):
            issues.append(f"temporary/debug file included in patch: {line[6:]}")
        for pattern, label in _DEBUG_PATTERNS:
            if pattern.match(line):
                issues.append(label)

    deduped = tuple(dict.fromkeys(issues))
    return PatchHygieneReport(review_ready=not deduped, issues=deduped)


@dataclass(frozen=True, slots=True)
class VerifierVerdict:
    """Structured Default-FAIL verdict produced by the fresh-context verifier."""

    accepted: bool
    review_ready: bool
    defects: tuple[str, ...]
    summary: str
    verifier_session_id: str | None = None
    hygiene: PatchHygieneReport | None = None
    # Distinguish an unavailable verdict from actionable patch defects.
    verification_error: bool = False

    def to_dict(self) -> dict[str, JSONValue]:
        return {
            "accepted": self.accepted,
            "review_ready": self.review_ready,
            "defects": list(self.defects),
            "summary": self.summary,
            "verifier_session_id": self.verifier_session_id,
            "hygiene": self.hygiene.to_dict() if self.hygiene is not None else None,
        }


def parse_verifier_verdict(
    raw_text: str,
    *,
    verifier_session_id: str | None = None,
    hygiene: PatchHygieneReport | None = None,
) -> VerifierVerdict:
    """Parse strict JSON verdict; malformed output fails closed (accepted=False)."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            cleaned = "\n".join(lines[1:-1]).strip()
    try:
        data = json.loads(cleaned)
    except ValueError:
        return VerifierVerdict(
            accepted=False,
            review_ready=False,
            defects=("verifier returned non-JSON output; failing closed",),
            summary="Default-FAIL: verifier output could not be parsed as JSON.",
            verification_error=True,
            verifier_session_id=verifier_session_id,
            hygiene=hygiene,
        )
    if not isinstance(data, dict):
        return VerifierVerdict(
            accepted=False,
            review_ready=False,
            defects=("verifier JSON must be an object; failing closed",),
            summary="Default-FAIL: invalid verifier payload shape.",
            verification_error=True,
            verifier_session_id=verifier_session_id,
            hygiene=hygiene,
        )
    accepted = data.get("accepted")
    review_ready = data.get("review_ready")
    raw_defects = data.get("defects", ())
    summary = data.get("summary")
    if (
        type(accepted) is not bool
        or type(review_ready) is not bool
        or not isinstance(summary, str)
        or not summary.strip()
        or not isinstance(raw_defects, list)
        or any(not isinstance(item, str) for item in raw_defects)
    ):
        return VerifierVerdict(
            accepted=False,
            review_ready=False,
            defects=("verifier JSON missing required typed fields; failing closed",),
            summary="Default-FAIL: verifier verdict schema mismatch.",
            verification_error=True,
            verifier_session_id=verifier_session_id,
            hygiene=hygiene,
        )

    defects = list(raw_defects)
    if hygiene is not None and not hygiene.review_ready:
        review_ready = False
        accepted = False
        for issue in hygiene.issues:
            if issue not in defects:
                defects.append(issue)

    return VerifierVerdict(
        accepted=accepted and review_ready,
        review_ready=review_ready,
        defects=tuple(defects),
        summary=summary.strip(),
        verifier_session_id=verifier_session_id,
        hygiene=hygiene,
    )


class FreshContextVerifier:
    """Runs an isolated, read-only verifier session with zero parent transcript."""

    def __init__(
        self,
        parent_components: AgentComponents,
        *,
        allowed_read_tools: tuple[str, ...] | None = None,
        max_steps: int = 4,
        system_prompt: str = _VERIFIER_SYSTEM_PROMPT,
    ) -> None:
        if type(max_steps) is not int or max_steps <= 0:
            raise ValueError("max_steps must be a positive integer")
        verifier_profile = SubagentProfile(
            AgentProfile(
                "fresh-verifier",
                system_prompt=system_prompt,
                max_model_requests=max_steps,
                approval_policy_factory=lambda: StaticApprovalPolicy(
                    True, reason="read-only fresh-context verification"
                ),
                execution_gate_factory=lambda: DeclaredSideEffectGate(
                    allowed_side_effects=("read",),
                    allowed_tools=allowed_read_tools,
                ),
            ),
            allowed_side_effects=("read",),
            allowed_tools=allowed_read_tools,
        )
        self._factory = RestrictedSubagentFactory(
            parent_components,
            profiles={"fresh-verifier": verifier_profile},
            default_profile="fresh-verifier",
            side_effects="read",
            max_depth=1,
            max_steps=max_steps,
        )

    async def verify(
        self,
        *,
        task_description: str,
        patch: str,
        deterministic_evidence: str = "",
    ) -> VerifierVerdict:
        hygiene = check_patch_review_ready(patch)
        if not patch.strip():
            return VerifierVerdict(
                accepted=False,
                review_ready=False,
                defects=hygiene.issues,
                summary="Default-FAIL: empty patch rejected before model verification.",
                hygiene=hygiene,
            )

        components = self._factory.derive("fresh-verifier")
        verifier_session_id = "verifier-" + uuid4().hex[:12]
        prompt = (
            "## Original Task\n"
            f"{task_description.strip()}\n\n"
            "## Candidate Patch\n"
            f"```diff\n{patch}\n```\n\n"
            "## Deterministic Hygiene Check\n"
            f"{json.dumps(hygiene.to_dict(), ensure_ascii=False)}\n\n"
            "## Deterministic Test / Verification Evidence\n"
            f"{deterministic_evidence.strip() or '(none provided)'}\n"
        )
        runtime = AgentRuntime(
            components,
            InMemorySessionStore(),
            graceful_shutdown_seconds=0,
        )
        try:
            async with runtime:
                result = await runtime.run(verifier_session_id, prompt)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            return VerifierVerdict(
                accepted=False,
                review_ready=False,
                defects=(f"verifier runtime failed ({type(error).__name__}); failing closed",),
                summary="Default-FAIL: verifier execution failed.",
                verification_error=True,
                verifier_session_id=verifier_session_id,
                hygiene=hygiene,
            )

        return parse_verifier_verdict(
            result.message.content,
            verifier_session_id=verifier_session_id,
            hygiene=hygiene,
        )


@dataclass(frozen=True, slots=True)
class VerifiedRunOutcome:
    """Outcome of a Default-FAIL builder + fresh-context verifier loop."""

    accepted: bool
    rework_rounds_used: int
    final_result: AgentResult
    verdicts: tuple[VerifierVerdict, ...]


async def run_with_fresh_verifier(
    session: AgentSession,
    *,
    task_description: str,
    verifier: FreshContextVerifier,
    collect_patch: Callable[[], Awaitable[str]],
    collect_evidence: Callable[[], Awaitable[str]] | None = None,
    max_rework_rounds: int = 2,
) -> VerifiedRunOutcome:
    """Run builder session under a Default-FAIL contract with bounded rework."""
    if type(max_rework_rounds) is not int or max_rework_rounds < 0:
        raise ValueError("max_rework_rounds must be a non-negative integer")

    verdicts: list[VerifierVerdict] = []
    result = await session.run(task_description)

    for attempt in range(max_rework_rounds + 1):
        patch = await collect_patch()
        evidence = await collect_evidence() if collect_evidence is not None else ""
        verdict = await verifier.verify(
            task_description=task_description,
            patch=patch,
            deterministic_evidence=evidence,
        )
        verdicts.append(verdict)
        if verdict.accepted and verdict.review_ready:
            return VerifiedRunOutcome(
                accepted=True,
                rework_rounds_used=attempt,
                final_result=result,
                verdicts=tuple(verdicts),
            )
        if attempt >= max_rework_rounds:
            break
        defect_lines = "\n".join(f"- {item}" for item in verdict.defects) or "- (no details)"
        rework_prompt = (
            "[Independent Verifier Rejected Candidate Patch]\n"
            f"Summary: {verdict.summary}\n"
            f"Defects to fix:\n{defect_lines}\n\n"
            "Fix every defect, ensure no temporary/debug artifacts remain, and re-verify."
        )
        result = await session.run(rework_prompt)

    return VerifiedRunOutcome(
        accepted=False,
        rework_rounds_used=max_rework_rounds,
        final_result=result,
        verdicts=tuple(verdicts),
    )
