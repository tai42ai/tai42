"""The value of a kind's connections setting: a list of connection entries, and the kind's declaration of it.

The platform reads an entry's ``connection_id`` alone; every other member is the kind's, declared by
subclassing :class:`ConnectionEntry`; the kind's :class:`ConnectionEntries` subclass passes ``frozen=True`` and
narrows ``root`` to that entry.
"""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field, RootModel


class ConnectionEntry(BaseModel):
    """One shared connection the setting names, by its id, with the kind's own members beside it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    connection_id: str = Field(min_length=1)


class ConnectionEntries(RootModel[Sequence[ConnectionEntry]], frozen=True):
    """The connections setting's value as the platform validates it, in the value's order."""

    # Declared here, frozen, so a kind's subclass may narrow it.
    root: Sequence[ConnectionEntry]


class ConnectionsSetting(BaseModel):
    """A kind's connections setting: its name, and the schema its value validates against."""

    model_config = ConfigDict(frozen=True)

    name: str
    entries: type[ConnectionEntries]


__all__ = ["ConnectionEntries", "ConnectionEntry", "ConnectionsSetting"]
