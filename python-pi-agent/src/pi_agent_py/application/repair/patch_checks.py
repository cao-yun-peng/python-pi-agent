"""Pure, fail-closed path checks before running any candidate code."""

from dataclasses import dataclass

from ..supervision.verification import check_patch_review_ready
from .contracts import PatchCandidate, RepairTicket, State, parse_patch_metadata


@dataclass(frozen=True, slots=True)
class ScopeDecision:
    state: State
    feedback: str = ""


def _matches(path: str, rules: tuple[str, ...]) -> bool:
    name = path.casefold()
    return any(
        name == rule or name.startswith(rule + "/")
        for rule in (p.rstrip("/").casefold() for p in rules)
    )


def validate_patch_scope(patch: PatchCandidate, ticket: RepairTicket) -> ScopeDecision:
    if not patch.diff.strip():
        return ScopeDecision(State.REWORKING, "empty patch")
    try:
        metadata = parse_patch_metadata(patch.diff)
    except ValueError:
        return ScopeDecision(State.POLICY_DENIED, "unsafe or unsupported path")
    if metadata.symlink:
        return ScopeDecision(State.POLICY_DENIED, "symbolic links are not permitted")
    if not metadata.changed_files and (
        ticket.allowed_paths or ticket.protected_paths or ticket.acceptance_profile
    ):
        return ScopeDecision(State.POLICY_DENIED, "missing path metadata")
    for path in metadata.changed_files:
        if _matches(path, ticket.protected_paths) or (
            ticket.allowed_paths and not _matches(path, ticket.allowed_paths)
        ):
            return ScopeDecision(State.POLICY_DENIED, "outside editable scope")
    hygiene = check_patch_review_ready(patch.diff)
    if not hygiene.review_ready:
        return ScopeDecision(State.REWORKING, "\n".join(hygiene.issues)[:500])
    return ScopeDecision(State.TESTING)
