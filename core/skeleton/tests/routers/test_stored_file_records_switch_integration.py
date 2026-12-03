"""A deployment reads its stored files' records in the one store it started with, and in no other.

A file stored under one store is no stored file under the other: none listed, its fetch out of
reach, an upload naming its key and a restore's row naming it refused with the one text, its
object and its record left where they were. Both stores run over one local-filesystem provider.

OPT-IN: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres; the baseline migration is applied first.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from starlette.requests import Request
from starlette.responses import Response
from tai42_contract.app import tai42_app
from tai42_contract.storage import Storage
from tai42_kit.db import apply_migrations
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app import instance
from tai42_skeleton.backup import sections
from tai42_skeleton.backup.registry import import_mode
from tai42_skeleton.db import skeleton_entry
from tai42_skeleton.routers import storage as router
from tai42_skeleton.storage.ownership import PostgresStoredFileOwnership, StoredFileOwnership
from tai42_skeleton.storage.provider_records import STORED_FILE_RECORDS_PREFIX, ProviderStoredFileOwnership
from tai42_skeleton.template import ResourceManager

from .._fakes.bus import FakeBus
from .._fakes.local_storage import install_local_storage, install_provider_records
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_file_ownership import install_stored_file_ownership
from .._fakes.stored_use import EveryStoredIdUsable
from .._fakes.template_holders import app_held_by

pytestmark = pytest.mark.integration

_OPT_IN_ENV = "TAI42_SKELETON_REAL_PG"


@pytest.fixture
async def provider(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[Storage]:
    """A local-filesystem provider on ``tmp_path`` as the app's content store, a live skeleton database, access off."""
    if os.environ.get(_OPT_IN_ENV) not in ("1", "true", "True"):
        pytest.skip(f"real-Postgres records are opt-in: set {_OPT_IN_ENV}=1 and the TAI_DATABASE_DEFAULT_PG_*")
    reset_all_settings()
    await apply_migrations([skeleton_entry()])
    provider = install_local_storage(monkeypatch, tmp_path)
    monkeypatch.setattr(
        instance.app,
        "_resource_manager_cache",
        ResourceManager(
            provider,
            on_evicted=instance.app._fire_template_evicted,
            held_by=app_held_by,
            stored_uses=EveryStoredIdUsable,
        ),
    )
    monkeypatch.setattr(instance.app, "_bus", FakeBus())
    set_ownership_gate(monkeypatch, enable=False)
    yield provider
    await release_loop_bound_resources()


def _req(**path_params: str) -> Request:
    return cast(Request, SimpleNamespace(path_params=path_params))


def _upload_req(resource_id: str, text: str) -> Request:
    scope = {"type": "http", "method": "POST", "path": "/api/storage/resources", "headers": [], "query_string": b""}
    delivered = {"done": False}

    async def receive() -> dict[str, Any]:
        if delivered["done"]:
            return {"type": "http.disconnect"}
        delivered["done"] = True
        body = json.dumps({"id": resource_id, "content_text": text}).encode()
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


def _error(response: Response) -> tuple[int, Any]:
    return response.status_code, json.loads(bytes(response.body))


def _database_store(monkeypatch: pytest.MonkeyPatch) -> PostgresStoredFileOwnership:
    return install_stored_file_ownership(monkeypatch, PostgresStoredFileOwnership())


@pytest.mark.parametrize(
    ("first", "then"),
    [(install_provider_records, _database_store), (_database_store, install_provider_records)],
    ids=["provider-then-database", "database-then-provider"],
)
async def test_a_file_stored_under_one_store_is_no_stored_file_under_the_other(
    monkeypatch: pytest.MonkeyPatch,
    provider: Storage,
    first: Callable[[pytest.MonkeyPatch], object],
    then: Callable[[pytest.MonkeyPatch], object],
) -> None:
    key = f"{uuid.uuid4().hex[:12]}/a.txt"
    first(monkeypatch)
    assert (await router.upload_resource(_upload_req(key, "hello"))).status_code == 200
    objects = sorted(await provider.list())
    database_record = await PostgresStoredFileOwnership().get(key)
    provider_record = await ProviderStoredFileOwnership().get(key)

    then(monkeypatch)

    listed = json.loads(bytes((await router.list_resources(_req())).body))["data"]["resources"]
    assert key not in [row["id"] for row in listed]
    assert (await router.read_resource(_req(resource_id=key))).status_code == 404
    refusal = f"cannot store {key!r}: an object that is no stored file holds that key"
    assert _error(await router.upload_resource(_upload_req(key, "over"))) == (409, {"error": refusal})
    row: dict[str, Any] = {
        "content_text": "from the backup",
        "content_type": None,
        "ownership": StoredFileOwnership(owner="deployment").model_dump(mode="json"),
    }
    with tai42_app.bound(instance.app), import_mode("overwrite"):
        report = await sections._import_storage({key: row})
    assert report.errors == [f"template {key!r}: {refusal}"]

    assert sorted(await provider.list()) == objects
    assert await provider.load(key) == "hello"
    assert await PostgresStoredFileOwnership().get(key) == database_record
    assert await ProviderStoredFileOwnership().get(key) == provider_record
    assert (database_record is None) != (provider_record is None)
    assert (f"{STORED_FILE_RECORDS_PREFIX}{key}" in objects) == (provider_record is not None)
    if database_record is not None:
        async with PostgresStoredFileOwnership().held([key]) as held:
            await held.remove([key])
