"""Who reads an ask: the one rule the pending list, the stream, the answer, the cancel and the reaction doors apply.

A restricted key reads the asks whose ``key`` it is. Every other caller reads an ask addressed to its own
principal; an administrator also reads an unaddressed ask and one addressed to a service principal. Nobody
else reads an ask, an administrator included, and the rule reads the ask's address alone, never its session.
"""

from __future__ import annotations

from dataclasses import dataclass

from tai42_contract.access_control.models import reads_its_own_feed

from tai42_skeleton.access_control.user import bound_identity, restricted_identity
from tai42_skeleton.interactions.store.address import AskAddress

#: The refusal of a caller who does not read an unaddressed ask.
ADDRESSED_TO_ADMINISTRATORS = "interaction is addressed to the administrators"

#: The refusal of a caller who does not read an ask addressed to a principal.
ADDRESSED_TO_ANOTHER_IDENTITY = "interaction is addressed to another identity"


@dataclass(frozen=True, slots=True)
class AskReader:
    """The caller of an ask door: its principal, its restricted key where it is one, and its principal's role."""

    principal: str | None
    restricted_key: str | None
    principal_is_admin: bool

    def reads(self, address: AskAddress) -> bool:
        """Whether this caller sees and answers the ask at ``address``."""
        if self.restricted_key is not None:
            return address.key == self.restricted_key
        if address.audience_kind is None or not reads_its_own_feed(address.audience_kind):
            return self.principal_is_admin
        return self.principal is not None and self.principal == address.audience


def refusal(address: AskAddress) -> str:
    """The text a caller who does not read the ask at ``address`` is refused with."""
    return ADDRESSED_TO_ADMINISTRATORS if address.audience is None else ADDRESSED_TO_ANOTHER_IDENTITY


def current_reader() -> AskReader:
    """The caller bound to the current request; no bound identity reads nothing."""
    identity = bound_identity()
    if identity is None:
        return AskReader(principal=None, restricted_key=None, principal_is_admin=False)
    return AskReader(
        principal=identity.principal,
        restricted_key=restricted_identity(),
        principal_is_admin=identity.principal_is_admin,
    )


__all__ = [
    "ADDRESSED_TO_ADMINISTRATORS",
    "ADDRESSED_TO_ANOTHER_IDENTITY",
    "AskReader",
    "current_reader",
    "refusal",
]
