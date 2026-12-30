"""What an ``api_tools`` curation makes of the operation a tool name belongs to."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class KeptOut:
    """Why a curation keeps an operation off the tools, and what lets it in: ``None`` where nothing does."""

    cause: str
    remedy: str | None


@dataclass(frozen=True)
class CuratedOperation:
    """An operation under a curation: ``kept_out`` is ``None`` where the curation lets it be a tool."""

    kept_out: KeptOut | None = None
