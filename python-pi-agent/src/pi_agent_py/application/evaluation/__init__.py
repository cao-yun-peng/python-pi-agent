"""Streamlined SWE-bench evaluation package."""

from .batch import CaseGrader, GradeResult, OfficialGrader, analyze_batch, run_batch, summarize
from .compare import OutcomeClassification, classify_outcome, compare_batches
from .config import (
    EVALUATION_VARIANTS,
    BudgetConfig,
    ContextConfig,
    EvalConfig,
    ModelConfig,
    SharedRequestLimiter,
    resolve_variant,
)
from .docker import CodingTask, DockerTaskEnvironment, TaskEnvironment
from .runner import run_task

__all__ = [
    "BudgetConfig",
    "CaseGrader",
    "CodingTask",
    "ContextConfig",
    "DockerTaskEnvironment",
    "EVALUATION_VARIANTS",
    "EvalConfig",
    "GradeResult",
    "ModelConfig",
    "OfficialGrader",
    "OutcomeClassification",
    "SharedRequestLimiter",
    "TaskEnvironment",
    "analyze_batch",
    "classify_outcome",
    "compare_batches",
    "resolve_variant",
    "run_batch",
    "run_task",
    "summarize",
]
