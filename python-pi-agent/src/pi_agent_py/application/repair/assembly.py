"""Explicit composition root for the repair CLI."""

from collections.abc import Callable
from pathlib import Path

from ...context.compaction import (
    ModelCompactionStrategy,
    TokenThresholdCompactionPolicy,
)
from ...errors import ConfigurationError
from ...observability.usage import PricingTable
from ...ports import ModelProvider, ProviderCandidate
from ...runtime.components import AgentComponents, CompactionComponents
from ...testing import FakeProvider
from ...tools.policy.approval import StaticApprovalPolicy
from ...tools.policy.gates import DeclaredSideEffectGate
from ...tools.workspace.read import ReadTool
from ...tools.workspace.edit import EditTool
from ..configuration import LoadedAppConfig, load_app_config
from ..evaluation.config import with_resilience
from ..provider_catalog import default_provider_catalog
from .artifacts import RepairArtifacts
from .config import PARSER_BASE, PROFILES, load_repair_ticket
from .contracts import RepairTicket, State
from .executor import RepairBudgetTracker, SessionRepairExecutor
from .git_workspace import temporary_parser_repo
from .grading import LocalCleanGrader
from .isolated import IsolatedParserGrader
from .journal import RunEvent
from .reporting import format_summary, inspect_run, rebuild_report
from .review import FreshVerifierReviewer
from .scripted import scripted_builder, scripted_review
from .usage import RepairUsage, MeteredProvider
from .workflow import RepairWorkflow

__all__ = [
    "RunEvent",
    "load_repair_ticket",
    "check_model",
    "run_demo",
    "run_repair",
    "inspect_run",
    "format_summary",
    "rebuild_report",
    "State",
]


def check_model(config: Path, env_file: Path | None = None) -> LoadedAppConfig:
    loaded = load_app_config(config, env_path=env_file)
    if loaded.spec.capabilities:
        raise ConfigurationError("repair requires a provider-only configuration")
    return loaded


async def _execute(
    ticket: RepairTicket,
    output: Path,
    builder: ModelProvider,
    verifier: ModelProvider,
    usage: RepairUsage,
    progress: Callable[[RunEvent], None],
) -> tuple[RunEvent, RepairArtifacts]:
    profile = PROFILES[ticket.acceptance_profile or ""]
    async with temporary_parser_repo(multi_file=True, expose_tests=False) as repo:
        if ticket.base_commit != repo.base_commit:
            raise ValueError("fixture commit mismatch")
        files = RepairArtifacts.create(output, ticket)
        files.progress = progress
        files.usage_summary = usage.summary
        budget = RepairBudgetTracker(ticket)
        components = AgentComponents(
            provider=builder,
            tools=(ReadTool(repo), EditTool(repo)),
            system_prompt="Fix src/parser.py. Read the current file before editing. Use edit with its version. Preserve existing behavior. Submit by ending your turn.",
            approval_policy=StaticApprovalPolicy(
                True, reason="Disposable parser.py only"
            ),
            execution_gate=DeclaredSideEffectGate(
                allowed_side_effects=("read", "write")
            ),
            max_model_requests=ticket.max_model_requests,
            compaction=None
            if usage.offline
            else CompactionComponents(
                ModelCompactionStrategy(builder), TokenThresholdCompactionPolicy(32000)
            ),
        )
        reviewer = FreshVerifierReviewer(verifier, files.root, budget)
        grader = LocalCleanGrader if usage.offline else IsolatedParserGrader
        checks = grader(repo, files.root, profile=profile)
        try:
            async with SessionRepairExecutor.budgeted(
                components, repo, files, budget
            ) as executor:
                result = await RepairWorkflow(
                    executor.repair, checks, reviewer, budget=budget
                ).run(ticket, files)
        finally:
            try:
                rebuild_report(files.root)
            except (OSError, ValueError, TypeError, KeyError) as exc:
                files.report_errors.append(f"HTML: {type(exc).__name__}")
                files.report("final/report-errors.json", list(files.report_errors))
        return result, files


async def run_demo(
    output: Path, progress: Callable[[RunEvent], None]
) -> tuple[RunEvent, RepairArtifacts]:
    ticket = RepairTicket(
        "BUG-001",
        "normalize(None) raises AttributeError in src/parser.py",
        PARSER_BASE,
        (
            "Return empty text for None",
            "Preserve stripping of all whitespace, including tabs and newlines",
        ),
        allowed_paths=("src",),
        protected_paths=("tests",),
        acceptance_profile="parser-v1",
    )
    usage = RepairUsage("FakeProvider", offline=True)
    return await _execute(
        ticket,
        output,
        MeteredProvider(scripted_builder(review_rework=True), usage, "builder"),
        MeteredProvider(
            FakeProvider([scripted_review, scripted_review]), usage, "verifier"
        ),
        usage,
        progress,
    )


async def run_repair(
    ticket: RepairTicket,
    loaded: LoadedAppConfig,
    output: Path,
    progress: Callable[[RunEvent], None],
    *,
    pricing: PricingTable | None = None,
) -> tuple[RunEvent, RepairArtifacts]:
    catalog = default_provider_catalog()
    built = await catalog.build(loaded.provider_name, loaded.provider_config)
    try:
        if not built.supports_tools:
            raise ConfigurationError("repair requires tool support")
        usage = RepairUsage(loaded.provider_config.model, pricing=pricing)

        def provider(role: str) -> ModelProvider:
            candidate = ProviderCandidate(
                loaded.provider_name,
                MeteredProvider(built.provider, usage, role),
                supports_tools=True,
                state_owners=built.state_owners,
            )
            return with_resilience(candidate, loaded.spec.resilience)

        return await _execute(
            ticket, output, provider("builder"), provider("verifier"), usage, progress
        )
    finally:
        close = getattr(built.provider, "aclose", None)
        if close:
            await close()
