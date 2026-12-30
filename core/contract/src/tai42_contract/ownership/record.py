"""``OwnedRecord`` — the ownership fields every added record of an owned kind embeds, and their rules."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Any, ClassVar, Literal, Self, cast

from pydantic import BaseModel, Field, StringConstraints, ValidationError, model_validator

from tai42_contract.access_control.runs_as import require_runs_as_fingerprint_pair
from tai42_contract.ownership.errors import no_owner_message
from tai42_contract.ownership.kinds import SHARED_CONNECTION_KIND_KEY, OwnedKind, OwnershipLevel

PrincipalId = Annotated[str, StringConstraints(min_length=1)]

# The whole deployment, as ``shared_with`` names it.
EVERYONE: Literal["*"] = "*"


class OwnedRecord(BaseModel):
    """The ownership fields of one record; a kind's record model subclasses it and names its kind.

    ``ownership_kind`` is the subclass's :class:`OwnedKind`, which the refusal texts name.
    ``owner`` is stamped by the platform from the acting principal, never from a request body.
    """

    ownership_kind: ClassVar[OwnedKind]

    owner: PrincipalId
    visibility: Literal["private", "shared"] = "private"
    enabled: bool = True
    shared_with: Annotated[list[PrincipalId], Field(min_length=1)] | Literal["*"] | None = None
    runs_as: str | None = None
    runs_as_fingerprint: str | None = None
    transferred_by: PrincipalId | None = None
    transferred_at: datetime | None = None

    @model_validator(mode="before")
    @classmethod
    def _require_owner(cls, data: Any) -> Any:
        kind = cls._kind()
        if not isinstance(data, dict):
            return data
        mapping = cast("dict[str, Any]", data)
        if not mapping.get("owner"):
            raise ValueError(no_owner_message(kind))
        return mapping

    @model_validator(mode="after")
    def _require_sharing_rules(self) -> Self:
        kind = self._kind()
        if (self.shared_with is not None) != (self.visibility == "shared"):
            raise ValueError("shared_with is present exactly where visibility is shared")
        if self.visibility == "shared" and kind.level is OwnershipLevel.PERSONAL:
            if kind.key != SHARED_CONNECTION_KIND_KEY:
                raise ValueError(f"{kind.noun.one} is personal and cannot be shared")
            if self.shared_with != EVERYONE:
                raise ValueError("a connection is shared with the whole deployment or not at all")
        require_runs_as_fingerprint_pair(self.runs_as, self.runs_as_fingerprint)
        if (self.transferred_by is None) != (self.transferred_at is None):
            raise ValueError("transferred_at is present exactly where transferred_by is")
        return self

    @classmethod
    def _kind(cls) -> OwnedKind:
        kind = getattr(cls, "ownership_kind", None)
        if kind is None:
            raise TypeError(f"{cls.__name__} names no ownership_kind")
        return kind

    def is_shared_with(self, principal: str) -> bool:
        """Whether the record is shared with ``principal`` by name or with the whole deployment."""
        if self.shared_with is None:
            return False
        return self.shared_with == EVERYONE or principal in self.shared_with

    def names_sharee(self, principal: str) -> bool:
        """Whether the record is shared with ``principal`` by name."""
        return isinstance(self.shared_with, list) and principal in self.shared_with

    def without_sharee(self, principal: str) -> Self:
        """This record with ``principal`` out of its named sharees, private where none is left.

        One that does not name it is itself.
        """
        if not isinstance(self.shared_with, list) or principal not in self.shared_with:
            return self
        return self.reshared([sharee for sharee in self.shared_with if sharee != principal] or None)

    def rewritten(self, fields: Mapping[str, Any]) -> Self:
        """This record with ``fields`` replaced and validated again; a refused field raises ``ValidationError``."""
        return type(self).model_validate({**self.model_dump(), **fields})

    def reshared(self, share_with: list[str] | Literal["*"] | None) -> Self:
        """This record shared with ``share_with``, or private for ``None``; only its sharing fields change.

        A sharing its kind refuses raises ``ValueError``, the refusal texts joined with ``"; "``.
        """
        if share_with is None:
            fields: dict[str, Any] = {"visibility": "private", "shared_with": None}
        else:
            fields = {"visibility": "shared", "shared_with": share_with}
        try:
            return self.rewritten(fields)
        except ValidationError as exc:
            raise ValueError("; ".join(str(error["msg"]) for error in exc.errors())) from exc


# The ownership fields a create writes beside its owner, each at the record model's default.
_CREATED_FIELDS = ("visibility", "shared_with", "enabled")


def created_ownership(owner: str) -> dict[str, Any]:
    """The ownership fields a create writes for ``owner``: the record model's defaults."""
    return {"owner": owner, **{name: OwnedRecord.model_fields[name].default for name in _CREATED_FIELDS}}


__all__ = ["EVERYONE", "OwnedRecord", "PrincipalId", "created_ownership"]
