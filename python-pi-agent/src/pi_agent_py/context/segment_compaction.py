"""State-aware segment compaction and cache-economics compaction gating.

Preserves deterministic working-state facts (modified files, latest verification
status, unresolved errors), prunes superseded dead-end tool failures from the
summarizer input, and gates automatic compaction against KV-cache break costs.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass

from ..domain import CompactionDecision, Message, ProviderRequestContext
from ..errors import CompactionError, CompactionNotNeededError, CompactionPolicyError
from ..ports import ModelDispatchHook, ModelProvider, TokenEstimator
from .compaction import (
    ModelCompactionStrategy,
    prepare_compaction,
    serialize_conversation,
)
from .observation_masking import (
    CacheEconomicsPolicy,
    FoldEconomicsDecision,
    evaluate_fold_economics,
)
from .strategies import CharacterTokenEstimator

_MUTATING_TOOLS = frozenset({"edit", "write"})


@dataclass(frozen=True, slots=True)
class WorkingStateSnapshot:
    """Deterministic working-state facts extracted from a message segment."""

    modified_files: tuple[str, ...]
    verification_passed: bool
    verified_patch_sha256: str | None
    pruned_dead_end_call_ids: frozenset[str]
    unresolved_errors: tuple[str, ...]

    def render_markdown(self) -> str:
        files = ", ".join(self.modified_files) if self.modified_files else "(none)"
        verify_str = (
            f"passed (patch_sha256={self.verified_patch_sha256})"
            if self.verification_passed and self.verified_patch_sha256
            else ("passed" if self.verification_passed else "unverified")
        )
        errors = (
            "; ".join(self.unresolved_errors) if self.unresolved_errors else "(none)"
        )
        return (
            "## Deterministic Working State\n"
            f"- Modified files: {files}\n"
            f"- Verification: {verify_str}\n"
            f"- Unresolved tool errors: {errors}\n"
            f"- Superseded dead-end failures pruned: {len(self.pruned_dead_end_call_ids)}"
        )


def _call_target_key(tool_name: str | None, args: dict[str, object] | None, structured: object) -> tuple[str, str]:
    path = ""
    if isinstance(args, dict) and isinstance(arg_path := args.get("path"), str):
        path = arg_path
    elif isinstance(structured, dict) and isinstance(structured.get("path"), str):
        path = structured["path"]
    elif args:
        # Distinguish commands and other pathless calls so an unrelated later
        # success cannot erase an earlier failure for the same tool name.
        path = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return (tool_name or "unknown", path)


def extract_working_state(messages: Sequence[Message]) -> WorkingStateSnapshot:
    """Extract modified files, verification state, and superseded dead-end failures."""
    call_args_by_id: dict[str, dict[str, object]] = {}
    for msg in messages:
        if msg.role == "assistant":
            for call in msg.tool_calls:
                call_args_by_id[call.id] = dict(call.arguments)

    modified_order: list[str] = []
    seen_modified: set[str] = set()
    verification_passed = False
    verified_sha: str | None = None

    # Track last outcome index per (tool_name, path) to identify superseded failures.
    last_success_index: dict[tuple[str, str], int] = {}
    error_records: list[tuple[int, str, tuple[str, str], str]] = []

    for idx, msg in enumerate(messages):
        if msg.role != "tool":
            continue
        call_id = msg.tool_call_id or f"anon-{idx}"
        args = call_args_by_id.get(call_id)
        target_key = _call_target_key(msg.tool_name, args, msg.structured_content)
        structured = msg.structured_content if isinstance(msg.structured_content, dict) else None

        if msg.tool_name == "verify":
            # A later failed or rejected verification invalidates any earlier pass.
            verification_passed = False
            verified_sha = None

        if msg.is_error:
            first_line = (msg.content.splitlines()[0] if msg.content else "error")[:120]
            error_records.append((idx, call_id, target_key, f"{target_key[0]}({target_key[1] or '*'}): {first_line}"))
            continue

        last_success_index[target_key] = idx
        if msg.tool_name in _MUTATING_TOOLS and target_key[1]:
            if target_key[1] not in seen_modified:
                seen_modified.add(target_key[1])
                modified_order.append(target_key[1])
            # Any new edit invalidates prior verification until re-verified.
            verification_passed = False
            verified_sha = None
        elif msg.tool_name == "verify":
            accepted = structured.get("accepted") if structured is not None else True
            if accepted is True:
                verification_passed = True
                sha = structured.get("patch_sha256") if structured is not None else None
                verified_sha = sha if isinstance(sha, str) and sha else None

    pruned_ids: set[str] = set()
    unresolved: list[str] = []
    for idx, call_id, target_key, label in error_records:
        later_ok = last_success_index.get(target_key)
        if later_ok is not None and later_ok > idx:
            pruned_ids.add(call_id)
        else:
            unresolved.append(label)

    return WorkingStateSnapshot(
        modified_files=tuple(modified_order),
        verification_passed=verification_passed,
        verified_patch_sha256=verified_sha,
        pruned_dead_end_call_ids=frozenset(pruned_ids),
        unresolved_errors=tuple(unresolved),
    )


def serialize_segment_for_compaction(messages: Sequence[Message]) -> tuple[str, WorkingStateSnapshot]:
    """Serialize a compaction segment while pruning superseded dead-end tool outputs."""
    snapshot = extract_working_state(messages)
    pruned = snapshot.pruned_dead_end_call_ids
    filtered: list[Message] = []
    for msg in messages:
        if msg.role == "tool" and msg.tool_call_id is not None and msg.tool_call_id in pruned:
            marker = json.dumps(
                {"pruned_superseded_error": True, "tool": msg.tool_name, "call_id": msg.tool_call_id},
                sort_keys=True,
            )
            filtered.append(
                Message(
                    role="tool",
                    content=f"[dead-end failure pruned] {marker}",
                    tool_call_id=msg.tool_call_id,
                    tool_name=msg.tool_name,
                    is_error=True,
                )
            )
        else:
            filtered.append(msg)
    body = serialize_conversation(filtered)
    return f"{snapshot.render_markdown()}\n\n{body}", snapshot


class SegmentCompactionStrategy:
    """State-aware CompactionStrategy that preserves extracted working state and prunes dead ends."""

    def __init__(
        self,
        provider: ModelProvider,
        *,
        system_prompt: str | None = None,
    ) -> None:
        self._inner = (
            ModelCompactionStrategy(provider, system_prompt=system_prompt)
            if system_prompt is not None
            else ModelCompactionStrategy(provider)
        )
        self._provider = provider
        self._system_prompt = system_prompt

    def bind_dispatch(self, hook: ModelDispatchHook) -> SegmentCompactionStrategy:
        from ..providers.dispatch import bind_model_dispatch

        return SegmentCompactionStrategy(
            bind_model_dispatch(self._provider, hook),
            system_prompt=self._system_prompt,
        )

    async def summarize(
        self,
        messages: Sequence[Message],
        *,
        context: ProviderRequestContext,
    ) -> str:
        normalized = tuple(messages)
        if not normalized:
            raise CompactionError("messages_to_summarize must not be empty")
        serialized, snapshot = serialize_segment_for_compaction(normalized)
        synthetic_input = (Message(role="user", content=serialized),)
        model_summary = await self._inner.summarize(synthetic_input, context=context)
        return f"{snapshot.render_markdown()}\n\n{model_summary}"


class CacheAwareCompactionPolicy:
    """CompactionPolicy that gates compaction by token threshold AND KV-cache economics."""

    def __init__(
        self,
        token_threshold: int,
        *,
        cache_economics: CacheEconomicsPolicy,
        keep_recent_turns: int = 1,
        estimated_summary_tokens: int = 600,
        estimator: TokenEstimator | None = None,
    ) -> None:
        if type(token_threshold) is not int or token_threshold <= 0:
            raise ValueError("token_threshold must be a positive integer")
        if type(keep_recent_turns) is not int or keep_recent_turns <= 0:
            raise ValueError("keep_recent_turns must be a positive integer")
        if type(estimated_summary_tokens) is not int or estimated_summary_tokens <= 0:
            raise ValueError("estimated_summary_tokens must be a positive integer")
        if not isinstance(cache_economics, CacheEconomicsPolicy):
            raise TypeError("cache_economics must be a CacheEconomicsPolicy")
        self._token_threshold = token_threshold
        self._keep_recent_turns = keep_recent_turns
        self._estimated_summary_tokens = estimated_summary_tokens
        self._cache_economics = cache_economics
        self._estimator = estimator or CharacterTokenEstimator()
        self._last_economics_decision: FoldEconomicsDecision | None = None

    @property
    def last_economics_decision(self) -> FoldEconomicsDecision | None:
        return self._last_economics_decision

    def evaluate(self, messages: Sequence[Message]) -> CompactionDecision:
        history = tuple(messages)
        try:
            estimated_tokens = self._estimator.estimate(history)
        except Exception as error:
            raise CompactionPolicyError("token estimator failed") from error
        if type(estimated_tokens) is not int or estimated_tokens < 0:
            raise CompactionPolicyError("token estimator must return a non-negative integer")

        if estimated_tokens < self._token_threshold:
            self._last_economics_decision = None
            return CompactionDecision(
                should_compact=False,
                estimated_tokens=estimated_tokens,
                token_threshold=self._token_threshold,
                keep_recent_turns=self._keep_recent_turns,
            )

        try:
            prep = prepare_compaction(history, keep_recent_turns=self._keep_recent_turns)
        except CompactionNotNeededError:
            self._last_economics_decision = None
            return CompactionDecision(
                should_compact=False,
                estimated_tokens=estimated_tokens,
                token_threshold=self._token_threshold,
                keep_recent_turns=self._keep_recent_turns,
            )

        old_tokens = self._estimator.estimate(prep.messages_to_summarize)
        kept_tokens = self._estimator.estimate(prep.kept_messages)
        freed_tokens = max(0, old_tokens - self._estimated_summary_tokens)
        invalidated_suffix_tokens = self._estimated_summary_tokens + kept_tokens
        step_count = sum(1 for msg in history if msg.role == "assistant")

        econ = evaluate_fold_economics(
            self._cache_economics,
            freed_tokens=freed_tokens,
            invalidated_suffix_tokens=invalidated_suffix_tokens,
            total_history_tokens=estimated_tokens,
            step_count=step_count,
        )
        self._last_economics_decision = econ
        return CompactionDecision(
            should_compact=econ.should_fold,
            estimated_tokens=estimated_tokens,
            token_threshold=self._token_threshold,
            keep_recent_turns=self._keep_recent_turns,
        )
