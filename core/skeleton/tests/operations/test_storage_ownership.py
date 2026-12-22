"""A stored file as an owned record across its two doors, storage and template: the owner stamped at
upload, the owner's writes, the share act, the reach, and a render's use of each stored file it loads."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from contextlib import asynccontextmanager
from typing import Any

import pytest
from tai42_contract.ownership import OwnerUnboundError, RecordDisabledError, RecordOutOfReachError
from tai42_contract.storage import Storage
from tai42_contract.template import TemplatedText
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until

from tai42_skeleton.app import instance
from tai42_skeleton.authz.execution import bind_internal_identity
from tai42_skeleton.operations import BadRequestError, ConflictError, NotFoundError
from tai42_skeleton.operations import storage as storage_ops
from tai42_skeleton.operations import templates as templates_ops
from tai42_skeleton.operations._broadcast import FleetBroadcastError
from tai42_skeleton.routers import storage as storage_router
from tai42_skeleton.storage.ownership import (
    StoredFileOwnership,
    StoredFileRecordHomeRefusalError,
    stored_file_registration,
)
from tai42_skeleton.storage.provider_records import STORED_FILE_RECORDS_PREFIX
from tai42_skeleton.storage.stored_files import StoredFileRecordLandingError, StoredFileRecordsRemovalError

from .._fakes.bus import FakeBus
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.gated_stored_files import stage_gated_stored_files
from .._fakes.owner_share import record_held_checks, record_key_checks, record_share_and_publish
from .._fakes.stored_file_ownership import (
    FailingClaimOrHoldLandings,
    HeldMemoryRecords,
    HomeRefusedClaimLandings,
    MemoryStoredFileOwnership,
    install_stored_file_ownership,
)
from .._http_requests import json_request, path_params_request


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> MemoryStoredFileOwnership:
    """A content store over a recording provider, its ownership records in memory, access control on."""
    return stage_gated_stored_files(monkeypatch)


def _stored() -> Storage:
    provider = instance.app.storage.provider
    assert provider is not None
    return provider


async def _as(principal: str, act: Callable[[], Awaitable[Any]]) -> Any:
    with bound_caller_identity(principal):
        return await act()


async def _upload(principal: str, resource_id: str, text: str = "hello") -> Any:
    return await _as(principal, lambda: storage_ops.upload_resource(resource_id, content_text=text))


async def _listed(principal: str) -> list[str]:
    return [row["id"] for row in (await _as(principal, storage_ops.list_resources))["resources"]]


async def test_an_upload_of_a_new_id_is_owned_by_the_acting_principal_private_and_enabled(
    files: MemoryStoredFileOwnership,
) -> None:
    await _upload("alice", "notes/a.txt")
    record = files.records["notes/a.txt"]
    assert (record.owner, record.visibility, record.shared_with, record.enabled) == ("alice", "private", None, True)
    (row,) = (await _as("alice", storage_ops.list_resources))["resources"]
    assert (row["id"], row["owner"], row["visibility"], row["enabled"]) == ("notes/a.txt", "alice", "private", True)


async def test_an_upload_with_no_acting_principal_is_refused_and_writes_nothing(
    files: MemoryStoredFileOwnership,
) -> None:
    with pytest.raises(OwnerUnboundError, match=r"^a record of kind file has no owner"):
        await storage_ops.upload_resource("a.txt", content_text="x")
    assert files.records == {}
    assert await _stored().list() == []


async def test_a_private_file_is_out_of_another_principal_s_reach_for_every_act(
    files: MemoryStoredFileOwnership,
) -> None:
    await _upload("alice", "a.txt")
    assert await _listed("bob") == []
    refused = [
        lambda: storage_ops.stat_resource("a.txt"),
        lambda: storage_ops.read_resource("a.txt"),
        lambda: storage_ops.upload_resource("a.txt", content_text="over"),
        lambda: storage_ops.delete_resource("a.txt"),
        lambda: storage_ops.share_resource("a.txt", "*"),
        lambda: storage_ops.unshare_resource("a.txt"),
    ]
    for act in refused:
        with pytest.raises(RecordOutOfReachError, match=r"^file a.txt is not yours or does not exist$"):
            await _as("bob", act)
    assert (await _stored().load("a.txt")) == "hello"
    assert files.records["a.txt"].owner == "alice"


async def test_an_object_with_no_ownership_record_is_no_stored_file(files: MemoryStoredFileOwnership) -> None:
    await _stored().upload("loose.txt", "x")
    assert await _listed("alice") == []
    with pytest.raises(RecordOutOfReachError, match=r"^file loose.txt is not yours or does not exist$"):
        await _as("alice", lambda: storage_ops.read_resource("loose.txt"))


class _WriteAfterRead(MemoryStoredFileOwnership):
    """The records, with another request's act landing on a key right after its next read.

    The read answers the record as it stood before the act: the interleaving of two requests
    that both read the key before either writes it.
    """

    def __init__(self) -> None:
        super().__init__()
        self.landing: dict[str, Callable[[], Awaitable[Any]]] = {}

    async def get(self, resource_id: str) -> StoredFileOwnership | None:
        read = self.records.get(resource_id)
        act = self.landing.pop(resource_id, None)
        if act is not None:
            await act()
        return read


@pytest.fixture
def raced(files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch) -> _WriteAfterRead:
    """The content store of ``files``, its records a :class:`_WriteAfterRead`."""
    return install_stored_file_ownership(monkeypatch, _WriteAfterRead())


async def _upload_template(principal: str, path: str, content: str = "hello") -> Any:
    return await _as(principal, lambda: templates_ops.upload_template(path, content))


_WRITE_DOORS = pytest.mark.parametrize("door", [_upload, _upload_template], ids=["storage", "template"])


@_WRITE_DOORS
async def test_an_upload_to_a_key_holding_an_object_that_is_no_stored_file_is_refused_writing_nothing(
    files: MemoryStoredFileOwnership, door: Callable[..., Awaitable[Any]]
) -> None:
    await _stored().upload("loose.txt", "another's")
    with pytest.raises(
        ConflictError, match=r"^cannot store 'loose.txt': an object that is no stored file holds that key$"
    ):
        await door("alice", "loose.txt", "over")
    assert (await _stored().load("loose.txt")) == "another's"
    assert files.records == {}


@_WRITE_DOORS
async def test_a_first_write_racing_another_principal_s_claim_is_refused_as_out_of_reach(
    raced: _WriteAfterRead, door: Callable[..., Awaitable[Any]]
) -> None:
    async def alice_claims() -> None:
        raced.own("a.txt", "alice")

    raced.landing["a.txt"] = alice_claims
    with pytest.raises(RecordOutOfReachError, match=r"^file a.txt is not yours or does not exist$"):
        await door("bob", "a.txt", "bob's")
    assert raced.records["a.txt"].owner == "alice"
    assert await _stored().list() == []


@_WRITE_DOORS
async def test_a_first_write_racing_another_principal_s_whole_create_is_refused_as_out_of_reach(
    raced: _WriteAfterRead, door: Callable[..., Awaitable[Any]]
) -> None:
    raced.landing["a.txt"] = lambda: door("alice", "a.txt", "alice's")
    with pytest.raises(RecordOutOfReachError, match=r"^file a.txt is not yours or does not exist$"):
        await door("bob", "a.txt", "bob's")
    assert raced.records["a.txt"].owner == "alice"
    assert (await _stored().load("a.txt")) == "alice's"


@_WRITE_DOORS
async def test_two_first_writes_of_a_key_by_one_principal_make_the_second_its_edit(
    raced: _WriteAfterRead, door: Callable[..., Awaitable[Any]]
) -> None:
    raced.landing["a.txt"] = lambda: door("alice", "a.txt", "first")
    await door("alice", "a.txt", "second")
    assert raced.records["a.txt"].owner == "alice"
    assert (await _stored().load("a.txt")) == "second"


async def test_the_owner_s_upload_over_its_file_shared_since_its_read_is_refused_and_keeps_the_share(
    raced: _WriteAfterRead,
) -> None:
    await _upload("alice", "a.txt")
    raced.landing["a.txt"] = lambda: _as("alice", lambda: storage_ops.share_resource("a.txt", ["bob"]))
    with pytest.raises(ConflictError, match=r"^cannot store 'a\.txt': the stored file changed since it was read$"):
        await _upload("alice", "a.txt", "second")
    assert (raced.records["a.txt"].owner, raced.records["a.txt"].shared_with) == ("alice", ["bob"])
    assert (await _stored().load("a.txt")) == "hello"


@pytest.fixture
def share_events(files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The act's key check, owner-standing share and fleet publish, in order."""
    bus = FakeBus(remotes=["serve-w1"])
    monkeypatch.setattr(instance.app, "_bus", bus)
    events = record_share_and_publish(monkeypatch, bus)
    record_key_checks(monkeypatch, _stored(), events)
    record_held_checks(monkeypatch, instance.app.storage.resource_manager, events)
    return events


async def test_a_create_holds_the_share_and_the_claim_for_its_key_check_and_its_object_write(
    files: MemoryStoredFileOwnership, share_events: list[str]
) -> None:
    await _upload("alice", "a.txt")

    assert share_events == ["share held", "stat", "share released", "publish"]
    assert files.records["a.txt"].owner == "alice"


async def test_an_edit_holds_the_share_for_the_object_s_write_and_writes_no_record(
    files: MemoryStoredFileOwnership, share_events: list[str]
) -> None:
    await _upload("alice", "a.txt")
    record = files.records["a.txt"]
    share_events.clear()

    await _upload("alice", "a.txt", "second")

    assert share_events == ["share held", "share released", "publish"]
    assert files.records == {"a.txt": record}
    assert files.records["a.txt"] is record
    assert (await _stored().load("a.txt")) == "second"


async def test_a_delete_holds_the_share_for_its_holders_read_the_delete_and_the_removal(
    files: MemoryStoredFileOwnership, share_events: list[str]
) -> None:
    await _upload("alice", "a.txt")
    share_events.clear()

    await _as("alice", lambda: storage_ops.delete_resource("a.txt"))

    assert share_events == ["share held", "holders", "share released", "publish"]
    assert files.records == {}
    assert await _stored().list() == []


async def test_a_directory_delete_over_three_owners_files_holds_one_share_for_every_owner(
    files: MemoryStoredFileOwnership, share_events: list[str]
) -> None:
    for owner in ("alice", "bob", "carol"):
        await _upload(owner, f"t/{owner}.txt")
    share_events.clear()

    async with bind_internal_identity():
        await storage_ops.delete_dir("t")

    assert share_events == ["share held", "holders", "share released", "publish"]
    assert files.records == {}
    assert await _stored().list() == []


class _RemovalFails(MemoryStoredFileOwnership):
    """The records, whose held writes fail to land, as a dropped connection fails them, writing nothing."""

    @asynccontextmanager
    async def held(self, resource_ids: Collection[str]) -> AsyncIterator[HeldMemoryRecords]:
        async with super().held(resource_ids) as held:
            yield held
            raise ConnectionError("the connection dropped")


@pytest.fixture
def removal_fails(files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch) -> _RemovalFails:
    """The content store of ``files``, its records a :class:`_RemovalFails`."""
    return install_stored_file_ownership(monkeypatch, _RemovalFails())


_EVERY_DELETE = pytest.mark.parametrize(
    ("delete", "deleted_ids", "objects_left"),
    [
        (lambda: storage_ops.delete_resource("dir/a.txt"), ["dir/a.txt"], ["dir/b.txt"]),
        (lambda: templates_ops.delete_template("dir/a.txt"), ["dir/a.txt"], ["dir/b.txt"]),
        (lambda: storage_ops.delete_dir("dir"), ["dir/a.txt", "dir/b.txt"], []),
        (lambda: templates_ops.delete_template_dir("dir"), ["dir/a.txt", "dir/b.txt"], []),
    ],
    ids=["storage-file", "template-file", "storage-directory", "template-directory"],
)


@_EVERY_DELETE
async def test_a_delete_whose_record_removal_fails_still_publishes_the_eviction_and_raises(
    removal_fails: _RemovalFails,
    share_events: list[str],
    delete: Callable[[], Awaitable[Any]],
    deleted_ids: list[str],
    objects_left: list[str],
) -> None:
    await _upload("alice", "dir/a.txt")
    await _upload("alice", "dir/b.txt")
    share_events.clear()

    with pytest.raises(FleetBroadcastError) as caught:
        await _as("alice", delete)

    removal = caught.value.__cause__
    assert isinstance(removal, StoredFileRecordsRemovalError)
    assert removal.resource_ids == deleted_ids
    assert isinstance(removal.__cause__, ConnectionError)
    assert caught.value.report.op == "evict_template"
    assert share_events == ["share held", "holders", "share released", "publish"]
    assert sorted(await _stored().list()) == objects_left
    assert sorted(removal_fails.records) == ["dir/a.txt", "dir/b.txt"]


class _DeletedAfterListing(MemoryStoredFileOwnership):
    """The records, with another request's delete of a key landing right after the next read under a prefix.

    The read answers the records as they stood before that delete: two directory deletes that both
    list the key before either removes it.
    """

    def __init__(self) -> None:
        super().__init__()
        self.deleted_after_read: str | None = None

    async def read_under(self, prefix: str) -> list[tuple[str, StoredFileOwnership]]:
        read = await super().read_under(prefix)
        resource_id, self.deleted_after_read = self.deleted_after_read, None
        if resource_id is not None:
            self.records.pop(resource_id)
            await _stored().delete(resource_id)
        return read


@pytest.mark.parametrize(
    "delete_dir", [storage_ops.delete_dir, templates_ops.delete_template_dir], ids=["storage", "template"]
)
async def test_a_directory_delete_whose_listed_file_lost_its_record_before_the_delete_is_refused_and_leaves_the_rest(
    files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch, delete_dir: Callable[[str], Awaitable[Any]]
) -> None:
    listed = install_stored_file_ownership(monkeypatch, _DeletedAfterListing())
    await _upload("alice", "dir/a.txt")
    await _upload("alice", "dir/b.txt")
    listed.deleted_after_read = "dir/a.txt"

    with pytest.raises(ConflictError, match=r"'dir/a\.txt'"):
        await _as("alice", lambda: delete_dir("dir"))

    assert list(listed.records) == ["dir/b.txt"]
    assert await _stored().list() == ["dir/b.txt"]


class _ReclaimedBy(MemoryStoredFileOwnership):
    """The records, with another principal's create of a key landing right after the delete's one read of it.

    Right after that read, the key's record and object go, ``bob`` uploads the key anew, and
    ``after_reclaim`` runs; the read answers the record as it stood before.
    """

    def __init__(self, after_reclaim: Callable[[], None]) -> None:
        super().__init__()
        self.reclaim: str | None = None
        self._after_reclaim = after_reclaim

    async def _reclaim_once_read(self) -> None:
        resource_id, self.reclaim = self.reclaim, None
        if resource_id is None:
            return
        self.records.pop(resource_id)
        await _stored().delete(resource_id)
        await _upload("bob", resource_id, "bob's text")
        self._after_reclaim()


class _ReclaimedAfterGet(_ReclaimedBy):
    """A single-file delete's read of its record, followed by the key's re-claim."""

    async def get(self, resource_id: str) -> StoredFileOwnership | None:
        read = await super().get(resource_id)
        if resource_id == self.reclaim:
            await self._reclaim_once_read()
        return read


class _ReclaimedAfterListing(_ReclaimedBy):
    """A directory delete's listing of the records, followed by the key's re-claim."""

    async def read_under(self, prefix: str) -> list[tuple[str, StoredFileOwnership]]:
        read = await super().read_under(prefix)
        await self._reclaim_once_read()
        return read


@pytest.mark.parametrize(
    ("delete", "reclaimed"),
    [
        (lambda: storage_ops.delete_resource("dir/a.txt"), _ReclaimedAfterGet),
        (lambda: templates_ops.delete_template("dir/a.txt"), _ReclaimedAfterGet),
        (lambda: storage_ops.delete_dir("dir"), _ReclaimedAfterListing),
        (lambda: templates_ops.delete_template_dir("dir"), _ReclaimedAfterListing),
    ],
    ids=["storage-file", "template-file", "storage-directory", "template-directory"],
)
async def test_a_delete_whose_key_another_principal_claimed_since_its_read_is_refused_and_leaves_the_new_file(
    files: MemoryStoredFileOwnership,
    share_events: list[str],
    monkeypatch: pytest.MonkeyPatch,
    delete: Callable[[], Awaitable[Any]],
    reclaimed: type[_ReclaimedBy],
) -> None:
    records = install_stored_file_ownership(monkeypatch, reclaimed(share_events.clear))
    await _upload("alice", "dir/a.txt")
    await _upload("alice", "dir/b.txt")
    records.reclaim = "dir/a.txt"

    with pytest.raises(ConflictError, match=r"'dir/a\.txt'"):
        await _as("alice", delete)

    assert {resource_id: record.owner for resource_id, record in records.records.items()} == {
        "dir/a.txt": "bob",
        "dir/b.txt": "alice",
    }
    assert (await _stored().load("dir/a.txt")) == "bob's text"
    assert (await _stored().load("dir/b.txt")) == "hello"
    assert share_events == ["share held", "share released"]


class _DeletedAfterGet(MemoryStoredFileOwnership):
    """The records, with alice's whole delete of a key landing right after the act's read of it.

    With ``then_bob``, ``bob``'s create of the key lands next. The read answers the record as it
    stood before.
    """

    def __init__(self) -> None:
        super().__init__()
        self.key: str | None = None
        self.then_bob = False

    async def get(self, resource_id: str) -> StoredFileOwnership | None:
        read = await super().get(resource_id)
        if resource_id == self.key:
            self.key = None
            await _as("alice", lambda: storage_ops.delete_resource(resource_id))
            if self.then_bob:
                await _upload("bob", resource_id, "bob's text")
        return read


async def test_an_edit_whose_file_was_deleted_since_its_read_is_refused_and_leaves_the_key_free(
    files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch
) -> None:
    raced = install_stored_file_ownership(monkeypatch, _DeletedAfterGet())
    await _upload("alice", "a.txt", "first")
    raced.key = "a.txt"

    with pytest.raises(ConflictError, match=r"^cannot store 'a\.txt': the stored file changed since it was read$"):
        await _upload("alice", "a.txt", "second")

    assert raced.records == {}
    assert await _stored().list() == []
    await _upload("bob", "a.txt", "bob's text")
    assert raced.records["a.txt"].owner == "bob"


@pytest.mark.parametrize("then_bob", [False, True], ids=["deleted", "deleted-then-claimed"])
@pytest.mark.parametrize(
    ("act", "share_first"),
    [
        (lambda: storage_ops.share_resource("a.txt", ["carol"]), False),
        (lambda: storage_ops.unshare_resource("a.txt"), True),
    ],
    ids=["share", "unshare"],
)
async def test_a_share_whose_file_changed_since_its_read_is_refused_and_writes_no_record(
    files: MemoryStoredFileOwnership,
    monkeypatch: pytest.MonkeyPatch,
    act: Callable[[], Awaitable[Any]],
    share_first: bool,
    then_bob: bool,
) -> None:
    raced = install_stored_file_ownership(monkeypatch, _DeletedAfterGet())
    await _upload("alice", "a.txt")
    if share_first:
        await _as("alice", lambda: storage_ops.share_resource("a.txt", ["carol"]))
    raced.key = "a.txt"
    raced.then_bob = then_bob

    with pytest.raises(ConflictError, match=r"'a\.txt': the stored file changed since it was read$"):
        await _as("alice", act)

    if then_bob:
        record = raced.records["a.txt"]
        assert (record.owner, record.visibility) == ("bob", "private")
        assert (await _as("bob", lambda: storage_ops.read_resource("a.txt")))["content"] == "bob's text"
        with pytest.raises(RecordOutOfReachError):
            await _as("carol", lambda: storage_ops.read_resource("a.txt"))
    else:
        assert raced.records == {}
        assert await _stored().list() == []


class _DeletedAfterFullRead(_DeletedAfterGet):
    """The records, with the race :class:`_DeletedAfterGet` stages landing after the next full read instead."""

    async def read_all(self) -> list[tuple[str, StoredFileOwnership]]:
        read = await super().read_all()
        resource_id, self.key = self.key, None
        if resource_id is not None:
            await _as("alice", lambda: storage_ops.delete_resource(resource_id))
            if self.then_bob:
                await _upload("bob", resource_id, "bob's text")
        return read


@pytest.mark.parametrize("then_bob", [False, True], ids=["deleted", "deleted-then-claimed"])
async def test_a_registration_rewrite_of_a_file_changed_since_its_read_is_out_of_reach_and_writes_no_record(
    files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch, then_bob: bool
) -> None:
    raced = install_stored_file_ownership(monkeypatch, _DeletedAfterFullRead())
    await _upload("alice", "a.txt")
    raced.key = "a.txt"
    raced.then_bob = then_bob

    with pytest.raises(RecordOutOfReachError):
        await stored_file_registration().write_enabled("a.txt", False)

    if then_bob:
        record = raced.records["a.txt"]
        assert (record.owner, record.enabled) == ("bob", True)
        assert (await _stored().load("a.txt")) == "bob's text"
    else:
        assert raced.records == {}
        assert await _stored().list() == []


async def test_a_create_whose_object_write_fails_leaves_no_record_and_raises(
    files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _write_fails(path: str, content: str) -> None:
        raise ConnectionError("the provider dropped the write")

    monkeypatch.setattr(_stored(), "upload", _write_fails)

    with pytest.raises(ConnectionError, match="the provider dropped the write"):
        await _upload("alice", "a.txt")

    assert files.records == {}


@_WRITE_DOORS
async def test_a_create_whose_record_fails_to_land_after_its_object_write_raises_naming_the_key_and_the_fault(
    files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch, door: Callable[..., Awaitable[Any]]
) -> None:
    unlanded = install_stored_file_ownership(monkeypatch, FailingClaimOrHoldLandings("claim"))

    with pytest.raises(StoredFileRecordLandingError) as caught:
        await door("alice", "a.txt")

    assert caught.value.resource_id == "a.txt"
    assert str(caught.value) == (
        "stored a.txt; the landing of its record raised, so it may or may not stand: "
        f"{FailingClaimOrHoldLandings.LANDING_ERROR}"
    )
    assert isinstance(caught.value.__cause__, ConnectionError)
    assert await _stored().list() == ["a.txt"]
    assert unlanded.records == {}


@_WRITE_DOORS
async def test_a_create_whose_record_the_home_refuses_removes_its_object_and_raises_the_refusal(
    files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch, door: Callable[..., Awaitable[Any]]
) -> None:
    refused = install_stored_file_ownership(monkeypatch, HomeRefusedClaimLandings())

    with pytest.raises(StoredFileRecordHomeRefusalError, match=f"^{HomeRefusedClaimLandings.HOME_REFUSAL}$"):
        await door("alice", "a.txt")

    assert await _stored().list() == []
    assert refused.records == {}


class _SlowWrite:
    """The provider's next object write: it lands, sets ``started``, then waits for ``release``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.started, self.release = asyncio.Event(), asyncio.Event()
        provider = _stored()
        real_upload = provider.upload

        async def _slow_upload(path: str, content: str) -> None:
            await real_upload(path, content)
            if self.started.is_set():
                return
            self.started.set()
            await park_until(self.release)

        monkeypatch.setattr(provider, "upload", _slow_upload)


async def test_an_edit_holds_its_record_through_its_object_write_so_a_delete_of_the_key_waits_for_it(
    files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _upload("alice", "a.txt", "first")
    slow = _SlowWrite(monkeypatch)
    edit = asyncio.create_task(_upload("alice", "a.txt", "second"))
    await asyncio.wait_for(slow.started.wait(), WAIT_TIMEOUT_S)
    delete = asyncio.create_task(_as("alice", lambda: storage_ops.delete_resource("a.txt")))
    try:
        await asyncio.sleep(0.05)
        assert not delete.done()
    finally:
        slow.release.set()
    await asyncio.gather(edit, delete)

    assert files.records == {}
    assert await _stored().list() == []


async def test_a_second_create_during_the_first_s_object_write_waits_and_is_the_first_s_owner_s_edit(
    files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow = _SlowWrite(monkeypatch)
    first = asyncio.create_task(_upload("alice", "a.txt", "first"))
    await asyncio.wait_for(slow.started.wait(), WAIT_TIMEOUT_S)
    second = asyncio.create_task(_upload("alice", "a.txt", "second"))
    try:
        await asyncio.sleep(0.05)
        assert not second.done()
    finally:
        slow.release.set()
    await asyncio.gather(first, second)

    assert {resource_id: record.owner for resource_id, record in files.records.items()} == {"a.txt": "alice"}
    assert (await _stored().load("a.txt")) == "second"


async def test_another_principal_s_create_during_the_first_s_object_write_waits_and_is_refused_as_out_of_reach(
    files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow = _SlowWrite(monkeypatch)
    first = asyncio.create_task(_upload("alice", "a.txt", "first"))
    await asyncio.wait_for(slow.started.wait(), WAIT_TIMEOUT_S)
    second = asyncio.create_task(_upload("bob", "a.txt", "bob's"))
    try:
        await asyncio.sleep(0.05)
        assert not second.done()
    finally:
        slow.release.set()
    await first
    with pytest.raises(RecordOutOfReachError, match=r"^file a.txt is not yours or does not exist$"):
        await second

    assert {resource_id: record.owner for resource_id, record in files.records.items()} == {"a.txt": "alice"}
    assert (await _stored().load("a.txt")) == "first"


class _DeletedAfterClaimFound(_WriteAfterRead):
    """The records, with alice's whole delete of a key landing right after a claim of it found its record."""

    def __init__(self) -> None:
        super().__init__()
        self.delete_after_found: str | None = None

    @asynccontextmanager
    async def claim_or_hold(self, resource_id: str, ownership: StoredFileOwnership) -> AsyncIterator[HeldMemoryRecords]:
        found = False
        try:
            async with super().claim_or_hold(resource_id, ownership) as claim:
                found = resource_id in claim.records
                yield claim
        finally:
            if found and resource_id == self.delete_after_found:
                self.delete_after_found = None
                await _as("alice", lambda: storage_ops.delete_resource(resource_id))


async def test_a_first_write_whose_found_record_was_deleted_before_its_edit_is_refused_as_changed(
    files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch
) -> None:
    raced = install_stored_file_ownership(monkeypatch, _DeletedAfterClaimFound())
    raced.landing["a.txt"] = lambda: _upload("alice", "a.txt", "first")
    raced.delete_after_found = "a.txt"

    with pytest.raises(ConflictError, match=r"^cannot store 'a\.txt': the stored file changed since it was read$"):
        await _upload("alice", "a.txt", "second")

    assert raced.records == {}
    assert await _stored().list() == []


async def test_a_delete_of_a_stored_file_whose_object_is_already_absent_removes_its_record(
    files: MemoryStoredFileOwnership,
) -> None:
    await _upload("alice", "a.txt")
    await _stored().delete("a.txt")

    assert await _as("alice", lambda: storage_ops.delete_resource("a.txt")) == {"id": "a.txt", "deleted": True}
    assert files.records == {}


async def test_a_share_lets_the_sharee_read_and_never_write_and_the_unshare_takes_it_back(
    files: MemoryStoredFileOwnership,
) -> None:
    await _upload("alice", "a.txt")
    shared = await _as("alice", lambda: storage_ops.share_resource("a.txt", ["bob"]))
    assert (shared.name, shared.visibility, shared.shared_with) == ("a.txt", "shared", ["bob"])
    assert await _listed("bob") == ["a.txt"]
    assert await _listed("carol") == []
    assert (await _as("bob", lambda: storage_ops.read_resource("a.txt")))["content"] == "hello"
    with pytest.raises(RecordOutOfReachError):
        await _as("bob", lambda: storage_ops.delete_resource("a.txt"))

    await _as("alice", lambda: storage_ops.unshare_resource("a.txt"))
    assert await _listed("bob") == []


async def test_a_share_with_everyone_reaches_every_principal(files: MemoryStoredFileOwnership) -> None:
    await _upload("alice", "a.txt")
    await _as("alice", lambda: storage_ops.share_resource("a.txt", "*"))
    assert await _listed("carol") == ["a.txt"]


async def test_a_disabled_file_is_read_by_its_owner_and_refused_to_a_sharee(files: MemoryStoredFileOwnership) -> None:
    await _upload("alice", "a.txt")
    await _as("alice", lambda: storage_ops.share_resource("a.txt", ["bob"]))
    files.records["a.txt"] = files.records["a.txt"].model_copy(update={"enabled": False})

    assert (await _as("alice", lambda: storage_ops.read_resource("a.txt")))["content"] == "hello"
    assert await _listed("alice") == ["a.txt"]
    assert await _listed("bob") == []
    with pytest.raises(RecordDisabledError, match=r"^file a.txt is disabled$"):
        await _as("bob", lambda: storage_ops.read_resource("a.txt"))
    with pytest.raises(RecordDisabledError, match=r"^file a.txt is disabled$"):
        await _as("bob", lambda: storage_ops.stat_resource("a.txt"))


async def test_a_download_is_a_read_of_the_file(files: MemoryStoredFileOwnership) -> None:
    await _upload("alice", "a.txt")
    await _as("alice", lambda: storage_ops.share_resource("a.txt", ["bob"]))
    files.records["a.txt"] = files.records["a.txt"].model_copy(update={"enabled": False})
    request = path_params_request(resource_id="a.txt")

    owner_download = await _as("alice", lambda: storage_router.download_resource(request))
    assert (owner_download.status_code, owner_download.body) == (200, b"hello")
    sharee_download = await _as("bob", lambda: storage_router.download_resource(request))
    assert (sharee_download.status_code, sharee_download.body) == (409, b'{"error":"file a.txt is disabled"}')
    stranger_download = await _as("carol", lambda: storage_router.download_resource(request))
    assert stranger_download.status_code == 404


async def test_a_delete_removes_the_file_and_its_record(files: MemoryStoredFileOwnership) -> None:
    await _upload("alice", "a.txt")
    await _as("alice", lambda: storage_ops.delete_resource("a.txt"))
    assert files.records == {}
    assert await _stored().list() == []


async def test_a_directory_delete_deletes_the_caller_s_own_files_under_it_and_nothing_else(
    files: MemoryStoredFileOwnership,
) -> None:
    await _upload("alice", "dir/a.txt")
    await _upload("bob", "dir/b.txt")
    await _stored().upload("dir/loose.txt", "x")

    await _as("alice", lambda: storage_ops.delete_dir("dir"))

    assert sorted(files.records) == ["dir/b.txt"]
    assert sorted(await _stored().list()) == ["dir/b.txt", "dir/loose.txt"]


async def test_a_directory_holding_none_of_the_caller_s_files_is_not_found(files: MemoryStoredFileOwnership) -> None:
    await _upload("bob", "dir/b.txt")
    await _stored().upload("dir/loose.txt", "x")
    with pytest.raises(NotFoundError, match=r"^directory 'dir' holds no file of yours or does not exist$"):
        await _as("alice", lambda: storage_ops.delete_dir("dir"))
    assert sorted(await _stored().list()) == ["dir/b.txt", "dir/loose.txt"]


class _ListedByPrefix(MemoryStoredFileOwnership):
    """The records, each read under a prefix recorded; a read of every record refused."""

    def __init__(self) -> None:
        super().__init__()
        self.prefixes: list[str] = []

    async def read_all(self) -> list[tuple[str, StoredFileOwnership]]:
        raise AssertionError("every record was read")

    async def read_under(self, prefix: str) -> list[tuple[str, StoredFileOwnership]]:
        self.prefixes.append(prefix)
        return await super().read_under(prefix)


@pytest.mark.parametrize(
    "delete_dir", [storage_ops.delete_dir, templates_ops.delete_template_dir], ids=["storage", "template"]
)
async def test_a_directory_delete_reads_the_records_under_the_directory_alone(
    files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch, delete_dir: Callable[[str], Awaitable[Any]]
) -> None:
    listed = install_stored_file_ownership(monkeypatch, _ListedByPrefix())
    await _upload("alice", "dir/a.txt")
    await _upload("alice", "dir-b.txt")
    await _upload("alice", "other/c.txt")

    await _as("alice", lambda: delete_dir("dir"))

    assert listed.prefixes == ["dir/"]
    assert sorted(listed.records) == ["dir-b.txt", "other/c.txt"]
    assert sorted(await _stored().list()) == ["dir-b.txt", "other/c.txt"]


_RESERVED_KEY = f"{STORED_FILE_RECORDS_PREFIX}a.txt"
_RESERVED_REFUSAL = (
    f"^key {re.escape(_RESERVED_KEY)} is under the platform's reserved prefix {re.escape(STORED_FILE_RECORDS_PREFIX)}$"
)


@_WRITE_DOORS
async def test_an_upload_under_the_reserved_prefix_is_refused_writing_nothing(
    files: MemoryStoredFileOwnership, door: Callable[..., Awaitable[Any]]
) -> None:
    with pytest.raises(BadRequestError, match=_RESERVED_REFUSAL):
        await door("alice", _RESERVED_KEY)
    assert files.records == {}
    assert await _stored().list() == []


@_WRITE_DOORS
async def test_an_edit_of_a_stored_file_under_the_reserved_prefix_is_refused_writing_nothing(
    files: MemoryStoredFileOwnership, door: Callable[..., Awaitable[Any]]
) -> None:
    record = files.own(_RESERVED_KEY, "alice")
    await _stored().upload(_RESERVED_KEY, "as it was")

    with pytest.raises(BadRequestError, match=_RESERVED_REFUSAL):
        await door("alice", _RESERVED_KEY)

    assert files.records == {_RESERVED_KEY: record}
    assert await _stored().load(_RESERVED_KEY) == "as it was"


@_WRITE_DOORS
async def test_an_upload_naming_the_reserved_prefix_s_directory_itself_is_refused_writing_nothing(
    files: MemoryStoredFileOwnership, door: Callable[..., Awaitable[Any]]
) -> None:
    directory = STORED_FILE_RECORDS_PREFIX.rstrip("/")
    refusal = (
        f"^key {re.escape(directory)} is under the platform's reserved prefix {re.escape(STORED_FILE_RECORDS_PREFIX)}$"
    )

    with pytest.raises(BadRequestError, match=refusal):
        await door("alice", directory)

    assert files.records == {}
    assert await _stored().list() == []


async def test_a_key_beside_the_reserved_prefix_is_a_stored_file_as_any_other(files: MemoryStoredFileOwnership) -> None:
    beside = STORED_FILE_RECORDS_PREFIX.rstrip("/") + "-notes/a.txt"
    await _upload("alice", beside)
    assert files.records[beside].owner == "alice"


async def test_a_delete_of_a_file_whose_object_is_gone_removes_its_record(files: MemoryStoredFileOwnership) -> None:
    await _upload("alice", "a.txt")
    await _stored().delete("a.txt")
    await _as("alice", lambda: storage_ops.delete_resource("a.txt"))
    assert files.records == {}


# -- the template door: the same stored file under the same key ------------------------------


async def test_a_template_upload_is_a_stored_file_owned_by_the_acting_principal(
    files: MemoryStoredFileOwnership,
) -> None:
    await _upload_template("alice", "t/a.j2")
    record = files.records["t/a.j2"]
    assert (record.owner, record.visibility, record.enabled) == ("alice", "private", True)
    assert await _as("alice", templates_ops.list_templates) == ["t/a.j2"]
    assert await _listed("alice") == ["t/a.j2"]
    assert (await _as("alice", lambda: storage_ops.read_resource("t/a.j2")))["content"] == "hello"


async def test_a_template_upload_with_no_acting_principal_is_refused_and_writes_nothing(
    files: MemoryStoredFileOwnership,
) -> None:
    with pytest.raises(OwnerUnboundError, match=r"^a record of kind file has no owner"):
        await templates_ops.upload_template("t/a.j2", "x")
    assert files.records == {}
    assert await _stored().list() == []


async def test_a_private_template_is_out_of_another_principal_s_reach_at_every_template_act(
    files: MemoryStoredFileOwnership,
) -> None:
    await _upload_template("alice", "t/a.j2")
    assert await _as("bob", templates_ops.list_templates) == []
    refused = [
        lambda: templates_ops.get_template("t/a.j2"),
        lambda: templates_ops.upload_template("t/a.j2", "over"),
        lambda: templates_ops.delete_template("t/a.j2"),
    ]
    for act in refused:
        with pytest.raises(RecordOutOfReachError, match=r"^file t/a.j2 is not yours or does not exist$"):
            await _as("bob", act)
    with pytest.raises(NotFoundError, match=r"^directory 't' holds no file of yours or does not exist$"):
        await _as("bob", lambda: templates_ops.delete_template_dir("t"))
    with pytest.raises(NotFoundError, match=r"not found"):
        await _as("bob", lambda: templates_ops.render_template(TemplatedText(id="t/a.j2")))
    assert (await _stored().load("t/a.j2")) == "hello"


async def test_an_object_with_no_ownership_record_is_no_template(files: MemoryStoredFileOwnership) -> None:
    await _stored().upload("loose.j2", "x")
    assert await _as("alice", templates_ops.list_templates) == []
    with pytest.raises(RecordOutOfReachError, match=r"^file loose.j2 is not yours or does not exist$"):
        await _as("alice", lambda: templates_ops.get_template("loose.j2"))
    with pytest.raises(RecordOutOfReachError, match=r"^file loose.j2 is not yours or does not exist$"):
        await _as("alice", lambda: templates_ops.delete_template("loose.j2"))


async def test_a_template_shared_with_a_principal_is_read_and_rendered_by_it_never_written(
    files: MemoryStoredFileOwnership,
) -> None:
    await _upload_template("alice", "t/a.j2", "hi {{ name }}")
    await _as("alice", lambda: storage_ops.share_resource("t/a.j2", ["bob"]))
    assert await _as("bob", templates_ops.list_templates) == ["t/a.j2"]
    assert (await _as("bob", lambda: templates_ops.get_template("t/a.j2")))["content"] == "hi {{ name }}"
    rendered = await _as("bob", lambda: templates_ops.render_template(TemplatedText(id="t/a.j2", kwargs={"name": "x"})))
    assert rendered == {"rendered": "hi x"}
    with pytest.raises(RecordOutOfReachError):
        await _as("bob", lambda: templates_ops.delete_template("t/a.j2"))


async def test_a_disabled_template_is_read_by_its_owner_and_rendered_by_nobody(
    files: MemoryStoredFileOwnership,
) -> None:
    await _upload_template("alice", "t/a.j2")
    files.records["t/a.j2"] = files.records["t/a.j2"].model_copy(update={"enabled": False})
    assert (await _as("alice", lambda: templates_ops.get_template("t/a.j2")))["content"] == "hello"
    with pytest.raises(RecordDisabledError, match=r"^file t/a.j2 is disabled$"):
        await _as("alice", lambda: templates_ops.render_template(TemplatedText(id="t/a.j2")))


async def test_a_render_including_another_principal_s_private_file_is_refused(
    files: MemoryStoredFileOwnership,
) -> None:
    await _upload_template("alice", "t/secret.j2", "SECRET")
    await _upload_template("bob", "t/page.j2", "page {% include 't/secret.j2' %}")
    await _as("bob", lambda: storage_ops.share_resource("t/page.j2", "*"))

    with pytest.raises(NotFoundError, match=r"its include 't/secret.j2' is not stored"):
        await _as("bob", lambda: templates_ops.render_template(TemplatedText(id="t/page.j2")))
    inline = TemplatedText(content="{% include 't/secret.j2' %}")
    with pytest.raises(NotFoundError, match=r"its include 't/secret.j2' is not stored"):
        await _as("bob", lambda: templates_ops.render_template(inline))
    assert await _as("alice", lambda: templates_ops.render_template(TemplatedText(id="t/page.j2"))) == {
        "rendered": "page SECRET"
    }


async def test_a_render_including_a_disabled_file_is_refused_as_disabled(files: MemoryStoredFileOwnership) -> None:
    await _upload_template("alice", "t/part.j2", "PART")
    await _upload_template("alice", "t/page.j2", "page {% include 't/part.j2' %}")
    assert await _as("alice", lambda: templates_ops.render_template(TemplatedText(id="t/page.j2"))) == {
        "rendered": "page PART"
    }
    files.records["t/part.j2"] = files.records["t/part.j2"].model_copy(update={"enabled": False})
    with pytest.raises(RecordDisabledError, match=r"^file t/part.j2 is disabled$"):
        await _as("alice", lambda: templates_ops.render_template(TemplatedText(id="t/page.j2")))


async def test_a_template_door_upload_is_a_stored_file_the_storage_door_deletes(
    files: MemoryStoredFileOwnership,
) -> None:
    await _upload_template("alice", "t/a.j2")
    await _as("alice", lambda: storage_ops.delete_resource("t/a.j2"))
    assert files.records == {}
    assert await _stored().list() == []


async def test_a_template_directory_delete_deletes_the_caller_s_own_files_under_it(
    files: MemoryStoredFileOwnership,
) -> None:
    await _upload_template("alice", "t/a.j2")
    await _upload_template("bob", "t/b.j2")
    await _as("alice", lambda: templates_ops.delete_template_dir("t"))
    assert sorted(files.records) == ["t/b.j2"]
    assert await _stored().list() == ["t/b.j2"]


async def test_the_registration_lists_by_owner_and_writes_enabled(files: MemoryStoredFileOwnership) -> None:
    await _upload("alice", "a.txt")
    await _upload("bob", "b.txt")
    registration = stored_file_registration()
    assert [row.name for row in await registration.list_by_owner("alice")] == ["a.txt"]
    await registration.write_enabled("a.txt", False)
    assert files.records["a.txt"].enabled is False
    with pytest.raises(RecordOutOfReachError):
        await registration.write_enabled("absent.txt", False)


async def test_an_upload_body_naming_an_ownership_field_is_refused_as_an_unknown_field(
    files: MemoryStoredFileOwnership,
) -> None:
    for field in ("owner", "visibility", "shared_with", "enabled", "transferred_by", "transferred_at"):
        body = {"id": "a.txt", "content_text": "x", field: "bob"}
        with pytest.raises(BadRequestError, match=r"^invalid storage upload: Extra inputs are not permitted$"):
            await storage_router._extract_upload(
                json_request("POST", "/api/storage/resources", body=body, after_body="disconnect")
            )
    assert files.records == {}
