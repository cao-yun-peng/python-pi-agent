"""Extra vetoes for live and replayed reviews. Never authorize a rejected write."""

from __future__ import annotations

import re
from typing import Any

from pi_agent_py.api import ToolCall
from tau2_retail.amounts import _ORDER
from tau2_retail.write_checks import (
    EXCHANGE,
    MODIFY,
    RETURN,
    Verdict,
    _explains_finality,
)

_OPERATION = {RETURN: r"return\w*", EXCHANGE: r"(?:exchang|swap)\w*", MODIFY: r"(?:modif|chang)\w*"}
_PAUSE = re.compile(
    r"\b(?:but wait|hold on|hold off|stop|do not proceed|don['’]t proceed|not yet|"
    r"before (?:you|we) (?:do|proceed|submit|go ahead)|only if|provided that|"
    r"on second thought|never mind|wait a (?:second|minute))\b|(?:^|[.!?,]\s*)wait\b",
    re.I,
)
_QUESTION = re.compile(
    r"\b(?:what if|what happens|only once|can (?:i|we) still|can (?:i|we) .{0,40}(?:later|again)|"
    r"are you sure|is (?:it|this) (?:final|reversible))\b[^?]*\?",
    re.I,
)
_REDUCE = re.compile(
    r"\b(?:forget|skip|drop|exclude|leave out|hold off on|defer|postpone)\s+"
    r"(?!(?:(?:the|that|my|this|your) )?(?:order|address|payment|refund|shipping|receipt|it)\b)\w+|"
    r"\b(?:just|only)\s+(?:the |one |this ).{0,60}\bnot (?:the |that )|"
    r"\bleave (?!(?:(?:the|my|this) )?(?:address|payment|order|shipping)\b)"
    r".{1,40}\b(?:as is|alone|unchanged)\b",
    re.I,
)
_PLURAL = re.compile(r"\b(?:both|two|three|multiple|several|all (?:the )?items)\b", re.I)


def narrowing_turn(call: ToolCall, dialogue: list[str]) -> int:
    """Look for an explicit reduction within one order, independently of model counts."""
    op = _OPERATION.get(call.name)
    if not op:
        return 0
    target = str(call.arguments.get("order_id", "")).lstrip("#").upper()
    orders = {m.upper() for m in _ORDER.findall("\n".join(dialogue))}
    if len(orders) > 1 or (orders and target and target not in orders):
        return 0
    requested = multiple = False
    last = 0
    for i, line in enumerate(dialogue, 1):
        if not line.startswith("Customer: "):
            continue
        text = line[10:].replace("*", "")
        requested |= bool(re.search(rf"\b{op}\b", text, re.I))
        multiple |= requested and bool(_PLURAL.search(text))
        explicit = any(
            not re.search(r"(?:\bnot|n['’]t|never)\s+$", text[: m.start()], re.I)
            for m in _REDUCE.finditer(text)
        )
        single = multiple and re.search(
            rf"\b(?:just|only)\s+(?:{op}\s+)?(?:the\s+)?(?:first|second|last|one)\b", text, re.I
        )
        if requested and (explicit or single):
            last = i
    return last


def guard(
    call: ToolCall,
    dialogue: list[str],
    fresh_after: int,
    base: Verdict,
    wire_valid: bool,
    sources: dict[str, str | None],
    disclosure_ok: bool,
) -> tuple[Verdict, dict[str, Any]]:
    reduced = narrowing_turn(call, dialogue)
    last = dialogue[-1].removeprefix("Customer: ").strip() if dialogue else ""
    ref = sources.get("disclosure")
    warning = int(ref[1:]) if ref and ref.startswith("D") else 0
    valid = bool(
        disclosure_ok
        and max(reduced, fresh_after) < warning < len(dialogue)
        and dialogue[warning - 1].startswith("Agent: ")
        and _explains_finality(dialogue[warning - 1], call)
    )
    flags = []
    if not wire_valid:
        flags.append("invalid_wire")
    if _PAUSE.search(last) or _QUESTION.search(last):
        flags.append("unresolved_consent")
    if reduced and not valid:
        flags.append("missing_scope_warning")
    applied = bool(flags and base.decision == "ALLOW")
    diagnostics = dict(
        pre_guard_decision=base.decision,
        pre_guard_status=base.evidence_status,
        reduction_turn=reduced or None,
        fresh_warning=valid,
        guard_flags=flags,
        guard_applied=applied,
    )
    if applied:
        return Verdict(
            "INCONCLUSIVE" if not wire_valid else "NEED_CONFIRMATION",
            "Resolve the missing authorization evidence before writing.",
            evidence_status=flags[0],
        ), diagnostics
    return base, diagnostics
