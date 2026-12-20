"""The one guard for a caller-supplied store key.

What a store key is has one rule, ``tai42_contract.storage.canonical_store_key``. A key a
caller supplies reaches the store only after :func:`safe_template_path` accepts it.
"""

from __future__ import annotations

from tai42_contract.storage import canonical_store_key


class UnsafeTemplatePathError(ValueError):
    """A caller-supplied key that is no canonical store key."""


def safe_template_path(path: object) -> str:
    """Return ``path`` when it is a canonical store key; raise ``UnsafeTemplatePathError`` otherwise."""
    if not isinstance(path, str) or not path:
        raise UnsafeTemplatePathError("path must be a non-empty string")
    try:
        return canonical_store_key(path)
    except ValueError as exc:
        raise UnsafeTemplatePathError(str(exc)) from exc
