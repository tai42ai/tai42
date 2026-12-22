"""A page-less form whose members stand in an order ``jsonb`` would change, and the text that shows an order."""

from __future__ import annotations

import json
from typing import Any

# ``jsonb`` orders members by length, then bytewise: the form, its ``properties`` and ``DOCUMENT`` are written in
# another order.
FORM: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string", "title": "Summary", "maxLength": 80},
        "from": {"type": "string", "title": "From"},
        "to": {"type": "string", "title": "To"},
        "at": {"type": "string", "title": "At"},
        "details": {"type": "string", "title": "Details"},
    },
    "required": ["summary"],
}
FORM_FIELDS = ["summary", "from", "to", "at", "details"]
DOCUMENT: dict[str, Any] = {"schema": FORM, "note": "kept"}


def written(value: Any) -> str:
    """``value`` as JSON text, which differs when two equal objects hold their members in another order."""
    return json.dumps(value)


__all__ = ["DOCUMENT", "FORM", "FORM_FIELDS", "written"]
