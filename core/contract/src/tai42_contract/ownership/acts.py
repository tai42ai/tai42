"""The acts the one check is asked of a record."""

from __future__ import annotations

from enum import StrEnum


class OwnershipAct(StrEnum):
    """An act on one owned record, asked for the acting principal.

    ``READ`` and ``USE`` reach the owner and, while the record is enabled, its sharees the
    feature's role allows; a use of a disabled record is refused to everyone. Every other act
    is the owner's alone.
    """

    READ = "read"
    USE = "use"
    EDIT = "edit"
    NEW_VERSION = "new version"
    SHARE = "share"
    UNSHARE = "unshare"
    DELETE = "delete"


# The acts a sharee reaches; every other act is the owner's.
SHAREE_ACTS = frozenset({OwnershipAct.READ, OwnershipAct.USE})


def sharing_act(share_with: object) -> OwnershipAct:
    """The act a re-share to ``share_with`` is: ``UNSHARE`` for ``None``, ``SHARE`` otherwise."""
    return OwnershipAct.UNSHARE if share_with is None else OwnershipAct.SHARE


__all__ = ["SHAREE_ACTS", "OwnershipAct", "sharing_act"]
