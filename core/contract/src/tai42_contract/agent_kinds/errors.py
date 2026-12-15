"""The error a kind catches for a refusal of its call on the ``SessionRuntime``."""

from __future__ import annotations


class SessionRuntimeRefusedError(Exception):
    """A call of the kind on the runtime, a bound runtime or a bridge they hand, refused: its text is the refusal's.

    Every refusal the platform raises at such a call reaches the kind as this class; an error that is no
    refusal reaches it as it is.
    """


__all__ = ["SessionRuntimeRefusedError"]
