"""An ask's text form: what a surface that renders text alone shows of it.

The question text, and for a structured ask its payload as JSON text after it — the payload alone where the ask
carries no question.
"""

from __future__ import annotations

import json
from typing import Any


def ask_text_form(question: str, payload: dict[str, Any] | None) -> str:
    """The text form of an ask of ``question`` carrying ``payload``."""
    if payload is None:
        return question
    payload_text = json.dumps(payload, ensure_ascii=False)
    return f"{question}\n\n{payload_text}" if question else payload_text


__all__ = ["ask_text_form"]
