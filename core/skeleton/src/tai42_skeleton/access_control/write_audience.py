"""The one write clamp: the principal a note or an ask addresses, decided by its writer's role.

Both write doors — ``notify_user`` and ``ask`` — call :func:`clamp_write_audience`, so the door
never changes the answer: the clamp reads the writer's role off the bound identity, never the
door or a key's restriction.
"""

from __future__ import annotations

from dataclasses import dataclass

from tai42_contract.access_control.models import PrincipalKind

from tai42_skeleton.access_control.deployment import DEPLOYMENT_KIND, DEPLOYMENT_PRINCIPAL
from tai42_skeleton.access_control.user import bound_identity
from tai42_skeleton.operations.accounts_members import member_claiming


@dataclass(frozen=True, slots=True)
class Addressee:
    """The principal a write is addressed to and its kind, resolved once where its row stood."""

    principal: str
    kind: PrincipalKind


class AudienceOutsidePersonError(Exception):
    """A non-administrator's write named a principal that is not one of the writer's own person.

    An authorization denial: each write door maps it to its ``403``.
    """

    def __init__(self) -> None:
        """Carry the one refusal text."""
        super().__init__("a write may address only a principal of the writer's own person")


class UnknownAudienceError(ValueError):
    """A write named an ``audience`` no principal bears: each write door answers it as a bad request."""

    def __init__(self, audience: str) -> None:
        """Carry the one refusal text, naming ``audience``."""
        super().__init__(f"audience {audience} names no principal")


async def addressee_of(principal: str) -> Addressee:
    """``principal`` as an address; one no principal bears raises :class:`UnknownAudienceError`."""
    from tai42_skeleton.access_control import management
    from tai42_skeleton.access_control.settings import access_control_settings

    if not access_control_settings().enable:
        if principal != DEPLOYMENT_PRINCIPAL:
            raise UnknownAudienceError(principal)
        return Addressee(principal=DEPLOYMENT_PRINCIPAL, kind=DEPLOYMENT_KIND)
    row = await management.get_principal(principal)
    if row is None:
        raise UnknownAudienceError(principal)
    return Addressee(principal=principal, kind=row["kind"])


async def _is_of_writer_s_person(principal: str, writer: str) -> bool:
    """Whether ``principal`` is one of the principals of the member owning ``writer``; ``False`` where none owns it."""
    member = await member_claiming(writer)
    return member is not None and principal in member.principal_ids


async def clamp_write_audience(audience: str | None) -> Addressee | None:
    """The principal a write addresses, or ``None`` for a deployment-wide write.

    An administrator — and a platform write, which binds no principal — addresses ``audience``
    as given, or the deployment when it names none. A non-administrator's write with no
    ``audience`` addresses their own principal; one naming another principal asks the accounts
    providers for the writer's person and raises :class:`AudienceOutsidePersonError` when the
    principal is not one of it. An ``audience`` no principal bears raises
    :class:`UnknownAudienceError` whatever the writer's role.
    """
    identity = bound_identity()
    confined_to = None if identity is None or identity.principal_is_admin else identity.principal
    if audience is None:
        return None if confined_to is None else await addressee_of(confined_to)
    addressee = await addressee_of(audience)
    if (
        confined_to is not None
        and addressee.principal != confined_to
        and not await _is_of_writer_s_person(addressee.principal, confined_to)
    ):
        raise AudienceOutsidePersonError
    return addressee
