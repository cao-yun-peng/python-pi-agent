"""Offline single-ticket repair application."""

from .artifacts import RepairArtifacts
from .grading import DockerRepairEnvironment, LocalCleanGrader, SWEbenchGraderAdapter
from .contracts import (
    GradeSpec,
    IndependentGrader,
    PARSER_V1,
    AcceptanceProfile,
    Checks,
    PatchCandidate,
    PatchMetadata,
    ProfiledChecks,
    RepairTicket,
    ReproductionResult,
    State,
    TestEvidence,
    parse_patch_metadata,
)
from .executor import RepairBudget, RepairBudgetTracker
from .review import FreshVerifierReviewer
from .git_workspace import GitCommandError, PatchApplyError
from .patch_checks import validate_patch_scope
from .testing import LocalPythonTestRunner
from .journal import RunEvent, replay
from .workflow import RepairWorkflow, Reviewer, StrictAcceptancePolicy

__all__ = [
    "AcceptanceProfile",
    "GradeSpec",
    "IndependentGrader",
    "RepairArtifacts",
    "DockerRepairEnvironment",
    "LocalCleanGrader",
    "SWEbenchGraderAdapter",
    "PARSER_V1",
    "GitCommandError",
    "PatchApplyError",
    "Checks",
    "LocalPythonTestRunner",
    "PatchMetadata",
    "ProfiledChecks",
    "ReproductionResult",
    "RepairBudget",
    "RepairBudgetTracker",
    "FreshVerifierReviewer",
    "parse_patch_metadata",
    "validate_patch_scope",
    "PatchCandidate",
    "RepairTicket",
    "State",
    "TestEvidence",
    "RunEvent",
    "replay",
    "RepairWorkflow",
    "Reviewer",
    "StrictAcceptancePolicy",
]
