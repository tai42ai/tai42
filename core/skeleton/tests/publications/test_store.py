"""The publications' store: the versions, the live one, an app's version under test and the settings' row.

Each case runs on the in-memory Postgres, and on a live one where ``TAI42_SKELETON_REAL_PG=1`` and
``TAI_DATABASE_DEFAULT_PG_*`` name it.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace

import pytest
from tai42_contract.publications import (
    PublicationOwnership,
    PublicationSettings,
    PublicationVersionBody,
    PublishedFiles,
    UploadSource,
)
from tai42_contract.versioning.errors import DocumentNotFoundError, DocumentVersionNotFoundError
from tai42_contract.versioning.models import DocumentRecord
from tai42_kit.clients import client_ctx
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S

import tai42_skeleton.versioning.store as versioning_store
from tai42_skeleton.operations import ConflictError
from tai42_skeleton.publications.bodies import content_body, empty_body, stored_body
from tai42_skeleton.publications.settings_store import (
    HeldPublicationSettings,
    PublicationSettingsRow,
    publication_settings_store,
)
from tai42_skeleton.publications.store import PublicationRecord, PublicationStore, publication_store
from tai42_skeleton.versioning.restore_checks import body_reader, restore_check_opener

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains
from .._store_sql import execute_store_sql

_DEFAULTS = PublicationSettings()


@pytest.fixture
def name() -> str:
    """A publication's name no other test uses."""
    return f"site-{uuid.uuid4().hex[:12]}"


@pytest.fixture(params=["in memory", pytest.param("live", marks=pytest.mark.integration)])
async def store(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, name: str
) -> AsyncIterator[PublicationStore]:
    """The publications' store on the case's Postgres."""
    if request.param == "in memory":
        request.getfixturevalue("publications_pg")
        yield publication_store()
        return
    require_real_pg("the publications' tables")
    monkeypatch.setattr(versioning_store, "client_ctx", client_ctx)
    reset_all_settings()
    await apply_platform_chains()
    yield publication_store()
    await execute_store_sql(
        "DELETE FROM versioned_documents WHERE kind = 'publication' AND name LIKE %s", (f"{name}%",)
    )


def _content(held: PublicationVersionBody) -> PublicationVersionBody:
    return content_body(held, files=PublishedFiles(count=1, bytes=5), source=UploadSource())


async def _made(
    store: PublicationStore, name: str, kind: str = "files", settings: PublicationSettings = _DEFAULTS, **owned: str
) -> PublicationRecord:
    """The publication ``name`` with content in its version 1, alice's unless ``owned`` says otherwise."""
    ownership = PublicationOwnership.model_validate({"owner": "alice", **owned})
    return await store.create(name, _content(empty_body(kind)), ownership, settings)


async def _row(record: PublicationRecord) -> PublicationSettingsRow:
    return await publication_settings_store().get(record.document_id)


async def _put(record: PublicationRecord, row: PublicationSettingsRow) -> None:
    async with publication_settings_store().held(record.document_id) as held:
        await held.put(row)


async def _live_version(store: PublicationStore, name: str) -> int:
    return (await store.get(name)).live.version


async def _test_version(store: PublicationStore, name: str, *, granted: bool = True) -> int | None:
    record = await store.get(name)
    version = await store.test_version(record, await _row(record), publish_not_live=granted)
    return None if version is None else version.version


async def test_a_made_publication_is_read_with_its_ownership_and_its_live_version(store: PublicationStore, name: str):
    made = await _made(store, name)

    assert await store.get(name) == made
    assert (made.name, made.ownership.owner, made.live.version) == (name, "alice", 1)
    assert [record for record in await store.list() if record.name == name] == [made]


async def test_a_name_no_publication_holds_is_the_store_s_error(store: PublicationStore, name: str):
    with pytest.raises(DocumentNotFoundError):
        await store.get(name)


async def test_a_live_publish_appends_a_version_and_makes_it_the_live_one(store: PublicationStore, name: str):
    made = await _made(store, name)
    body = _content(made.live.body)

    version = await store.publish(name, body, live=True)

    assert (version.version, version.is_current, version.body) == (2, True, stored_body(body))
    assert (await store.get(name)).live.body == body


@pytest.mark.parametrize("kind", ["files", "app"])
async def test_a_publish_not_live_leaves_the_live_version(store: PublicationStore, name: str, kind: str):
    made = await _made(store, name, kind)

    version = await store.publish(name, _content(made.live.body), live=False)

    assert (version.version, version.is_current) == (2, False)
    assert await _live_version(store, name) == 1


async def test_a_first_publish_not_live_is_an_empty_live_version_and_the_content_after_it(
    store: PublicationStore, name: str
):
    made = await store.create(name, empty_body("files"), PublicationOwnership(owner="alice"), _DEFAULTS)
    await store.publish(name, _content(made.live.body), live=False)

    first, second = await store.versions(name)
    assert first.body == {"kind": "files", "store": made.live.body.store}
    assert (first.is_current, second.is_current) == (True, False)
    assert second.body["files"] == {"count": 1, "bytes": 5}


async def test_a_go_live_moves_the_live_version_and_writes_none(store: PublicationStore, name: str):
    made = await _made(store, name)
    await store.publish(name, _content(made.live.body), live=True)

    record = await store.go_live(name, 1)

    assert record == made
    assert await store.get(name) == made
    assert [version.is_current for version in await store.versions(name)] == [True, False]


async def test_a_go_live_with_the_live_version_or_one_with_no_files_is_refused(store: PublicationStore, name: str):
    made = await store.create(name, empty_body("files"), PublicationOwnership(owner="alice"), _DEFAULTS)
    await store.publish(name, _content(made.live.body), live=True)

    with pytest.raises(ConflictError, match=r"^v2 is live$"):
        await store.go_live(name, 2)
    with pytest.raises(ConflictError, match=r"^v1 has no files$"):
        await store.go_live(name, 1)
    with pytest.raises(DocumentVersionNotFoundError):
        await store.go_live(name, 3)
    assert await _live_version(store, name) == 2


async def test_an_app_s_version_not_live_is_its_version_under_test_and_the_next_replaces_it(
    store: PublicationStore, name: str
):
    made = await _made(store, name, "app", PublicationSettings(tools=["notes"]))
    assert await _test_version(store, name) is None

    body = _content(made.live.body)
    await store.publish(name, body, live=False)
    assert await _row(made) == PublicationSettingsRow(PublicationSettings(tools=["notes"]), body.preview)
    assert await _test_version(store, name) == 2

    await store.publish(name, _content(made.live.body), live=False)
    assert await _test_version(store, name) == 3


async def test_a_version_already_read_is_the_one_under_test_only_where_it_carries_the_test_token(
    store: PublicationStore, name: str
):
    made = await _made(store, name, "app")
    await store.publish(name, _content(made.live.body), live=False)
    row, live, tested = await _row(made), await store.version(name, 1), await store.version(name, 2)

    assert await store.test_version(made, row, publish_not_live=True, read=tested) is tested
    assert await store.test_version(made, row, publish_not_live=True, read=live) == tested
    assert await store.test_version(made, row, publish_not_live=False, read=tested) is None


async def test_a_files_publication_has_no_version_under_test(store: PublicationStore, name: str):
    made = await _made(store, name)
    await store.publish(name, _content(made.live.body), live=False)

    assert await _row(made) == PublicationSettingsRow()
    assert await _test_version(store, name) is None


async def test_no_version_is_under_test_while_the_owner_may_not_publish_without_going_live(
    store: PublicationStore, name: str
):
    made = await _made(store, name, "app")
    await store.publish(name, _content(made.live.body), live=False)

    assert await _test_version(store, name, granted=False) is None
    assert await _test_version(store, name) == 2


async def test_a_test_token_no_version_carries_raises(store: PublicationStore, name: str):
    made = await _made(store, name, "app")
    await _put(made, PublicationSettingsRow(test_token="zzzzzzzz"))

    with pytest.raises(RuntimeError, match=f"'{name}' carries its test token 'zzzzzzzz'"):
        await _test_version(store, name)


async def test_a_go_live_with_the_version_under_test_leaves_none_under_test(store: PublicationStore, name: str):
    made = await _made(store, name, "app", PublicationSettings(tools=["notes"]))
    await store.publish(name, _content(made.live.body), live=False)

    await store.go_live(name, 2)

    assert await _live_version(store, name) == 2
    assert await _row(made) == PublicationSettingsRow(PublicationSettings(tools=["notes"]))
    await store.publish(name, _content(made.live.body), live=True)
    assert await _test_version(store, name) is None


async def test_a_live_publish_a_save_and_another_go_live_leave_the_version_under_test(
    store: PublicationStore, name: str
):
    made = await _made(store, name, "app")
    await store.publish(name, _content(made.live.body), live=False)

    await store.publish(name, _content(made.live.body), live=True)
    async with publication_settings_store().held(made.document_id) as held:
        await held.put(replace(held.row, settings=PublicationSettings(tools=["notes"])))
    await store.go_live(name, 1)

    assert await _test_version(store, name) == 2


async def test_a_go_live_with_an_older_version_puts_none_under_test(store: PublicationStore, name: str):
    made = await _made(store, name, "app")
    await store.publish(name, _content(made.live.body), live=True)

    await store.go_live(name, 1)

    assert await _test_version(store, name) is None


async def test_a_failed_write_of_the_test_token_leaves_the_version_and_the_live_one_unwritten(
    store: PublicationStore, name: str, monkeypatch: pytest.MonkeyPatch
):
    made = await _made(store, name, "app")
    await store.publish(name, _content(made.live.body), live=False)

    async def failing(held: HeldPublicationSettings, row: PublicationSettingsRow) -> None:
        raise OSError("the settings are not written")

    with monkeypatch.context() as failed:
        failed.setattr(HeldPublicationSettings, "put", failing)
        with pytest.raises(OSError, match="not written"):
            await store.publish(name, _content(made.live.body), live=False)
        with pytest.raises(OSError, match="not written"):
            await store.go_live(name, 2)

    assert [version.version for version in await store.versions(name)] == [1, 2]
    assert (await _live_version(store, name), await _test_version(store, name)) == (1, 2)


async def test_the_settings_row_stands_while_a_column_is_off_its_default(store: PublicationStore, name: str):
    settings = PublicationSettings(tools=["notes"], sandbox_profile="small", target="t", domain=f"{name}.example.org")
    made = await _made(store, name, settings=settings)
    row = PublicationSettingsRow(settings)
    assert (await _row(made), (await publication_settings_store().all())[name]) == (row, row)

    await _put(made, PublicationSettingsRow())
    assert name not in await publication_settings_store().all()
    assert await _row(made) == PublicationSettingsRow()

    await _put(made, row)
    assert await _row(made) == row


async def test_a_publication_made_with_the_defaults_has_no_row(store: PublicationStore, name: str):
    await _made(store, name)
    assert name not in await publication_settings_store().all()


async def test_a_domain_names_one_publication(store: PublicationStore, name: str):
    domain = f"{name}.example.org"
    made = await _made(store, name, settings=PublicationSettings(domain=domain))
    other = await _made(store, f"{name}-b")
    refusal = re.escape(f"{domain} is the custom domain of another publication.")

    with pytest.raises(ConflictError, match=refusal):
        await _put(other, PublicationSettingsRow(PublicationSettings(domain=domain)))
    with pytest.raises(ConflictError, match=refusal):
        await _made(store, f"{name}-c", settings=PublicationSettings(domain=domain))
    with pytest.raises(DocumentNotFoundError):
        await store.get(f"{name}-c")

    assert await store.by_domain(domain) == made
    assert await store.by_domain(f"other-{domain}") is None


async def test_a_version_is_read_by_its_preview_among_its_publication_s(store: PublicationStore, name: str):
    made = await _made(store, name)
    other = await _made(store, f"{name}-b")
    body = _content(made.live.body)
    await store.publish(name, body, live=False)
    assert body.preview is not None

    assert await store.version_by_preview(made.document_id, body.preview) == await store.version(name, 2)
    assert await store.version_by_preview(other.document_id, body.preview) is None


async def test_the_publications_of_owners_are_counted_whole_and_by_kind(store: PublicationStore, name: str):
    made = await _made(store, name, "app", owner=name)
    await store.publish(name, _content(made.live.body), live=True)
    await _made(store, f"{name}-b", "files", owner=name)
    await _made(store, f"{name}-c", "app", owner=f"{name}-key")

    assert await store.count([name]) == 2
    assert await store.count([name], kind="app") == 1
    assert await store.count([name, f"{name}-key"], kind="app") == 2


async def test_an_ownership_and_a_setting_written_in_one_transaction_land_together(store: PublicationStore, name: str):
    made = await _made(store, name)
    keyed = made.ownership.model_copy(update={"runs_as": "key-1", "runs_as_fingerprint": "f1"})

    async def save(target: str) -> None:
        async with store.transaction() as tx:
            async with publication_settings_store().held(made.document_id, tx=tx) as held:
                await held.put(PublicationSettingsRow(PublicationSettings(tools=["notes"])))
            await store.set_ownership(target, keyed, tx=tx)

    with pytest.raises(DocumentNotFoundError):
        await save(f"{name}-gone")
    assert (await store.get(name), await _row(made)) == (made, PublicationSettingsRow())

    await save(name)
    assert (await store.get(name)).ownership == keyed
    assert (await _row(made)).settings.tools == ["notes"]


async def test_a_rename_keeps_the_versions_and_the_settings(store: PublicationStore, name: str):
    made = await _made(store, name, settings=PublicationSettings(tools=["notes"]))

    await store.rename(name, f"{name}-b")

    assert await store.get(f"{name}-b") == replace(made, name=f"{name}-b")
    assert (await _row(made)).settings.tools == ["notes"]


async def test_a_delete_takes_the_versions_and_the_settings(store: PublicationStore, name: str):
    made = await _made(store, name, settings=PublicationSettings(tools=["notes"]))

    await store.delete(name)

    with pytest.raises(DocumentNotFoundError):
        await store.versions(name)
    assert await _row(made) == PublicationSettingsRow()


async def test_two_publishes_and_a_save_of_one_app_at_once_all_land(store: PublicationStore, name: str):
    made = await _made(store, name, "app")

    async def save() -> None:
        async with store.transaction() as tx:
            async with publication_settings_store().held(made.document_id, tx=tx) as held:
                await held.put(replace(held.row, settings=PublicationSettings(tools=["notes"])))
            await store.set_ownership(name, made.ownership, tx=tx)

    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await asyncio.gather(save(), *(store.publish(name, _content(made.live.body), live=False) for _ in range(2)))

    assert (await _row(made)).settings.tools == ["notes"]
    assert await _test_version(store, name) == 3


@pytest.mark.parametrize(
    ("ownership", "reason"),
    [
        (None, "stored publication 'home' carries no ownership record"),
        ({"owner": "alice", "enabled": "maybe"}, "enabled: Input should be a valid boolean"),
    ],
)
async def test_a_restored_publication_whose_ownership_does_not_read_is_refused(ownership, reason: str):
    opener = restore_check_opener("publication")
    assert opener is not None
    record = DocumentRecord(
        id=1, kind="publication", name="home", active_version=1, created_at="t", ownership=ownership
    )
    async with opener() as check:
        with pytest.raises(ValueError, match=reason):
            await check(record, {})


async def _check_restore_of(name: str, body: PublicationVersionBody) -> None:
    """The restore's check over a document ``name`` of alice's whose active version is ``body``."""
    opener = restore_check_opener("publication")
    assert opener is not None
    record = DocumentRecord(
        id=1, kind="publication", name=name, active_version=1, created_at="t", ownership={"owner": "alice"}
    )
    async with opener() as check:
        await check(record, stored_body(body))


async def test_a_restored_publication_renamed_since_is_refused_by_the_name_that_holds_its_files(
    store: PublicationStore, name: str
):
    made = await _made(store, name)
    renamed = f"{name}-b"
    await store.rename(name, renamed)
    await store.publish(renamed, _content(made.live.body), live=True)

    place = f"publications/{made.live.body.store}/"
    with pytest.raises(ValueError, match=f"^its files' place {place} belongs to publication '{renamed}'$"):
        await _check_restore_of(name, made.live.body)
    await _check_restore_of(renamed, made.live.body)
    await _check_restore_of(name, _content(empty_body("files")))


def test_a_restored_version_is_read_as_a_publication_s_body():
    reader = body_reader("publication")
    assert reader is not None
    assert reader.read({"kind": "files", "store": "s"}) == PublicationVersionBody(kind="files", store="s")
