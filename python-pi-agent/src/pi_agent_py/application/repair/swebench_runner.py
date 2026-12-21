"""Repair gates select a decision. Only the outer batch owns official grading."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, replace
from hashlib import sha256
import json
from math import ceil
from pathlib import Path
import time

from ...domain import (
    ContextPlan,
    ModelRequestTarget,
    ProviderRequestContext,
    ShellExecRequest,
)
from ...errors import SandboxUnavailableError
from ...observability.events import InMemoryEventSink, serialize_agent_event
from ...ports import ModelProvider
from ...providers.recording import RecordingModelProvider
from ...runtime.components import AgentComponents
from ...runtime.middleware import Middleware
from ...storage.jsonl import JsonlSessionStore
from ...storage.model_requests import FileModelRequestStore
from ...tools.policy.approval import StaticApprovalPolicy
from ...tools.policy.gates import DeclaredSideEffectGate
from ...tools.shell import BashTool
from ..evaluation.config import (
    BudgetConfig,
    ContextConfig,
    RepairEvalConfig,
    REPAIR_VARIANTS,
    SharedRequestLimiter,
)
from ..evaluation.docker import CodingTask, TaskEnvironment
from ..evaluation.runner import (
    SYSTEM_PROMPT,
    _VERIFY_PROMPT_ADDENDUM,
    _TaskDispatch,
    AssertionVerifier,
    BudgetFeedback,
    ContainerFileTool,
    ManagedTaskEnvironment,
    WorkspaceProvider,
)
from ..supervision.verification import VerifierVerdict
from .artifacts import RepairArtifacts, write_json
from .contracts import (
    PatchCandidate,
    Phase,
    RepairTicket,
    ReproductionResult,
    State,
    TestEvidence,
)
from .executor import RepairBudgetTracker, SessionRepairExecutor
from .journal import RunEvent
from .patch_checks import validate_patch_scope
from .review import FreshVerifierReviewer
from .usage import MeteredProvider, RepairUsage
from .workflow import RepairWorkflow, Reviewer


class SWEbenchContainerChecks:
    """No access to grading rows. One check means one patch-bound gate, not a test count."""

    def __init__(
        self,
        workspace: ManagedTaskEnvironment,
        verifier: AssertionVerifier,
        *,
        require_self_verify: bool = True,
    ):
        self.workspace = workspace
        self.verifier = verifier
        self.require_self_verify = require_self_verify
        self.suite_sha256 = ""
        self.last_clean: PatchCandidate | None = None

    async def reproduce(self, ticket: RepairTicket) -> ReproductionResult:
        self.suite_sha256 = sha256(
            f"{ticket.ticket_id}:{ticket.base_commit}".encode()
        ).hexdigest()
        try:
            self.workspace.ensure_available()
            head = await self.workspace.execute(
                self.workspace.resolve(
                    ShellExecRequest("git rev-parse HEAD", timeout_seconds=30)
                )
            )
        except (SandboxUnavailableError, OSError, TimeoutError):
            return ReproductionResult.ENVIRONMENT_ERROR
        if (
            head.exit_code != 0
            or head.timed_out
            or head.cancelled
            or head.stdout.truncated
            or head.stdout.text.strip() != ticket.base_commit
        ):
            return ReproductionResult.ENVIRONMENT_ERROR
        return ReproductionResult.REPRODUCTION_UNAVAILABLE

    def remember(self, ticket: RepairTicket, patch: PatchCandidate) -> bool:
        if (
            not patch.diff.strip()
            or validate_patch_scope(patch, ticket).state != State.TESTING
        ):
            return False
        self.last_clean = patch
        return True

    def evidence_key(self, patch: PatchCandidate) -> str:
        if not self.require_self_verify:
            return ""
        verified = (
            self.verifier.snapshot(patch.diff)["current_patch_verified"] is True
        )
        return "verified" if verified else "unverified"

    def _gate(
        self, ticket: RepairTicket, patch: PatchCandidate, phase: Phase
    ) -> TestEvidence:
        clean = self.remember(ticket, patch)
        passed = clean and (
            not self.require_self_verify
            or self.verifier.snapshot(patch.diff)["current_patch_verified"] is True
        )
        summary = "Patch hygiene passed."
        if self.require_self_verify:
            summary = (
                "Current patch verified: baseline red, patch green."
                if passed
                else "Run verify on the current patch: the same assertion must fail on baseline and pass on the patch."
            )
        if not clean:
            summary = "Submit a nonempty patch within scope without debug artifacts."
        return TestEvidence(
            patch.sha256,
            1,
            passed,
            ticket.base_commit,
            self.suite_sha256,
            phase,
            "passed" if passed else "failed",
            int(passed),
            int(not passed),
            exit_code=int(not passed),
            summary=summary,
            acceptance_profile="repair-gate",
            case_ids=("red-green" if self.require_self_verify else "hygiene",),
        )

    async def test(self, ticket: RepairTicket, patch: PatchCandidate) -> TestEvidence:
        return self._gate(ticket, patch, "verify")

    async def grade(self, ticket: RepairTicket, patch: PatchCandidate) -> TestEvidence:
        # Recheck the exact staged bytes. This decision is never an official verdict.
        return self._gate(ticket, patch, "grade")


class _GateOnly:
    async def verify(
        self, *, task_description: str, patch: str, deterministic_evidence: str
    ) -> VerifierVerdict:
        return VerifierVerdict(
            True, True, (), "Deterministic gates passed; no model review."
        )


class _BatchBudget(RepairBudgetTracker):
    """Bind a single hook so the retry runtime cannot replace the rate limiter."""

    def __init__(self, ticket: RepairTicket, dispatch: _TaskDispatch):
        super().__init__(ticket)
        self.dispatch = dispatch

    async def before_dispatch(self, context: ProviderRequestContext) -> None:
        if self.remaining:
            await self.dispatch.before_dispatch(context)
        await super().before_dispatch(context)


class _TicketFeedback:
    def __init__(self, feedback: BudgetFeedback, tracker: RepairBudgetTracker):
        self.feedback, self.tracker = feedback, tracker

    async def prepare(
        self, context: ProviderRequestContext, plan: ContextPlan
    ) -> ContextPlan:
        # AgentSession restarts request_number at every revision.
        return await self.feedback.prepare(
            replace(context, request_number=self.tracker.used + 1), plan
        )


def _shadow(
    output: Path,
    task: CodingTask,
    target: ModelRequestTarget,
    checks: SWEbenchContainerChecks,
    report: dict[str, object],
) -> None:
    candidate = checks.last_clean
    report["empty_patch"] = candidate is None
    patch = candidate.diff if candidate else ""
    snapshot = checks.verifier.snapshot(patch)
    report["verification"] = snapshot
    write_json(output / "verification.json", snapshot)
    if candidate is None:
        return
    report.update(
        shadow_patch_sha256=candidate.sha256, shadow_attempt=candidate.attempt
    )
    (output / "patch.diff").write_bytes(patch.encode("utf-8"))
    prediction = {
        "instance_id": task.instance_id,
        "model_name_or_path": target.model,
        "model_patch": patch,
    }
    (output / "predictions.jsonl").write_text(
        json.dumps(prediction) + "\n", encoding="utf-8"
    )


async def run_repair_task(
    task: CodingTask,
    environment: TaskEnvironment,
    provider: ModelProvider,
    target: ModelRequestTarget,
    output: Path,
    *,
    source: dict[str, str],
    code_commit: str,
    budget: BudgetConfig | None = None,
    context_config: ContextConfig | None = None,
    limiter: SharedRequestLimiter | None = None,
    environment_factory: Callable[[], TaskEnvironment] | None = None,
    d_trial: bool = False,
    repair_config: RepairEvalConfig | None = None,
) -> dict[str, object]:
    cfg = budget or BudgetConfig()
    context = context_config or ContextConfig()
    repair = repair_config or REPAIR_VARIANTS.get(context.name, RepairEvalConfig())
    if d_trial or context.enable_ptc or context.context_mode != "full":
        raise ValueError("repair arms require the g1 full-context tool set")
    ticket = RepairTicket(
        task.instance_id,
        task.problem_statement,
        task.base_commit,
        ("Fix the reported bug with minimal changes. Preserve existing tests.",),
        protected_paths=("tests", "test"),
        max_rework_rounds=repair.max_rework_rounds,
        max_model_requests=cfg.max_requests,
        timeout_seconds=ceil(cfg.timeout_seconds),
    )
    artifacts = RepairArtifacts.create(output, ticket, flat=True)
    workspace = ManagedTaskEnvironment(environment, output)
    shared = limiter or SharedRequestLimiter(cfg.min_request_interval_seconds)
    initial_wait = shared.waited_seconds
    dispatch = _TaskDispatch(shared, None)
    tracker = _BatchBudget(ticket, dispatch)
    usage = RepairUsage(target.model)
    artifacts.usage_summary = usage.summary
    sink = InMemoryEventSink()
    started = time.monotonic()
    result: RunEvent | None = None
    events: list[RunEvent] = []
    artifacts.progress = events.append
    checks: SWEbenchContainerChecks | None = None
    report: dict[str, object] = {
        "schema_version": 2,
        "instance_id": task.instance_id,
        "source": source,
        "code_commit": code_commit,
        "task": asdict(task),
        "target": {
            "provider": target.provider,
            "model": target.model,
            "parameters": dict(target.parameters),
        },
        "budget": cfg.record(),
        "variant": context.record(),
        "repair": repair.record(),
        "status": "infrastructure_error",
        "resolved": None,
        "empty_patch": True,
    }
    try:
        async with asyncio.timeout(cfg.timeout_seconds):
            image = await workspace.start(task)
            report["image_id"] = image
            verifier = AssertionVerifier(
                workspace,
                environment_factory,
                task,
                image,
                timeout_seconds=cfg.verification_timeout_seconds,
                on_cleanup_failure=workspace.invalidate,
            )
            checks = SWEbenchContainerChecks(
                workspace, verifier, require_self_verify=repair.require_self_verify
            )
            tools = (
                BashTool(workspace),
                ContainerFileTool(workspace, "read"),
                ContainerFileTool(workspace, "edit"),
                verifier,
            )
            feedback = BudgetFeedback(
                cfg.max_requests,
                cfg.timeout_seconds,
                deadline=started + cfg.timeout_seconds,
                verifier=verifier,
                placement="late_only_tail",
            )

            def recorded(role: str, directory: str) -> ModelProvider:
                return WorkspaceProvider(
                    RecordingModelProvider(
                        MeteredProvider(provider, usage, role),
                        FileModelRequestStore(output / directory),
                        target,
                    ),
                    workspace,
                )

            components = AgentComponents(
                provider=recorded("builder", "requests"),
                tools=tools,
                execution_gate=DeclaredSideEffectGate(
                    allowed_side_effects=("none", "read", "write"),
                    allowed_tools=tuple(tool.definition.name for tool in tools),
                ),
                approval_policy=StaticApprovalPolicy(
                    True, reason="isolated benchmark task"
                ),
                middleware=(
                    Middleware(
                        "evaluation-budget",
                        provider_request=_TicketFeedback(feedback, tracker),
                    ),
                ),
                system_prompt=SYSTEM_PROMPT + _VERIFY_PROMPT_ADDENDUM,
                max_model_requests=cfg.max_requests,
                context_strategy=context.context_strategy(),
            )
            reviewer: Reviewer = _GateOnly()
            if repair.enable_fresh_verifier:
                reviewer = FreshVerifierReviewer(
                    recorded("verifier", "verifier-requests"),
                    output,
                    tracker,
                    max_model_requests=repair.verifier_max_requests,
                )
            async with SessionRepairExecutor.budgeted(
                components,
                workspace,
                artifacts,
                tracker,
                session_store=JsonlSessionStore(output / "session.jsonl"),
                event_sink=sink,
            ) as executor:
                result = await RepairWorkflow(
                    executor.repair, checks, reviewer, budget=tracker
                ).run(ticket, artifacts)
            report["status"] = {
                State.BUDGET_EXHAUSTED: "request_limit",
                State.TIMEOUT: "timeout",
                State.ENVIRONMENT_ERROR: "environment_lost",
                State.INTERNAL_ERROR: "runtime_error",
                State.VERIFIER_ERROR: "runtime_error",
            }.get(result.state, "completed")
            if (
                result.state == State.BUDGET_EXHAUSTED
                or result.reason == "repeated_patch"
            ):
                # A tool may have edited the tree before a final response was possible.
                path = output / "last-known.patch.diff"
                if path.is_file():
                    try:
                        latest = PatchCandidate.from_diff(
                            result.attempt, path.read_bytes().decode()
                        )
                    except ValueError:
                        report["shadow_checkpoint_rejected"] = "invalid_diff"
                    else:
                        if (
                            checks.last_clean is None
                            or checks.last_clean.sha256 != latest.sha256
                        ):
                            checks.remember(ticket, latest)
            if result.state in (
                State.READY_FOR_REVIEW,
                State.REJECTED,
                State.BUDGET_EXHAUSTED,
            ):
                _shadow(output, task, target, checks, report)
    except asyncio.CancelledError:
        report["status"] = "cancelled"
        raise
    except TimeoutError:
        report["status"] = "timeout"
    except Exception as exc:
        report["error_type"] = type(exc).__name__
        if checks is not None:
            report["status"] = "runtime_error"
    finally:
        try:
            await workspace.close()
        except Exception as exc:
            report.update(
                status="infrastructure_error", cleanup_error_type=type(exc).__name__
            )
        state = (
            result.state
            if result
            else {
                "timeout": State.TIMEOUT,
                "cancelled": State.CANCELLED,
                "runtime_error": State.INTERNAL_ERROR,
            }.get(str(report["status"]), State.ENVIRONMENT_ERROR)
        )
        report.update(
            repair_state=state.value,
            repair_reason=result.reason if result else report["status"],
            repair_accepted=state == State.READY_FOR_REVIEW,
            repair_attempts=events[-1].attempt if events else 0,
            prior_gate_rejection=any(
                e.reason in ("tests_failed", "defects")
                and e.attempt < events[-1].attempt
                for e in events
            ),
            report_errors=artifacts.report_errors,
            verifier_requests=usage.calls["verifier"],
            role_requests={
                role: usage.calls[role]
                for role in ("builder", "verifier", "compaction")
            },
            consumed_requests=tracker.used,
            retry_count=dispatch.retries,
            duration_seconds=time.monotonic() - started,
            rate_limit_wait_seconds=shared.waited_seconds - initial_wait,
            event_counts=dict(Counter(e.kind for e in sink.events)),
            reported_usage={
                key: sum(
                    getattr(usage.ledger.for_session(role).usage, key, None) or 0
                    for role in usage.calls
                )
                for key in (
                    "input_tokens",
                    "output_tokens",
                    "cached_input_tokens",
                    "total_tokens",
                )
            },
        )
        (output / "trace.jsonl").write_text(
            "".join(serialize_agent_event(e) + "\n" for e in sink.events),
            encoding="utf-8",
        )
        write_json(output / "report.json", report)
    return report
