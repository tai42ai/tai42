"""The input act's refusal of an input's content: an empty input, or an image its kind reads not."""

from __future__ import annotations

from tai42_skeleton.operations.errors import BadRequestError


class InputContentRefusedError(BadRequestError):
    """The input's content is refused: it is empty, or it holds an image its session's kind reads not."""


__all__ = ["InputContentRefusedError"]
