"""The errors of an identity an act is bound to run as: its refusals, and a worker job that carries none."""

from __future__ import annotations

from tai42_contract.errors import ErrorKind

from tai42_skeleton.access_control.policy_rows import ACCOUNT_ANCHOR_PREFIX
from tai42_skeleton.access_control.standing import StandingDenied, StandingDenyReason
from tai42_skeleton.operations.errors import PermissionDeniedError


class IdentityAuthorityError(PermissionDeniedError):
    """A bound identity, a key or an account, cannot carry authority AT ALL.

    A door composes its own refusal from three facts: ``principal``, whose defect it is (the
    key or account, or its owner); ``defect``, the phrase naming it ("is disabled"); and ``noun``,
    what the bound identity is, a minted ``key`` or an account's ``principal``, the word the message names it by.
    ``defect`` and ``noun`` carry NO principal id, so a door answering an untrusted caller can
    compose a refusal naming only the party that caller may read.
    """

    def __init__(self, message: str, *, principal: str, defect: str, noun: str) -> None:
        """Build the refusal with ``message``, the offending ``principal``, the ``defect`` phrase and the ``noun``."""
        super().__init__(message)
        self.principal = principal
        self.defect = defect
        self.noun = noun


class IdentityBindError(PermissionDeniedError):
    """A door's identity cannot be bound: the run does not start.

    The one text every door refuses with, ``the <door> door's identity cannot be bound:
    <cause>``; each door answers it in its own form. ``cause`` names the defect by its party's
    role (the key or the account principal, its owner), never by an id, so a door may hand the
    text to an untrusted caller.
    """

    def __init__(self, *, door: str, cause: str) -> None:
        """Build the refusal of ``door``'s bind for ``cause``."""
        super().__init__(f"the {door} door's identity cannot be bound: {cause}")
        self.door = door
        self.cause = cause


class MissingJobIdentityError(RuntimeError):
    """A worker job reached its door's bind carrying no identity with access control on.

    An internal error, never a refusal of the job's identity: every enqueue captures the
    submitter's identity onto the job, so one carrying none marks a code path that bypassed it.
    """

    __tai_error_kind__ = ErrorKind.UNKNOWN

    def __init__(self, *, door: str) -> None:
        """Name the door whose job carries no identity."""
        super().__init__(
            f"a {door} door's job carries no identity with access control on: "
            "its code path bypassed the enqueue that captures one"
        )
        self.door = door


def _bound_noun(bound_fingerprint: str) -> str:
    """What a binding to ``bound_fingerprint`` names: a minted key, or an account, which binds its anchor or ``""``."""
    return "principal" if not bound_fingerprint or bound_fingerprint.startswith(ACCOUNT_ANCHOR_PREFIX) else "key"


def _authority_refusal(key: str, principal: str, defect: str, *, noun: str) -> IdentityAuthorityError:
    subject = f"{noun} {key!r}" if principal == key else f"owner {principal!r} of {noun} {key!r}"
    return IdentityAuthorityError(f"access denied: {subject} {defect}", principal=principal, defect=defect, noun=noun)


# The defect phrase each standing refusal names, on the principal it is about.
_STANDING_DEFECTS = {
    StandingDenyReason.NO_POLICY: "has no policy",
    StandingDenyReason.DISABLED: "is disabled",
    StandingDenyReason.FINGERPRINT_MISMATCH: "no longer matches the bound identity",
    StandingDenyReason.OWNER_MISMATCH: "does not carry the owner its credential claims",
    StandingDenyReason.OWNER_DISABLED: "is disabled",
    StandingDenyReason.OWNER_NO_POLICY: "has no policy",
}


def identity_authority_refusal(key: str, denied: StandingDenied, *, bound_fingerprint: str) -> IdentityAuthorityError:
    """The :class:`IdentityAuthorityError` a standing refusal of ``key`` bound to ``bound_fingerprint`` answers."""
    return _authority_refusal(
        key, denied.subject, _STANDING_DEFECTS[denied.reason], noun=_bound_noun(bound_fingerprint)
    )
