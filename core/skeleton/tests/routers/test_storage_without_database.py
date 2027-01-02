"""The storage family on one worker with no execution backend and no skeleton database: every door served.

The stored files' records are objects of the storage provider itself, a local-filesystem one on
a temporary root here, under the platform's reserved prefix; each file is the ``deployment``
principal's (access control off), and a restart reads them back from the provider.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from tai42_contract.app import tai42_app
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.storage import Storage
from tai42_contract.tools import TemplateRef
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app import instance
from tai42_skeleton.app.error_envelope import install_error_handlers
from tai42_skeleton.app.template_delete_referees import agent_holders_of
from tai42_skeleton.backup import storage_section
from tai42_skeleton.backup.registry import BackupMode, import_mode
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.middleware.writer_exit import WriterExitMiddleware
from tai42_skeleton.operations import storage as storage_ops
from tai42_skeleton.operations._broadcast import FleetBroadcastError
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError
from tai42_skeleton.routers import storage as router
from tai42_skeleton.storage.everyone_shared import hold_files_shared_with_everyone
from tai42_skeleton.storage.ownership import (
    StoredFileOwnership,
    StoredFileRecordHomeRefusalError,
    stored_ids_starting_with,
)
from tai42_skeleton.storage.provider_records import STORED_FILE_RECORDS_PREFIX, ProviderStoredFileOwnership
from tai42_skeleton.storage.stored_files import StoredFileRecordsRemovalError, stored_files_under
from tai42_skeleton.template import ResourceManager

from .._fakes.bus import FakeBus
from .._fakes.local_storage import install_local_storage, install_provider_records
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.served_references import no_media_of_this_deployment, unread_served_media
from .._fakes.stored_use import EveryStoredIdUsable
from .._fakes.template_holders import app_held_templates, fresh_referees
from .._http_requests import http_request, path_params_request
from .._http_responses import response_data, response_json
from .._stopped_boot import boot_stopped_at


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Storage:
    """A local-filesystem provider on ``tmp_path``, the content store over it, the records in it, access control off."""
    provider = install_local_storage(monkeypatch, tmp_path)
    monkeypatch.setattr(
        instance.app,
        "_resource_manager_cache",
        ResourceManager(
            provider,
            on_evicted=instance.app._fire_template_evicted,
            held_templates=app_held_templates,
            held_alone=agent_holders_of,
            stored_uses=EveryStoredIdUsable,
            deployment_media_id=no_media_of_this_deployment,
            load_served_media=unread_served_media,
            stored_ids_starting_with=stored_ids_starting_with,
        ),
    )
    monkeypatch.setattr(instance.app, "_bus", FakeBus())
    set_ownership_gate(monkeypatch, enable=False)
    install_provider_records(monkeypatch)
    return provider


def _body_req(path: str, body: dict[str, Any], **path_params: str) -> Request:
    return http_request("POST", path, body=json.dumps(body).encode(), path_params=path_params, after_body="disconnect")


async def _upload(resource_id: str, text: str) -> Response:
    return await router.upload_resource(_body_req("/api/storage/resources", {"id": resource_id, "content_text": text}))


async def _listed() -> list[str]:
    return [row["id"] for row in response_data(await router.list_resources(path_params_request()))["resources"]]


@pytest.mark.usefixtures("process_app_bound")
async def test_every_door_of_the_family_is_served_with_the_records_in_the_provider(
    provider: Storage, tmp_path: Path
) -> None:
    assert (await _upload("notes/a.txt", "hello")).status_code == 200
    assert (await _upload("notes/b.txt", "world")).status_code == 200
    assert (await _upload("c.txt", "kept")).status_code == 200
    assert await _listed() == ["c.txt", "notes/a.txt", "notes/b.txt"]

    stat = await router.stat_resource(path_params_request(resource_id="notes/a.txt"))
    assert (stat.status_code, response_data(stat)) == (200, {"id": "notes/a.txt", "content_type": "text/plain"})
    fetch = await router.read_resource(path_params_request(resource_id="notes/a.txt"))
    assert (fetch.status_code, response_data(fetch)["content"]) == (200, "hello")
    download = await router.download_resource(path_params_request(resource_id="notes/a.txt"))
    assert (download.status_code, download.body) == (200, b"hello")

    shared = await router.share_resource(
        _body_req("/api/storage/resources/notes/a.txt/share", {"share_with": "*"}, resource_id="notes/a.txt")
    )
    assert (shared.status_code, response_data(shared)["shared_with"]) == (200, "*")
    unshared = await router.unshare_resource(
        _body_req("/api/storage/resources/notes/a.txt/unshare", {}, resource_id="notes/a.txt")
    )
    assert (unshared.status_code, response_data(unshared)["visibility"]) == (200, "private")

    assert (await router.delete_resource(path_params_request(resource_id="c.txt"))).status_code == 200
    assert (await router.delete_dir(path_params_request(dir_path="notes"))).status_code == 200

    assert await _listed() == []
    assert sorted(path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*") if path.is_file()) == []


async def test_each_stored_file_s_record_is_an_object_of_the_provider_under_the_reserved_prefix(
    provider: Storage,
) -> None:
    await _upload("notes/a.txt", "hello")

    assert sorted(await provider.list()) == [f"{STORED_FILE_RECORDS_PREFIX}notes/a.txt", "notes/a.txt"]
    record = StoredFileOwnership.model_validate_json(await provider.load(f"{STORED_FILE_RECORDS_PREFIX}notes/a.txt"))
    assert (record.owner, record.visibility, record.enabled) == ("deployment", "private", True)


async def test_a_restart_reads_back_the_stored_files_the_provider_holds(
    monkeypatch: pytest.MonkeyPatch, provider: Storage
) -> None:
    await _upload("a.txt", "hello")
    await router.share_resource(
        _body_req("/api/storage/resources/a.txt/share", {"share_with": "*"}, resource_id="a.txt")
    )

    install_provider_records(monkeypatch)

    (row,) = response_data(await router.list_resources(path_params_request()))["resources"]
    assert (row["id"], row["owner"], row["shared_with"]) == ("a.txt", "deployment", "*")
    assert response_data(await router.read_resource(path_params_request(resource_id="a.txt")))["content"] == "hello"


async def test_an_upload_naming_the_reserved_prefix_s_own_key_is_refused_writing_nothing(provider: Storage) -> None:
    reserved = STORED_FILE_RECORDS_PREFIX.rstrip("/")

    response = await _upload(reserved, "x")

    assert (response.status_code, response_json(response)) == (
        400,
        {"error": f"key {reserved} is under the platform's reserved prefix {STORED_FILE_RECORDS_PREFIX}"},
    )
    assert await provider.list() == []


@pytest.mark.parametrize("reserved", [f"{STORED_FILE_RECORDS_PREFIX}a.txt", STORED_FILE_RECORDS_PREFIX.rstrip("/")])
async def test_an_edit_naming_a_reserved_key_is_refused_and_the_records_stay(provider: Storage, reserved: str) -> None:
    await _upload("a.txt", "hello")

    response = await _upload(reserved, "x")

    assert response.status_code == 400
    assert sorted(await provider.list()) == [f"{STORED_FILE_RECORDS_PREFIX}a.txt", "a.txt"]


async def test_a_share_and_a_delete_of_one_key_racing_end_in_a_share_refused_or_a_clean_delete(
    provider: Storage,
) -> None:
    for _ in range(20):
        await _upload("a.txt", "hello")
        shared, deleted = await asyncio.gather(
            storage_ops.share_resource("a.txt", "*"), storage_ops.delete_resource("a.txt"), return_exceptions=True
        )

        for result in (shared, deleted):
            assert not isinstance(result, BaseException) or isinstance(result, ConflictError | RecordOutOfReachError)
        assert not (isinstance(shared, BaseException) and isinstance(deleted, BaseException))
        records = await ProviderStoredFileOwnership().read_all()
        objects = [key for key in await provider.list() if not key.startswith(STORED_FILE_RECORDS_PREFIX)]
        assert objects == [key for key, _ in records]
        if records:
            await storage_ops.delete_resource("a.txt")


async def test_an_object_the_provider_holds_with_no_record_is_no_stored_file_and_its_key_refused(
    provider: Storage,
) -> None:
    await provider.upload("loose.txt", "another's")

    assert await _listed() == []
    response = await _upload("loose.txt", "mine")
    assert (response.status_code, response_json(response)) == (
        409,
        {"error": "cannot store 'loose.txt': an object that is no stored file holds that key"},
    )
    assert await provider.load("loose.txt") == "another's"
    with pytest.raises(NotFoundError):
        await storage_ops.delete_dir("loose")


async def test_the_stored_files_under_a_directory_that_is_no_store_key_are_refused_400_on_the_provider_store(
    provider: Storage,
) -> None:
    assert (await _upload("a/x.txt", "kept")).status_code == 200

    with pytest.raises(BadRequestError, match=r"^'a\\x00b' is no directory: "):
        await stored_files_under("a\x00b")

    assert await _listed() == ["a/x.txt"]


async def test_an_upload_naming_a_directory_of_stored_files_is_refused_as_a_conflict_and_a_fetch_of_it_not_found(
    provider: Storage,
) -> None:
    await _upload("d/a.txt", "hello")

    upload = await _upload("d", "x")
    fetch = await router.read_resource(path_params_request(resource_id="d"))

    assert upload.status_code == 409
    assert fetch.status_code == 404
    assert await _listed() == ["d/a.txt"]


async def test_an_upload_beneath_a_stored_file_is_refused_naming_the_file_without_placing_it_under_the_path(
    provider: Storage,
) -> None:
    await _upload("d", "a file")

    upload = await _upload("d/x", "beneath")

    assert (upload.status_code, response_json(upload)) == (
        409,
        {"error": "cannot store 'd/x': it collides with stored objects: 'd'; delete them first"},
    )
    assert await _listed() == ["d"]


async def test_an_upload_under_a_missing_directory_of_a_store_making_none_is_refused_400_in_its_words(
    provider: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STORAGE_LOCAL_CREATE_DIRS", "false")
    reset_all_settings()

    upload = await _upload("notes/a.txt", "hello")

    assert (upload.status_code, response_json(upload)) == (
        400,
        {"error": "No directory for notes/a.txt: a parent is missing and the store does not create directories"},
    )
    assert await _listed() == []


_HOME_PROOF_KEY = f"{STORED_FILE_RECORDS_PREFIX}{STORED_FILE_RECORDS_PREFIX.rstrip('/')}"


async def test_a_boot_whose_provider_refuses_a_record_under_the_reserved_prefix_fails_in_the_provider_s_words(
    provider: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STORAGE_LOCAL_CREATE_DIRS", "false")
    reset_all_settings()

    with pytest.raises(StoredFileRecordHomeRefusalError) as refused:
        await boot_stopped_at(monkeypatch, "_spawn_sessions_reaper", Manifest())

    assert str(refused.value) == (
        f"the stored files' records are kept in the storage provider under {STORED_FILE_RECORDS_PREFIX!r} "
        "(no skeleton database is configured), and the provider refuses to hold a record there: "
        f"No directory for {_HOME_PROOF_KEY}: a parent is missing and the store does not create directories"
    )
    assert await provider.list() == []


async def test_a_boot_whose_provider_holds_a_record_under_the_reserved_prefix_leaves_nothing_there_and_serves(
    provider: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    await boot_stopped_at(monkeypatch, "_spawn_sessions_reaper", Manifest())

    assert await provider.list(STORED_FILE_RECORDS_PREFIX.rstrip("/")) == []
    assert (await _upload("a.txt", "hello")).status_code == 200
    assert await _listed() == ["a.txt"]
    assert sorted(await provider.list()) == [f"{STORED_FILE_RECORDS_PREFIX}a.txt", "a.txt"]


async def test_a_boot_removes_the_proof_an_interrupted_start_left_under_the_reserved_prefix(
    provider: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    await provider.upload_bytes(_HOME_PROOF_KEY, b"left by an interrupted start", "application/json")

    await boot_stopped_at(monkeypatch, "_spawn_sessions_reaper", Manifest())

    assert await provider.list() == []


async def test_a_store_making_no_directories_whose_operator_made_the_records_directory_boots_and_serves_past_a_delete(
    provider: Storage, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("STORAGE_LOCAL_CREATE_DIRS", "false")
    reset_all_settings()
    (tmp_path / STORED_FILE_RECORDS_PREFIX.rstrip("/")).mkdir()

    await boot_stopped_at(monkeypatch, "_spawn_sessions_reaper", Manifest())
    # The stopped boot leaves the un-booted app; its delete check reads holds as a start opens them.
    fresh_referees(monkeypatch)

    assert (await _upload("a.txt", "hello")).status_code == 200
    assert await _listed() == ["a.txt"]
    assert (await router.delete_resource(path_params_request(resource_id="a.txt"))).status_code == 200
    assert await _listed() == []
    assert (await _upload("a.txt", "hello")).status_code == 200


async def _served_upload(resource_id: str, text: str) -> httpx.Response:
    """POST the upload of ``resource_id`` on an app serving the storage route with the error envelope."""
    app = Starlette(
        routes=[Route("/api/storage/resources", router.upload_resource, methods=["POST"])],
        middleware=[Middleware(WriterExitMiddleware)],
    )
    install_error_handlers(app)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post("/api/storage/resources", json={"id": resource_id, "content_text": text})


async def test_an_upload_whose_record_s_directory_a_store_making_no_directories_lacks_is_a_500_storing_nothing(
    provider: Storage, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("STORAGE_LOCAL_CREATE_DIRS", "false")
    reset_all_settings()
    (tmp_path / STORED_FILE_RECORDS_PREFIX.rstrip("/")).mkdir()
    (tmp_path / "notes").mkdir()
    await boot_stopped_at(monkeypatch, "_spawn_sessions_reaper", Manifest())
    # The stopped boot leaves the un-booted app; the refused upload's removal reads holds as a start opens them.
    fresh_referees(monkeypatch)

    with caplog.at_level(logging.ERROR):
        refused = await _served_upload("notes/a.txt", "hello")

    assert refused.status_code == 500
    assert set(refused.json()) == {"error", "error_id"}
    assert refused.json()["error"] == "Internal Server Error"
    assert not (tmp_path / "notes" / "a.txt").exists()
    assert await _listed() == []
    assert await provider.list(f"{STORED_FILE_RECORDS_PREFIX}notes") == []
    assert (
        f"the stored files' records are kept in the storage provider under {STORED_FILE_RECORDS_PREFIX!r} "
        "(no skeleton database is configured), and the provider refuses to hold the record of 'notes/a.txt' at "
        f"'{STORED_FILE_RECORDS_PREFIX}notes/a.txt': No directory for {STORED_FILE_RECORDS_PREFIX}notes/a.txt: "
        "a parent is missing and the store does not create directories"
    ) in caplog.text

    (tmp_path / STORED_FILE_RECORDS_PREFIX.rstrip("/") / "notes").mkdir()
    stored = await _served_upload("notes/a.txt", "hello")

    assert (stored.status_code, stored.json()) == (200, {"data": {"id": "notes/a.txt", "stored": True}})
    assert await _listed() == ["notes/a.txt"]


_NESTED = "a.txt/x"

_DOORS_OF_A_KEY = {
    "fetch": lambda: router.read_resource(path_params_request(resource_id=_NESTED)),
    "stat": lambda: router.stat_resource(path_params_request(resource_id=_NESTED)),
    "download": lambda: router.download_resource(path_params_request(resource_id=_NESTED)),
    "delete": lambda: router.delete_resource(path_params_request(resource_id=_NESTED)),
    "share": lambda: router.share_resource(
        _body_req(f"/api/storage/resources/{_NESTED}/share", {"share_with": "*"}, resource_id=_NESTED)
    ),
    "upload": lambda: _upload(_NESTED, "nested"),
}


@pytest.mark.parametrize("door", list(_DOORS_OF_A_KEY), ids=list(_DOORS_OF_A_KEY))
async def test_a_key_under_a_stored_file_s_key_is_no_stored_file_at_any_door(
    provider: Storage, tmp_path: Path, door: str
) -> None:
    await _upload("a.txt", "hello")

    response = await _DOORS_OF_A_KEY[door]()

    assert response.status_code == (409 if door == "upload" else 404)
    assert str(tmp_path) not in bytes(response.body).decode()
    assert await _listed() == ["a.txt"]


async def test_a_directory_delete_whose_records_removal_fails_partway_names_the_failure_and_leaves_the_rest(
    monkeypatch: pytest.MonkeyPatch, provider: Storage
) -> None:
    await _upload("d/a.txt", "a")
    await _upload("d/b.txt", "b")
    delete = provider.delete

    async def _fails_on_b_s_record(path: str) -> None:
        if path == f"{STORED_FILE_RECORDS_PREFIX}d/b.txt":
            raise ConnectionError("the delete of b's record failed")
        await delete(path)

    monkeypatch.setattr(provider, "delete", _fails_on_b_s_record)

    with pytest.raises(FleetBroadcastError) as caught:
        await storage_ops.delete_dir("d")

    removal = caught.value.__cause__
    assert isinstance(removal, StoredFileRecordsRemovalError)
    assert str(removal) == (
        "deleted d/a.txt, d/b.txt; the removal of their records raised, so each may or may not stand: "
        "the delete of b's record failed"
    )
    assert await provider.list() == [f"{STORED_FILE_RECORDS_PREFIX}d/b.txt"]
    assert await _listed() == ["d/b.txt"]


@pytest.mark.parametrize("mode", ["overwrite", "skip"])
async def test_a_restore_s_row_under_the_reserved_prefix_is_refused_and_the_rest_restores(
    provider: Storage, mode: BackupMode
) -> None:
    reserved = f"{STORED_FILE_RECORDS_PREFIX}a.txt"
    ownership = StoredFileOwnership(owner="deployment").model_dump(mode="json")
    payload = {
        reserved: {"content_text": "from the backup", "content_type": None, "ownership": ownership},
        "clean.txt": {"content_text": "fine", "content_type": "text/plain", "ownership": ownership},
    }

    with tai42_app.bound(instance.app), import_mode(mode):
        report = await storage_section._import_storage(payload)

    assert report.errors == [
        f"template {reserved!r}: key {reserved} is under the platform's reserved prefix {STORED_FILE_RECORDS_PREFIX}"
    ]
    assert sorted(await provider.list()) == [f"{STORED_FILE_RECORDS_PREFIX}clean.txt", "clean.txt"]


@pytest.mark.usefixtures("process_app_bound")
async def test_with_access_control_off_a_configuration_naming_the_own_private_file_holds_it_and_a_shared_one(
    provider: Storage,
) -> None:
    await _upload("own.txt", "mine")
    await _upload("everyone.txt", "ours")
    await storage_ops.share_resource("everyone.txt", "*")
    refs = [
        ("setting A", [TemplateRef(id="own.txt", site="value")]),
        ("setting B", [TemplateRef(id="everyone.txt", site="value")]),
    ]

    async with hold_files_shared_with_everyone(refs, LookupError):
        unshare = asyncio.create_task(storage_ops.unshare_resource("everyone.txt"))
        await asyncio.sleep(0.2)
        assert not unshare.done()

    assert (await unshare).visibility == "private"
