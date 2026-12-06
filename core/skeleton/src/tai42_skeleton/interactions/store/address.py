"""An ask's address: the principal it names, that principal's kind and the key its raising run was bound as.

The stored state denormalizes it and every terminal stream event carries it, so the doors read who an ask is
for without deserializing its request.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from tai42_contract.access_control.models import PrincipalKind
from tai42_contract.interactions import InteractionRequest

#: The fields of an ask's address, as its stored state and its terminal stream events carry them.
ADDRESS_FIELDS: tuple[str, ...] = ("audience", "audience_kind", "key")


@dataclass(frozen=True, slots=True)
class AskAddress:
    """An ask's address: the principal it names, that principal's kind and the key its raising run was bound as."""

    audience: str | None
    audience_kind: PrincipalKind | None
    key: str | None

    @classmethod
    def of_request(cls, request: InteractionRequest) -> AskAddress:
        """The address ``request`` carries."""
        return cls(audience=request.audience, audience_kind=request.audience_kind, key=request.key)

    @classmethod
    def of_fields(cls, fields: Mapping[str, str | None]) -> AskAddress:
        """The address a stored state's or a stream event's ``ADDRESS_FIELDS`` carry; an absent field is ``None``."""
        return cls(
            audience=fields.get("audience"),
            audience_kind=cast("PrincipalKind | None", fields.get("audience_kind")),
            key=fields.get("key"),
        )

    def as_fields(self) -> dict[str, str]:
        """The set ``ADDRESS_FIELDS`` of this address, for a stored state or a stream event."""
        values = {"audience": self.audience, "audience_kind": self.audience_kind, "key": self.key}
        return {name: value for name, value in values.items() if value is not None}


__all__ = ["ADDRESS_FIELDS", "AskAddress"]
