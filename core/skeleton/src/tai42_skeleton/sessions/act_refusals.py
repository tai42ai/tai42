"""The platform's refusal of a kind's act: the one root every refusal beneath the kind's runtime is raised as."""

from __future__ import annotations


class ActRefusedError(Exception):
    """The platform refuses a kind's act; its text is the refusal's, the text the kind reads."""


class LeftToNextHolderError(ActRefusedError):
    """The act came once its holder had ended, or was waiting when it ended: it is left to the next holder."""


__all__ = ["ActRefusedError", "LeftToNextHolderError"]
