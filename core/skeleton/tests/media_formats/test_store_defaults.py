"""Which default of a pair counts for the owner of a place, over the rows one read gave."""

from __future__ import annotations

import pytest
from tai42_contract.media_formats import MediaConversionDeclare, MediaConversionRecord

from tai42_skeleton.db import owned_rows
from tai42_skeleton.media_formats import store
from tai42_skeleton.media_formats.store import DefaultConversions
from tai42_skeleton.operations.errors import NotSupportedError

from .._fakes.media_conversions import conversion

_PDF, _CSV, _TEXT = "application/pdf", "text/csv", "text/plain"


def _defaults(*rows: MediaConversionRecord) -> DefaultConversions:
    return DefaultConversions({(row.owner, row.from_format, row.to_format): row for row in rows})


def test_the_owner_s_own_default_counts_before_the_one_for_everyone() -> None:
    own, everyones = conversion("alice", "scan"), conversion(None, "reader")
    assert _defaults(everyones, own).counting_for("alice", _PDF, _TEXT) == own


def test_a_pair_the_owner_has_none_of_takes_the_one_for_everyone() -> None:
    everyones = conversion(None, "reader")
    defaults = _defaults(everyones, conversion("alice", "scan", from_format=_CSV), conversion("bob", "scan"))
    assert defaults.counting_for("alice", _PDF, _TEXT) == everyones


def test_a_pair_neither_list_has_has_no_default() -> None:
    assert _defaults(conversion("bob", "scan")).counting_for("alice", _PDF, _TEXT) is None


async def test_with_no_database_the_reads_are_empty_and_a_write_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(owned_rows, "component_store_configured", lambda _component: False)
    monkeypatch.setattr(store, "read_owned_rows", owned_rows.read_owned_rows)
    assert await store.list_conversions("alice") == []
    assert await store.every_conversion() == []
    assert await store.conversions_naming(["scan"]) == []
    assert (await store.read_defaults(["alice"])).counting_for("alice", _PDF, _TEXT) is None
    with pytest.raises(NotSupportedError):
        await store.declare_conversion(
            "alice",
            MediaConversionDeclare(from_format=_PDF, to_format=_TEXT, tool="scan"),
            file_argument="source",
            declared_by="alice",
        )
