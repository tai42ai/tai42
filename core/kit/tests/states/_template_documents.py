"""State-template documents the template tests build on."""

from __future__ import annotations

from typing import Any


def template_doc(**over: Any) -> dict[str, Any]:
    """A minimal valid state-template document, with ``over`` replacing its keys."""
    doc: dict[str, Any] = {
        "kind": "state-template",
        "name": "demo",
        "schema": {"type": "object", "properties": {"x": {"type": "string"}}},
    }
    doc.update(over)
    return doc


def program_template_doc(**over: Any) -> dict[str, Any]:
    """A template with a ``composing`` array and a ``single`` array for programs to read and write."""
    doc = template_doc(
        schema={
            "type": "object",
            "properties": {
                "ledger": {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}}}},
                "phases": {"type": "array", "items": {"type": "object", "properties": {"key": {"type": "string"}}}},
            },
        },
        regimes=[{"path": ["ledger"], "regime": "composing"}, {"path": ["phases"], "regime": "single"}],
    )
    doc.update(over)
    return doc
