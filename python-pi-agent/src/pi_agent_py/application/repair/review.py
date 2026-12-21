"""Project validated evidence into an isolated, per-candidate review."""

from hashlib import sha256
import json
from pathlib import Path

from ...domain import ProviderRequestContext
from ...errors import AgentLoopLimitError
from ...ports import ModelProvider
from ...providers.dispatch import bind_model_dispatch
from ...runtime.components import AgentComponents
from ..supervision.verification import FreshContextVerifier, VerifierVerdict
from .contracts import PatchCandidate, TestEvidence
from .executor import RepairBudgetTracker


def evidence_summary(patch: PatchCandidate, tests: TestEvidence) -> str:
    """Exclude logs, free text, paths and test names from the model input."""
    return json.dumps(
        {
            "attempt": patch.attempt,
            "patch_sha256": patch.sha256,
            "base_commit": tests.base_commit,
            "suite_sha256": tests.suite_sha256,
            "executed": tests.executed,
            "passed": tests.passed,
            "passed_count": tests.passed_count,
            "failed_count": tests.failed_count,
            "skipped_count": tests.skipped_count,
        }
    )


class _ReviewLimit:
    """Count transport retries as well as logical verifier steps."""

    def __init__(self, budget: RepairBudgetTracker, limit: int) -> None:
        self.budget = budget
        self.remaining = limit

    async def before_dispatch(self, context: ProviderRequestContext) -> None:
        if not self.remaining:
            raise AgentLoopLimitError("verifier request limit reached")
        await self.budget.before_dispatch(context)
        self.remaining -= 1


class FreshVerifierReviewer:
    """One clean context per patch. The diff supplies the required source lines."""

    def __init__(
        self,
        provider: ModelProvider,
        output: Path,
        budget: RepairBudgetTracker,
        *,
        max_model_requests: int = 4,
    ) -> None:
        if type(max_model_requests) is not int or max_model_requests <= 0:
            raise ValueError("invalid verifier request limit")
        self.provider = provider
        self.output = output
        self.budget = budget
        self.max_model_requests = max_model_requests

    async def verify(
        self, *, task_description: str, patch: str, deterministic_evidence: str
    ) -> VerifierVerdict:
        evidence = json.loads(deterministic_evidence)
        attempt = evidence["attempt"]
        digest = sha256(patch.encode("utf-8")).hexdigest()
        if (
            type(attempt) is not int
            or attempt < 1
            or evidence["patch_sha256"] != digest
            or task_description != self.budget.ticket.prompt
        ):
            raise ValueError("review input does not match candidate")
        limit = _ReviewLimit(self.budget, self.max_model_requests)
        verifier = FreshContextVerifier(
            AgentComponents(provider=bind_model_dispatch(self.provider, limit)),
            allowed_read_tools=(),
            max_steps=self.max_model_requests,
        )
        try:
            verdict = await verifier.verify(
                task_description=task_description,
                patch=patch,
                deterministic_evidence=deterministic_evidence,
            )
        except Exception:
            # Derivation and parsing may also fail outside the verifier runtime.
            verdict = VerifierVerdict(
                False, False, (), "Verifier unavailable.", verification_error=True
            )
        if not verdict.verification_error and (
            any(not item.strip() for item in verdict.defects)
            or (verdict.accepted and verdict.defects)
            or (not verdict.accepted and not verdict.defects)
            or (verdict.accepted != verdict.review_ready)
        ):
            verdict = VerifierVerdict(
                False,
                False,
                (),
                "Inconsistent verifier verdict.",
                verification_error=True,
            )
        folder = self.output / "attempts" / f"{attempt:02d}"
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / "review.json").open("x", encoding="utf-8") as stream:
            json.dump(
                {
                    "attempt": attempt,
                    "patch_sha256": digest,
                    **verdict.to_dict(),
                    "verification_error": verdict.verification_error,
                    "verifier_requests": self.max_model_requests - limit.remaining,
                    "total_model_requests": self.budget.used,
                },
                stream,
                ensure_ascii=False,
                indent=2,
            )
        return verdict
