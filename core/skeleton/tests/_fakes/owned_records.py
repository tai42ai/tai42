"""Answer the ownership facet's registrations from in-memory records, for a door test with no stores.

:func:`registered_records` registers, per owned kind key, a whole-store registration over the
records given by name; a key not given is no registered kind.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

import pytest
from tai42_contract.ownership import KindNoun, OwnedKind, OwnedRecord, OwnershipLevel
from tai42_kit.ownership import whole_store_registration

from tai42_skeleton.app.ownership_facet import OwnershipFacet
from tai42_skeleton.ownership.registry import OwnershipRegistry


class FixtureRecord(OwnedRecord):
    """An owned record of a test's own kind; :func:`record_registry` serves it as one of the kind it is given under."""

    ownership_kind: ClassVar[OwnedKind] = OwnedKind(
        level=OwnershipLevel.TEAM,
        key="fixture-records",
        feature="fixture-records",
        noun=KindNoun(one="fixture record", many="fixture records"),
    )


def record_registry(records: Mapping[str, Mapping[str, FixtureRecord]]) -> OwnershipRegistry:
    """A registry that holds, for each key of ``records``, a registration over its records."""
    registry = OwnershipRegistry()
    for key, by_name in records.items():
        kind = OwnedKind(level=OwnershipLevel.TEAM, key=key, feature=key, noun=KindNoun(one=key, many=key))

        class RecordOfKind(FixtureRecord):
            ownership_kind: ClassVar[OwnedKind] = kind

        async def read_all(
            by_name: Mapping[str, FixtureRecord] = by_name, of_kind: type[FixtureRecord] = RecordOfKind
        ) -> list[tuple[str, OwnedRecord]]:
            return [(name, of_kind.model_validate(record.model_dump())) for name, record in by_name.items()]

        async def rewrite(name: str, _as_read: OwnedRecord, _record: OwnedRecord) -> None:
            raise AssertionError(f"a holder view rewrote record {name!r}")

        registry.register(whole_store_registration(kind, read_all=read_all, rewrite=rewrite))
    return registry


def registered_records(monkeypatch: pytest.MonkeyPatch, records: Mapping[str, Mapping[str, FixtureRecord]]) -> None:
    """Make ``app.ownership.registration(key)`` answer from :func:`record_registry` over ``records``."""
    registry = record_registry(records)
    monkeypatch.setattr(OwnershipFacet, "registration", lambda _facet, key: registry.get(key))
