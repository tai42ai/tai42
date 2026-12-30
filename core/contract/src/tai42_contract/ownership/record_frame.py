"""A record in flight: the owned record a dispatch runs under, named and never copied."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class RecordFrame(BaseModel):
    """The record a dispatch runs under: its owned kind's key and its name.

    Whoever asks something of the record reads it as it stands then, its owner and its content included.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: str
    name: str


__all__ = ["RecordFrame"]
