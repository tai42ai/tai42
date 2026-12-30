"""A stored id read as a source: with the right of the record that holds it in the work in flight, else the reader's."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_contract.ownership import HeldNameGoneError, RecordDisabledError

from tai42_skeleton.app.instance import app
from tai42_skeleton.template.stored_uses import sources_held

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership

pytestmark = pytest.mark.usefixtures("process_app_bound")

HELD = "guides/held.md"
OTHER = "guides/other.md"
READER_S = "guides/reader.md"


async def _alice() -> str:
    return "alice"


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryStoredFileOwnership]:
    """Two private files of alice's and one of bob's, who reads."""
    staged = stage_gated_stored_files(monkeypatch)
    stage_stored_file(staged, HELD, "held", owner="alice")
    stage_stored_file(staged, OTHER, "other", owner="alice")
    stage_stored_file(staged, READER_S, "reader's", owner="bob")
    with bound_caller_identity("bob"):
        yield staged


async def _read(resource_id: str) -> bytes:
    data, _ = await app.storage.resource_manager.load_stored(resource_id, with_mime=False)
    return data


async def test_a_held_source_is_read_as_its_holder_and_any_other_as_the_reader(
    records: MemoryStoredFileOwnership,
) -> None:
    with sources_held([HELD], _alice):
        assert await _read(HELD) == b"held"
        assert await _read(READER_S) == b"reader's"
        with pytest.raises(FileNotFoundError, match=rf"^{OTHER}$"):
            await _read(OTHER)
    with pytest.raises(FileNotFoundError, match=rf"^{HELD}$"):
        await _read(HELD)


async def test_a_held_source_out_of_its_holder_s_reach_is_not_read_though_it_is_the_reader_s(
    records: MemoryStoredFileOwnership,
) -> None:
    with sources_held([READER_S], _alice), pytest.raises(FileNotFoundError, match=rf"^{READER_S}$"):
        await _read(READER_S)


async def test_a_held_source_disabled_or_gone_is_refused_as_such(records: MemoryStoredFileOwnership) -> None:
    records.own(HELD, "alice", enabled=False)
    with sources_held([HELD, "guides/gone.md"], _alice):
        with pytest.raises(RecordDisabledError):
            await _read(HELD)
        with pytest.raises(HeldNameGoneError):
            await _read("guides/gone.md")
