"""The two errors a kind catches for a refusal of its call on the ``SessionRuntime``.

Every refusal the platform raises at a call of the runtime, a bound runtime or a bridge they hand is one of the two, its
text the refusal's; an error that is no refusal reaches the kind as it is. A kind tells the two apart, and either from
its own fault, by type alone.
"""

from __future__ import annotations


class HoldEnded(Exception):  # noqa: N818 - a public name: the act is left to the next holder, and nothing failed
    """The call came once the holder had ended, or was waiting when it ended: its act is left to the next holder.

    The next holder presents it again; the kind ends the member it is in and answers its engine nothing for that act.
    """


class RuntimeRefused(Exception):  # noqa: N818 - a public name: a refusal the kind answers to its engine in its text
    """Every other refusal of the call: the kind answers its engine with its text as the act's failure."""


__all__ = ["HoldEnded", "RuntimeRefused"]
