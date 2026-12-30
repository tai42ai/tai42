"""The state, the state template and the jq library file as owned kinds: their kinds, their records and their views."""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar, Final, Literal

from pydantic import BaseModel

from tai42_contract.ownership import KindNoun, OwnedKind, OwnedRecord, OwnershipLevel
from tai42_contract.states.models import StateDeclaration, StateTemplateDocument

#: The state kind, a team thing named by its declaration's ``name``.
STATE_KIND: Final = OwnedKind(
    level=OwnershipLevel.TEAM, key="states", feature="states", noun=KindNoun(one="state", many="states")
)

#: The state template kind, a team thing named by its document's ``name``.
STATE_TEMPLATE_KIND: Final = OwnedKind(
    level=OwnershipLevel.TEAM,
    key="state-templates",
    feature="states",
    noun=KindNoun(one="state template", many="state templates"),
)

#: The jq library file kind, a team thing named by the file's key.
JQ_LIBRARY_FILE_KIND: Final = OwnedKind(
    level=OwnershipLevel.TEAM,
    key="jq-library-files",
    feature="jq-library",
    noun=KindNoun(one="jq library file", many="jq library files"),
)


class StateOwnership(OwnedRecord):
    """A state's ownership fields, over its declaration and everything keyed by its name; never fired by itself."""

    ownership_kind: ClassVar[OwnedKind] = STATE_KIND


class StateTemplateOwnership(OwnedRecord):
    """A state template's ownership fields, over its document and its jq file; never fired by itself."""

    ownership_kind: ClassVar[OwnedKind] = STATE_TEMPLATE_KIND


class JqLibraryFileOwnership(OwnedRecord):
    """An uploaded jq library file's ownership fields; never fired by itself."""

    ownership_kind: ClassVar[OwnedKind] = JQ_LIBRARY_FILE_KIND


class OwnerView(BaseModel):
    """Whose a record is, as its doors answer it."""

    owner: str
    owner_display_name: str
    enabled: bool
    transferred_by: str | None
    transferred_at: datetime | None


class OwnershipView(OwnerView):
    """Whose a record is and whom it is shared with, as its doors answer it."""

    visibility: Literal["private", "shared"]
    shared_with: list[str] | Literal["*"] | None


class StateView(StateDeclaration, OwnershipView):
    """A state as its list answers it: its served declaration and its ownership fields."""


class StateTemplateView(StateTemplateDocument, OwnershipView):
    """A state template as its list answers it: its document and its ownership fields."""


class JqLibraryFileView(OwnerView):
    """An uploaded jq library file as its list answers it.

    ``text`` is the copy the library builds from, and ``source`` the text as its owner typed it,
    ``None`` to everyone else.
    """

    key: str
    text: str
    source: str | None


__all__ = [
    "JQ_LIBRARY_FILE_KIND",
    "STATE_KIND",
    "STATE_TEMPLATE_KIND",
    "JqLibraryFileOwnership",
    "JqLibraryFileView",
    "OwnerView",
    "OwnershipView",
    "StateOwnership",
    "StateTemplateOwnership",
    "StateTemplateView",
    "StateView",
]
