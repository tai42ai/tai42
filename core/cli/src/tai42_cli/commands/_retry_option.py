"""The words of the ``--retry`` option of every command that builds its body from flags."""

from __future__ import annotations

from typing import Final

from pydantic import TypeAdapter
from tai42_contract.retry import RetryLevel, ToolRetry

_FIELD_WORDS: Final[str] = TypeAdapter(ToolRetry).json_schema()["description"]

#: The request field's own words, so the option and the field say one thing, and the field's default.
RETRY_HELP: Final[str] = f"{_FIELD_WORDS} Unset is `{RetryLevel.NEVER_REACHED}`."


__all__ = ["RETRY_HELP"]
