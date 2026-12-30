"""Mask a live pairing code in a text a conversation's record keeps, and give the text back to its delivery."""

from __future__ import annotations

from typing import Any, Final

from tai42_contract.conversations import PAIR_CODE_BODY_LENGTH, PAIR_CODE_PATTERN, PAIR_CODE_PREFIX, AnswerPart

#: What stands in a stored text for each pairing code, as long as the code.
PAIR_CODE_MASK: Final = PAIR_CODE_PREFIX + "*" * PAIR_CODE_BODY_LENGTH


def masked_text(text: str) -> str:
    """``text`` with each pairing code in it masked."""
    return PAIR_CODE_PATTERN.sub(PAIR_CODE_MASK, text)


def masked_value(value: Any) -> Any:
    """``value`` with each text it holds masked, at any depth of its lists and mappings."""
    if isinstance(value, str):
        return masked_text(value)
    if isinstance(value, dict):
        return {key: masked_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [masked_value(item) for item in value]
    return value


def masked_part(part: AnswerPart) -> AnswerPart:
    """``part`` as a record stores it: its ``message`` masked, the text as built its ``delivery_text``.

    A part with no code, or masked already, is unchanged.
    """
    if part.delivery_text is not None:
        return part
    masked = masked_text(part.message)
    if masked == part.message:
        return part
    return part.model_copy(update={"message": masked, "delivery_text": part.message})


def delivered_part(part: AnswerPart) -> AnswerPart:
    """``part`` as its recipient is sent it: its delivery text, where it has one, as its ``message``."""
    if part.delivery_text is None:
        return part
    return part.model_copy(update={"message": part.delivery_text, "delivery_text": None})
