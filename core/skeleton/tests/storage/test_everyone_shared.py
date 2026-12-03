"""A deployment-wide configuration's write holds the stored files it names, each shared with everyone.

The files' records are read as held and stay held through the block the write lands in; the
block's every exit releases them. With access control off nothing is held and no share state is
read.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Collection, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.tools import TemplateRef

from tai42_skeleton.app import instance
from tai42_skeleton.storage.everyone_shared import (
    hold_files_shared_with_everyone,
    hold_files_shared_with_everyone_per_configuration,
)
from tai42_skeleton.storage.ownership import StoredFileOwnership

from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_file_ownership import HeldMemoryRecords, MemoryStoredFileOwnership


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryStoredFileOwnership]:
    with tai42_app.bound(instance.build_app()):
        records = stage_gated_stored_files(monkeypatch)
        stage_stored_file(records, "x/private", ".", owner="x")
        stage_stored_file(records, "x/named", ".", owner="x", visibility="shared", shared_with=["q"])
        stage_stored_file(records, "x/everyone", ".", owner="x", visibility="shared", shared_with="*")
        stage_stored_file(records, "x/other", ".", owner="x", visibility="shared", shared_with="*")
        yield records


def _at(*ids: str) -> list[TemplateRef]:
    return [TemplateRef(id=resource_id, site="condition") for resource_id in ids]


def _locked(files: MemoryStoredFileOwnership, *ids: str) -> list[bool]:
    return [files._locks[resource_id].locked() for resource_id in ids]


def _recorded_holds(monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership) -> list[list[str]]:
    holds: list[list[str]] = []
    held = files.held

    def recording(resource_ids: Collection[str]) -> object:
        holds.append(sorted(resource_ids))
        return held(resource_ids)

    monkeypatch.setattr(files, "held", recording)
    return holds


# -- one write's configurations ------------------------------------------------------------------


async def test_files_shared_with_everyone_are_held_through_the_block_and_released_at_its_end(
    files: MemoryStoredFileOwnership,
) -> None:
    async with hold_files_shared_with_everyone([("role r", _at("x/everyone", "x/other"))], LookupError):
        assert _locked(files, "x/everyone", "x/other") == [True, True]
    assert _locked(files, "x/everyone", "x/other") == [False, False]


async def test_a_private_file_and_one_shared_with_named_principals_are_refused_with_one_line_each(
    files: MemoryStoredFileOwnership,
) -> None:
    entered = False
    with pytest.raises(LookupError) as caught:
        async with hold_files_shared_with_everyone(
            [("principal p", _at("x/private", "x/everyone", "x/named"))], LookupError
        ):
            entered = True
    assert str(caught.value) == (
        "principal p names file x/private, which is not shared with everyone\n"
        "principal p names file x/named, which is not shared with everyone"
    )
    assert not entered
    assert _locked(files, "x/private", "x/everyone", "x/named") == [False, False, False]


async def test_a_file_the_records_lack_is_refused_with_the_existence_line_before_any_hold(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership
) -> None:
    holds = _recorded_holds(monkeypatch, files)
    with pytest.raises(LookupError) as caught:
        async with hold_files_shared_with_everyone([("role r", _at("x/absent", "x/private"))], LookupError):
            pytest.fail("a refused write never lands")
    assert str(caught.value) == "stored id 'x/absent' at condition is not a stored template"
    assert holds == []


async def test_no_reference_holds_nothing(monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership) -> None:
    holds = _recorded_holds(monkeypatch, files)
    async with hold_files_shared_with_everyone([("role r", [])], LookupError):
        pass
    assert holds == []


async def test_every_holder_of_one_write_is_named_in_one_refusal_in_input_order_under_one_hold(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership
) -> None:
    holds = _recorded_holds(monkeypatch, files)
    holders = [("setting A", _at("x/private")), ("setting B", _at("x/everyone")), ("setting C", _at("x/named"))]
    with pytest.raises(LookupError) as caught:
        async with hold_files_shared_with_everyone(holders, LookupError):
            pytest.fail("a refused write never lands")
    assert str(caught.value) == (
        "setting A names file x/private, which is not shared with everyone\n"
        "setting C names file x/named, which is not shared with everyone"
    )
    assert holds == [["x/everyone", "x/named", "x/private"]]


async def test_a_raise_inside_the_block_lands_nothing_and_releases_the_files(files: MemoryStoredFileOwnership) -> None:
    before = dict(files.records)
    with pytest.raises(OSError, match="write failed"):
        async with hold_files_shared_with_everyone([("role r", _at("x/everyone"))], LookupError):
            raise OSError("write failed")
    assert files.records == before
    assert _locked(files, "x/everyone") == [False]


_FORMS = pytest.mark.parametrize(
    "hold",
    [
        lambda ids: hold_files_shared_with_everyone([("role r", _at(*ids))], LookupError),
        lambda ids: hold_files_shared_with_everyone_per_configuration({"r": ("role r", _at(*ids))}),
    ],
    ids=["one-write", "per-configuration"],
)


@_FORMS
async def test_a_cancel_inside_the_block_releases_the_files(
    files: MemoryStoredFileOwnership, hold: Callable[[list[str]], AbstractAsyncContextManager[object]]
) -> None:
    entered = asyncio.Event()

    async def write() -> None:
        async with hold(["x/everyone"]):
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(write())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _locked(files, "x/everyone") == [False]


async def test_an_error_factory_that_raises_propagates_its_error_and_releases_the_files(
    files: MemoryStoredFileOwnership,
) -> None:
    def error(_message: str) -> Exception:
        raise RuntimeError("the error factory failed")

    with pytest.raises(RuntimeError, match="the error factory failed"):
        async with hold_files_shared_with_everyone([("role r", _at("x/private"))], error):
            pytest.fail("a refused write never lands")
    assert _locked(files, "x/private") == [False]


class _FailingRecords(MemoryStoredFileOwnership):
    """Records whose hold fails on entry (``enter``) or at its exit after the block (``exit``)."""

    def __init__(self, fail: str) -> None:
        super().__init__()
        self._fail = fail

    @asynccontextmanager
    async def held(self, resource_ids: Collection[str]) -> AsyncIterator[HeldMemoryRecords]:
        if self._fail == "enter":
            raise ConnectionError("the records store is down")
        async with super().held(resource_ids) as held:
            yield held
        raise ConnectionError("the records' commit failed")


@_FORMS
@pytest.mark.parametrize(("fail", "entered"), [("enter", False), ("exit", True)])
async def test_a_hold_that_fails_on_entry_or_at_its_exit_propagates_its_error(
    monkeypatch: pytest.MonkeyPatch,
    files: MemoryStoredFileOwnership,
    hold: Callable[[list[str]], AbstractAsyncContextManager[object]],
    fail: str,
    entered: bool,
) -> None:
    from .._fakes.stored_file_ownership import install_stored_file_ownership

    failing = install_stored_file_ownership(monkeypatch, _FailingRecords(fail))
    failing.records.update(files.records)
    ran: list[bool] = []
    with pytest.raises(ConnectionError):
        async with hold(["x/everyone"]):
            ran.append(True)
    assert ran == ([True] if entered else [])
    assert _locked(failing, "x/everyone") == [False]


async def test_with_access_control_off_nothing_is_held_and_no_share_state_is_read(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership
) -> None:
    set_ownership_gate(monkeypatch, enable=False)
    holds = _recorded_holds(monkeypatch, files)
    reads: list[list[str]] = []
    get_many = files.get_many

    async def _recorded(resource_ids: Collection[str]) -> dict[str, StoredFileOwnership]:
        reads.append(sorted(resource_ids))
        return await get_many(resource_ids)

    monkeypatch.setattr(files, "get_many", _recorded)
    async with hold_files_shared_with_everyone(
        [("setting A", _at("x/private")), ("role r", _at("x/named"))], LookupError
    ):
        assert _locked(files, "x/private", "x/named") == [False, False]
    assert holds == []
    assert reads == []


async def test_with_access_control_off_a_file_the_records_lack_is_still_refused_with_the_existence_line(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership
) -> None:
    set_ownership_gate(monkeypatch, enable=False)
    with pytest.raises(LookupError) as caught:
        async with hold_files_shared_with_everyone([("setting A", _at("x/absent", "x/private"))], LookupError):
            pytest.fail("a refused write never lands")
    assert str(caught.value) == "stored id 'x/absent' at condition is not a stored template"


# -- several configurations in one hold ----------------------------------------------------------


async def test_several_configurations_take_one_hold_and_each_gets_its_own_verdict(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership
) -> None:
    holds = _recorded_holds(monkeypatch, files)
    configurations = {
        "a": ("role a", _at("x/everyone")),
        "b": ("role b", _at("x/private", "x/everyone")),
        "c": ("role c", _at("x/absent", "x/named")),
        "d": ("role d", []),
    }
    async with hold_files_shared_with_everyone_per_configuration(configurations) as refusals:
        assert _locked(files, "x/everyone", "x/private", "x/named") == [True, True, True]
    assert refusals == {
        "b": "role b names file x/private, which is not shared with everyone",
        "c": "stored id 'x/absent' at condition is not a stored template",
    }
    assert holds == [["x/absent", "x/everyone", "x/named", "x/private"]]
    assert _locked(files, "x/everyone", "x/private", "x/named") == [False, False, False]


async def test_several_configurations_with_access_control_off_hold_nothing_and_keep_the_existence_verdicts(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership
) -> None:
    set_ownership_gate(monkeypatch, enable=False)
    holds = _recorded_holds(monkeypatch, files)
    configurations = {"a": ("role a", _at("x/private")), "b": ("role b", _at("x/absent"))}
    async with hold_files_shared_with_everyone_per_configuration(configurations) as refusals:
        pass
    assert refusals == {"b": "stored id 'x/absent' at condition is not a stored template"}
    assert holds == []


async def test_a_raise_inside_the_block_of_several_configurations_releases_the_files(
    files: MemoryStoredFileOwnership,
) -> None:
    with pytest.raises(OSError, match="import failed"):
        async with hold_files_shared_with_everyone_per_configuration({"a": ("role a", _at("x/everyone"))}):
            raise OSError("import failed")
    assert _locked(files, "x/everyone") == [False]
