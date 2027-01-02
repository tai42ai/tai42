"""The store that keeps the stored files' records, chosen once as the process starts, and the doors under each choice.

The skeleton database where it is configured; otherwise, on one ``tai serve`` worker with no
execution backend registered, the storage provider itself; otherwise none, and every door of the
storage family answers ``501``. A backend worker carries no worker stamp, so it counts as one
worker: the registered backend alone keeps it from the provider, as it keeps the serve worker.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
from starlette.requests import Request
from starlette.responses import Response

from tai42_skeleton.app import instance
from tai42_skeleton.app.boot_rules import SERVE_WORKERS_VAR
from tai42_skeleton.app.lifecycle import lifespan
from tai42_skeleton.app.template_delete_referees import agent_holders_of
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.routers import storage as router
from tai42_skeleton.storage import ownership as ownership_module
from tai42_skeleton.storage.kind_registration import stored_file_registration
from tai42_skeleton.storage.ownership import (
    StoredFileOwnershipStore,
    choose_stored_file_store,
    stored_file_ownership,
    stored_ids_starting_with,
)
from tai42_skeleton.storage.provider_records import STORED_FILE_RECORDS_PREFIX, ProviderStoredFileOwnership
from tai42_skeleton.template import ResourceManager
from tai42_skeleton.template.errors import NoStorageProviderError

from .._fakes.app_storage import install_app_storage
from .._fakes.bus import FakeBus
from .._fakes.local_storage import install_local_storage
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.served_references import no_media_of_this_deployment, unread_served_media
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership, install_stored_file_ownership
from .._fakes.stored_use import EveryStoredIdUsable
from .._fakes.template_holders import app_held_templates
from .._http_requests import http_request, path_params_request
from .._http_responses import response_json
from .._stopped_boot import boot_stopped_at

_NOT_CONFIGURED = "the stored file store is not configured: set TAI_DATABASE_DEFAULT_PG_PASSWORD"
_BACKEND = "pkg.backend"
_CHOOSER = "tai42_skeleton.storage.ownership"


@pytest.fixture
def unchosen(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], None]:
    """No store chosen yet in this process; answers the setter of whether the skeleton database is configured."""
    monkeypatch.setattr(ownership_module, "_choice", None)

    def _database(configured: bool) -> None:
        monkeypatch.setattr(ownership_module, "component_store_configured", lambda _component: configured)

    _database(False)
    return _database


def _process(monkeypatch: pytest.MonkeyPatch, workers: str | None) -> None:
    """The process as ``tai serve`` stamps its workers (``workers``), or a process with no stamp (``None``)."""
    if workers is None:
        monkeypatch.delenv(SERVE_WORKERS_VAR, raising=False)
    else:
        monkeypatch.setenv(SERVE_WORKERS_VAR, workers)


def _records_home_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == _CHOOSER]


def _records_home() -> StoredFileOwnershipStore:
    """The store behind the process's ownership seam."""
    seam = stored_file_ownership()
    assert isinstance(seam, ownership_module._RecordedLockWaits)
    return seam._store


async def _chosen_at_boot(monkeypatch: pytest.MonkeyPatch, backend: str | None) -> StoredFileOwnershipStore | None:
    """The store the process's boot chooses for a manifest registering ``backend``, its boot stopped at its start."""
    await boot_stopped_at(monkeypatch, "start", Manifest(backend_module=backend))
    assert ownership_module._choice is not None
    return ownership_module._choice.store


@pytest.mark.parametrize(
    ("workers", "backend"),
    [("1", None), ("3", _BACKEND), (None, _BACKEND)],
    ids=["one-worker", "workers-and-backend", "backend-worker"],
)
async def test_a_configured_skeleton_database_keeps_the_records_whatever_the_workers_and_the_backend(
    monkeypatch: pytest.MonkeyPatch,
    unchosen: Callable[[bool], None],
    caplog: pytest.LogCaptureFixture,
    workers: str | None,
    backend: str | None,
) -> None:
    unchosen(True)
    _process(monkeypatch, workers)
    with caplog.at_level(logging.INFO, logger=_CHOOSER):
        chosen = await _chosen_at_boot(monkeypatch, backend)

    assert chosen is ownership_module._STORE
    assert _records_home() is ownership_module._STORE
    assert _records_home_lines(caplog) == []


@pytest.mark.parametrize("workers", ["1", None], ids=["serve-worker", "unstamped-process"])
async def test_one_worker_with_no_execution_backend_and_no_database_keeps_the_records_in_the_storage_provider(
    monkeypatch: pytest.MonkeyPatch,
    unchosen: Callable[[bool], None],
    caplog: pytest.LogCaptureFixture,
    workers: str | None,
) -> None:
    _process(monkeypatch, workers)
    with caplog.at_level(logging.INFO, logger=_CHOOSER):
        chosen = await _chosen_at_boot(monkeypatch, None)

    assert isinstance(chosen, ProviderStoredFileOwnership)
    assert _records_home() is chosen
    assert _records_home_lines(caplog) == [
        "stored files: their records are kept in the storage provider under "
        f"{STORED_FILE_RECORDS_PREFIX!r}, as no skeleton database is configured"
    ]


@pytest.mark.parametrize("workers", ["1", None], ids=["serve-worker", "backend-worker"])
async def test_an_execution_backend_registered_with_no_database_answers_the_501_in_the_serve_and_the_backend_worker(
    monkeypatch: pytest.MonkeyPatch,
    unchosen: Callable[[bool], None],
    caplog: pytest.LogCaptureFixture,
    workers: str | None,
) -> None:
    _process(monkeypatch, workers)
    with caplog.at_level(logging.INFO, logger=_CHOOSER):
        chosen = await _chosen_at_boot(monkeypatch, _BACKEND)

    assert chosen is None
    with pytest.raises(NotSupportedError, match=f"^{_NOT_CONFIGURED}$"):
        stored_file_ownership()
    assert _records_home_lines(caplog) == []


async def test_more_than_one_worker_with_no_database_answers_the_501(
    monkeypatch: pytest.MonkeyPatch, unchosen: Callable[[bool], None]
) -> None:
    _process(monkeypatch, "2")

    assert await _chosen_at_boot(monkeypatch, None) is None
    with pytest.raises(NotSupportedError, match=f"^{_NOT_CONFIGURED}$"):
        stored_file_ownership()
    assert await stored_ids_starting_with(["a@"]) == []


def test_a_store_chosen_once_is_the_process_s_whatever_a_later_choice_reads(unchosen: Callable[[bool], None]) -> None:
    choose_stored_file_store(workers=1, execution_backend=False)
    chosen = _records_home()
    assert isinstance(chosen, ProviderStoredFileOwnership)

    unchosen(True)
    choose_stored_file_store(workers=1, execution_backend=True)
    assert _records_home() is chosen


def test_the_provider_choice_before_the_app_is_built_fails_naming_the_slot_and_chooses_nothing(
    monkeypatch: pytest.MonkeyPatch, unchosen: Callable[[bool], None]
) -> None:
    monkeypatch.setattr(ownership_module, "_provider_records", None)

    with pytest.raises(RuntimeError, match=r"^the stored_file_records slot is not installed: "):
        choose_stored_file_store(workers=1, execution_backend=False)
    assert ownership_module._choice is None


async def test_a_worker_stamp_that_is_no_worker_count_fails_the_choice_and_chooses_nothing(
    monkeypatch: pytest.MonkeyPatch, unchosen: Callable[[bool], None]
) -> None:
    _process(monkeypatch, "two")

    monkeypatch.setattr(lifespan, "_require_deployment_invariants", lambda _manifest: None)
    monkeypatch.setattr(instance.app, "_bus", FakeBus())
    with pytest.raises(RuntimeError, match=f"^{SERVE_WORKERS_VAR} is not a positive worker count.$"):
        async with instance.app.app_context(Manifest()):
            pytest.fail("the boot ran past its choice")
    assert ownership_module._choice is None


class _WritesRecorded(InMemoryBytesStorage):
    """A provider recording each write and delete it is asked for in ``calls``."""

    async def upload(self, path: str, content: str) -> None:
        self.calls.append(("upload", path))
        await super().upload(path, content)

    async def upload_bytes(self, path: str, data: bytes, content_type: str | None = None) -> None:
        self.calls.append(("upload_bytes", path))
        await super().upload_bytes(path, data, content_type)

    async def delete(self, path: str) -> None:
        self.calls.append(("delete", path))
        await super().delete(path)


_WRITES = {"upload", "upload_bytes", "delete"}


@pytest.mark.parametrize(("database", "workers"), [(True, "1"), (False, "2")], ids=["database", "no-store"])
async def test_a_boot_whose_records_are_not_in_the_provider_writes_nothing_to_the_provider(
    monkeypatch: pytest.MonkeyPatch, unchosen: Callable[[bool], None], database: bool, workers: str
) -> None:
    unchosen(database)
    _process(monkeypatch, workers)
    provider = _WritesRecorded()
    install_app_storage(monkeypatch, provider)

    await boot_stopped_at(monkeypatch, "_spawn_sessions_reaper", Manifest())

    assert [call for call in provider.calls if call[0] in _WRITES] == []


async def test_a_boot_choosing_the_provider_for_the_records_with_no_provider_registered_proves_nothing(
    monkeypatch: pytest.MonkeyPatch, unchosen: Callable[[bool], None]
) -> None:
    _process(monkeypatch, "1")
    install_app_storage(monkeypatch, None)

    await boot_stopped_at(monkeypatch, "_spawn_sessions_reaper", Manifest())

    assert isinstance(ownership_module._choice and ownership_module._choice.store, ProviderStoredFileOwnership)


def test_the_records_store_asked_for_before_the_process_chose_one_raises(unchosen: Callable[[bool], None]) -> None:
    with pytest.raises(
        RuntimeError,
        match=r"^the stored files' records store is chosen as the process starts; this process has not chosen yet$",
    ):
        stored_file_ownership()


# -- every door of the family under the 501 ----------------------------------------------------------


def _body_req(body: bytes) -> Request:
    return http_request("POST", "/api/storage/resources", body=body, after_body="disconnect")


def _share_req(resource_id: str) -> Request:
    return http_request(
        "POST",
        f"/api/storage/resources/{resource_id}/share",
        body=b'{"share_with": "*"}',
        path_params={"resource_id": resource_id},
    )


_DOORS: dict[str, Callable[[], Awaitable[Response]]] = {
    "list": lambda: router.list_resources(path_params_request()),
    "stat": lambda: router.stat_resource(path_params_request(resource_id="a.txt")),
    "fetch": lambda: router.read_resource(path_params_request(resource_id="a.txt")),
    "download": lambda: router.download_resource(path_params_request(resource_id="a.txt")),
    "upload": lambda: router.upload_resource(_body_req(b'{"id": "a.txt", "content_text": "hi"}')),
    "delete": lambda: router.delete_resource(path_params_request(resource_id="a.txt")),
    "share": lambda: router.share_resource(_share_req("a.txt")),
    "unshare": lambda: router.unshare_resource(_share_req("a.txt")),
    "directory-delete": lambda: router.delete_dir(path_params_request(dir_path="d")),
}


@pytest.fixture
def provider_installed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A local-filesystem provider holding ``a.txt`` and ``d/b.txt``, the content store over it, access control off."""
    provider = install_local_storage(monkeypatch, tmp_path)
    (tmp_path / "a.txt").write_text("hi")
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "b.txt").write_text("hi")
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


@pytest.mark.parametrize("door", list(_DOORS), ids=list(_DOORS))
@pytest.mark.parametrize(
    ("workers", "backend"),
    [("1", _BACKEND), (None, _BACKEND), ("2", None)],
    ids=["serve-worker-with-backend", "backend-worker", "two-workers"],
)
async def test_every_door_of_the_family_answers_the_501_with_no_database_beyond_one_writer(
    monkeypatch: pytest.MonkeyPatch,
    unchosen: Callable[[bool], None],
    provider_installed: None,
    workers: str | None,
    backend: str | None,
    door: str,
) -> None:
    _process(monkeypatch, workers)
    await _chosen_at_boot(monkeypatch, backend)

    response = await _DOORS[door]()

    assert (response.status_code, response_json(response)) == (501, {"error": _NOT_CONFIGURED})


# -- no storage provider: no stored file, whichever store keeps the records ----------------------------------------

_NO_PROVIDER = "storage needs a storage-provider plugin"


def _records_kept_in(monkeypatch: pytest.MonkeyPatch, store: str) -> None:
    """The records kept in ``store``, ``a.txt`` alice's in the database's; no storage provider registered."""
    if store == "database":
        install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership()).own("a.txt", "alice")
    else:
        monkeypatch.setattr(ownership_module, "_choice", ownership_module._Choice(ProviderStoredFileOwnership()))
    monkeypatch.setattr(instance.app._storage_registry, "_provider", None)


@pytest.mark.parametrize("store", ["database", "provider"])
def test_with_no_storage_provider_the_records_store_answers_the_provider_501_whichever_store_keeps_them(
    monkeypatch: pytest.MonkeyPatch, store: str
) -> None:
    _records_kept_in(monkeypatch, store)

    with pytest.raises(NoStorageProviderError, match=f"^{_NO_PROVIDER}$"):
        stored_file_ownership()


@pytest.mark.parametrize("store", ["database", "provider"])
async def test_with_no_storage_provider_the_stored_file_kind_holds_no_file_for_the_ownership_acts(
    monkeypatch: pytest.MonkeyPatch, store: str
) -> None:
    _records_kept_in(monkeypatch, store)
    registration = stored_file_registration()

    assert await registration.list_by_owner("alice") == []
    assert await registration.records_named(["a.txt"]) == []
