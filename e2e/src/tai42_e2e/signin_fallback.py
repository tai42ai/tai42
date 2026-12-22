"""The value of a kind's sign-in fall-back setting, the credential a deployment lends its sessions."""

from __future__ import annotations

import json


def fallback_credential(way: str, fields: dict[str, str]) -> str:
    """A sign-in fall-back setting's value: one credential ``{way, fields}`` of the kind's sign-in connector."""
    return json.dumps({"way": way, "fields": fields})
