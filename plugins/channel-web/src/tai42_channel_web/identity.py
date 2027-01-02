"""A web route's identity: the shape a usable one has."""

from __future__ import annotations

# A web route identity is a URL segment naming a configured route; longer than this
# is not one.
MAX_IDENTITY_CHARS = 256

IDENTITY_REQUIREMENT = (
    f"identity must be a non-blank, ':'-free web route identity of at most {MAX_IDENTITY_CHARS} characters"
)


def clean_identity(value: str) -> str | None:
    """The bridge's canonical identity — trimmed to match the bridge.

    An untrimmed one here would key a transcript nothing ever writes to. ``None``
    when it is blank, over-long, or carries the ``:`` that separates a composite
    recipient and qualifies the transcript key — an absent one is the caller's to
    tell apart.
    """
    identity = value.strip()
    if not identity or len(identity) > MAX_IDENTITY_CHARS or ":" in identity:
        return None
    return identity
