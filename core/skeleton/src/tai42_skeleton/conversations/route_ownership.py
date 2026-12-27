"""A stored conversation route's ownership fields, read apart from its definition."""

from __future__ import annotations

from typing import ClassVar

from tai42_contract.conversations import ROUTE_KIND
from tai42_contract.ownership import OwnedKind, OwnedRecord


class RouteOwnership(OwnedRecord):
    """The ownership fields of a route's stored row; its definition's fields are not read."""

    ownership_kind: ClassVar[OwnedKind] = ROUTE_KIND


__all__ = ["RouteOwnership"]
