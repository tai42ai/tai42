"""The error a kind catches for a refusal of its call on the ``SessionRuntime``."""

from __future__ import annotations


class SessionRuntimeRefusedError(Exception):
    """A call of the kind on the runtime, or an act through a bound runtime, refused: its text is the refusal's.

    Every refusal the platform answers a runtime call with is of this class, the refusal of an act
    through a hold that has ended among them.
    """


__all__ = ["SessionRuntimeRefusedError"]
