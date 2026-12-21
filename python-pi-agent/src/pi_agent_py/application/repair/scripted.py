"""Offline responses shared by the repair demo and lesson 75."""

import json
from ...domain import Finish, Message, TextDelta, ToolCall
from ...testing import FakeProvider, FakeResponse


def scripted_builder(*, review_rework: bool = False) -> FakeProvider:
    steps: list[FakeResponse] = []
    edits = (
        (
            "    return value.strip()",
            "    if value is None:\n        return 'none'\n    return value.strip()",
        ),
        ("return 'none'", "return ''"),
    )
    if review_rework:
        edits = (
            (
                "    return value.strip()",
                "    if value is None:\n        return ''\n    return value.strip(' ')",
            ),
            ("value.strip(' ')", "value.strip()"),
        )
    for number, (old, new) in enumerate(edits, 1):
        steps.append(
            [
                ToolCall(f"read-{number}", "read", {"path": "src/parser.py"}),
                Finish("tool_calls"),
            ]
        )

        def edit(
            messages: tuple[Message, ...],
            previous: str = old,
            replacement: str = new,
            attempt: int = number,
        ) -> list[ToolCall | Finish]:
            if review_rework and attempt == 2:
                feedback = next(
                    m.content for m in reversed(messages) if m.role == "user"
                )
                if "Restore strip()" not in feedback:
                    raise ValueError("missing whitespace review feedback")
            message = messages[-1]
            meta = message.structured_content
            if (
                message.is_error
                or not isinstance(meta, dict)
                or previous not in message.content
            ):
                raise ValueError("unexpected workspace read")
            return [
                ToolCall(
                    f"edit-{attempt}",
                    "edit",
                    {
                        "path": "src/parser.py",
                        "expected_version": meta["version"],
                        "old_text": previous,
                        "new_text": replacement,
                    },
                ),
                Finish("tool_calls"),
            ]

        steps.extend([edit, [TextDelta("Review this candidate."), Finish("stop")]])
    return FakeProvider(steps)


def scripted_review(messages: tuple[Message, ...]) -> list[TextDelta | Finish]:
    diff = (
        messages[-1]
        .content.partition("## Candidate Patch")[2]
        .partition("```\n\n##")[0]
    )
    defects = []
    if "+    return value.strip(' ')" in diff:
        defects.append(
            "strip(' ') leaves tabs and newlines. Restore strip() for all whitespace."
        )
    verdict = {
        "accepted": not defects,
        "review_ready": not defects,
        "defects": defects,
        "summary": "Whitespace regression"
        if defects
        else "Whitespace handling preserved",
    }
    return [TextDelta(json.dumps(verdict)), Finish("stop")]
