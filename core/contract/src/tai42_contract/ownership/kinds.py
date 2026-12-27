"""What names an owned kind: its level, its key, its feature and its noun."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, StringConstraints

# The key of the one personal kind a record of which may be shared, with the whole deployment only.
SHARED_CONNECTION_KIND_KEY: Final = "connections"


class OwnershipLevel(StrEnum):
    """Whose a kind's records are: a team thing passes with a transfer, a personal thing never does."""

    TEAM = "2A"
    PERSONAL = "2B"


class KindNoun(BaseModel):
    """A kind's noun: ``one`` names one record in every refusal text, ``many`` a count of them."""

    model_config = ConfigDict(frozen=True)

    one: Annotated[str, StringConstraints(min_length=1)]
    many: Annotated[str, StringConstraints(min_length=1)]


class OwnedKind(BaseModel):
    """An owned kind's level, its key — one slug, the kind's path segment — its feature and its noun.

    ``feature`` is the role-gated feature tag the kind's routes sit under: a principal a record is
    shared with reaches it only while its role reads that feature.
    """

    model_config = ConfigDict(frozen=True)

    level: OwnershipLevel
    key: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]*$")]
    feature: Annotated[str, StringConstraints(min_length=1)]
    noun: KindNoun


__all__ = ["SHARED_CONNECTION_KIND_KEY", "KindNoun", "OwnedKind", "OwnershipLevel"]
