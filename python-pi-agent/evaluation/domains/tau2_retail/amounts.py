"""Conservative parsing of labelled USD totals in a single customer-facing turn."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import re


@dataclass(frozen=True)
class Quote:
    amount: Decimal | None = None  # positive = customer pays
    conflict: bool = False
    unsigned_difference: bool = False


_LABEL = re.compile(
    r"\b(?P<label>(?:(?:total|net|correct|actual)\s+)?(?:price\s+)?difference"
    r"|(?:(?:total|net|correct|actual)\s+)?refund|(?:total\s+)?additional\s+(?:charge|cost)"
    r"|(?:net|correct|actual)\s+charge|total due|you(?:'ll| will)?\s+(?:owe|pay))"
    r"(?:\s+(?:for\s+(?:the\s+)?(?:exchange|both(?:\s+items)?)|you(?:'ll| will)?\s+owe))?"
    r"\s*(?:(?:is|comes to|will be|should be|of)\s*)?(?:actually\s*)?[:=]?\s*(?=[+$-])", re.I,
)
_USD = re.compile(r"([+-]?)\s*\$\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)(?!\d|[.,]\d)")
_BACK = re.compile(r"\s*(?:\(\s*)?(?:refund(?:ed)?|back to you|credit to you)\b", re.I)
_PAY = re.compile(r"\s*(?:\(\s*)?(?:customer pays|you(?:'ll| will)? (?:owe|pay)|to pay|due)\b", re.I)
_ZERO = re.compile(r"\bno (?:price difference|difference in price)\b", re.I)
_NO_PAYMENT = re.compile(r"\bno (?:additional (?:charge|cost)|extra charge)\b", re.I)
_ORDER = re.compile(r"(?<!\w)#?(W\d+)\b", re.I)


def _value(match: re.Match[str]) -> Decimal:
    return Decimal(match[1] + match[2].replace(",", ""))


def _total(text: str, label: re.Match[str]) -> Quote:
    first = _USD.match(text, label.end())
    if not first:
        return Quote(conflict=True)
    # Parse a complete, flat +/- expression. Never mistake the first operand for the total.
    value, tail = _value(first), text[first.end():].lstrip(" \t")
    sign = first[1]
    while tail.startswith(("+", "-")):
        term = _USD.match(tail)
        if not term:
            return Quote(conflict=True)
        value += _value(term)
        sign, tail = "", tail[term.end():].lstrip(" \t")
    if tail.startswith("="):
        rhs = _USD.match(tail[1:].lstrip())
        if not rhs or _value(rhs) != value:
            return Quote(conflict=True)
        sign, tail = rhs[1], rhs.string[rhs.end():].lstrip(" \t")
    if tail.startswith(("=", "+", "-", "/", "×")):
        return Quote(conflict=True)
    kind = label["label"].lower()
    refund = "refund" in kind or bool(_BACK.match(tail))
    payment = ("difference" not in kind and "refund" not in kind) or bool(_PAY.match(tail))
    if payment and (refund or value < 0):
        return Quote(conflict=True)
    if refund:
        if sign == "+" and value:
            return Quote(conflict=True)
        value = -abs(value)
    return Quote(value, unsigned_difference=not (payment or refund or sign) and value > 0)


def _order_section(text: str, order_id: str) -> str:
    """In a multi-order summary, compare only the target's section, excluding the preamble."""
    refs = list(_ORDER.finditer(text))
    ids = {m[1].upper() for m in refs}
    target = order_id.lstrip("#").upper()
    if not refs or ids == {target}:
        return text
    sections = []
    for i, ref in enumerate(refs):
        if ref[1].upper() == target:
            end = refs[i+1].start() if i+1 < len(refs) else len(text)
            sections.append(text[ref.end():end])
    return "\n".join(sections)


def parse_quote(line: str, *, order_id: str | None = None) -> Quote:
    if not line.startswith("Agent: "):
        return Quote()
    text = line.replace("*", "").replace("−", "-").replace("’", "'")
    if order_id:
        text = _order_section(text, order_id)
    totals = [_total(text, label) for label in _LABEL.finditer(text)]
    if not totals:
        totals = [Quote(-abs(_value(m))) for m in _USD.finditer(text) if _BACK.match(text, m.end())]
    refunds = {q.amount for q in totals if q.amount is not None and q.amount < 0}
    if _ZERO.search(text) or (_NO_PAYMENT.search(text) and not refunds):
        totals.append(Quote(Decimal(0)))
    # "Price difference $17.99 ... Refund $17.99" names one amount. Never flip an
    # explicit plus sign or payment, and never infer direction from the expected DB value.
    values = {-q.amount if q.unsigned_difference and q.amount and -q.amount in refunds else q.amount
              for q in totals}
    if any(q.conflict for q in totals) or len(values) > 1:
        return Quote(conflict=True)
    return Quote(values.pop()) if values else Quote()


def quoted_charge(line: str, *, order_id: str | None = None) -> Decimal | None:
    return parse_quote(line, order_id=order_id).amount


def _description(net: Decimal) -> str:
    if net < 0:
        return f"Refund: ${abs(net):.2f}"
    if net > 0:
        return f"Total difference: ${net:.2f} (customer pays)"
    return "Total difference: $0.00 (no charge or refund)"


def correction(quote: Quote, expected: Decimal) -> str:
    if quote.amount is not None:
        prior = f"You quoted '{_description(quote.amount)}'. "
    elif quote.conflict:
        prior = "The arithmetic or quoted totals are inconsistent. "
    else:
        prior = "The corrected amount is missing. "
    return (prior + f"Use the verified amount '{_description(expected)}'. Correct the quote with this "
            "exact label and amount, restate the items and payment method, and ask the customer to "
            "confirm the corrected total explicitly. Do not resubmit before a new yes.")
