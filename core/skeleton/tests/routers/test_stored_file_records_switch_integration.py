"""A deployment reads its stored files' records in the one store it started with, and in no other.

A file stored under one store is no stored file under the other: none listed, its fetch out of
reach, an upload naming its key and a restore's row naming it refused with the one text, its
object and its record left where they were. Both stores run over one local-filesystem provider.

Needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres; the baseline migration is applied first.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from starlette.requests import Request
from starlette.responses import Response
from tai42_contract.app import tai42_app
from tai42_contract.storage import Storage
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app import instance
from tai42_skeleton.app.template_delete_referees import agent_holders_of
from tai42_skeleton.backup import storage_section
from tai42_skeleton.backup.registry import import_mode
from tai42_skeleton.routers import storage as router
from tai42_skeleton.storage.ownership import PostgresStoredFileOwnership, StoredFileOwnership, stored_ids_starting_with
from tai42_skeleton.storage.provider_records import STORED_FILE_RECORDS_PREFIX, ProviderStoredFileOwnership
from tai42_skeleton.template import ResourceManager

from .._env_gated_tiers import require_real_pg
from .._fakes.bus import FakeBus
from .._fakes.local_storage import install_local_storage, install_provider_records
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.served_references import no_media_of_this_deployment, unread_served_media
from .._fakes.stored_file_ownership import install_stored_file_ownership
from .._fakes.stored_use import EveryStoredIdUsable
from .._fakes.template_holders import app_held_templates
from .._http_requests import http_request, path_params_request
from .._http_responses import response_data, response_json
from .._platform_chains import apply_platform_chains

pytestmark = pytest.mark.integration


@pytest.fixture
async def provider(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Storage:
    """A local-filesystem provider on ``tmp_path`` as the app's content store, a live skeleton database, access off."""
    require_real_pg("the stored file records' table")
    reset_all_settings()
    await apply_platform_chains()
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
    return provider


def _upload_req(resource_id: str, text: str) -> Request:
    body = json.dumps({"id": resource_id, "content_text": text}).encode()
    return http_request("POST", "/api/storage/resources", body=body, after_body="disconnect")


def _error(response: Response) -> tuple[int, Any]:
    return response.status_code, response_json(response)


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

    listed = response_data(await router.list_resources(path_params_request()))["resources"]
    assert key not in [row["id"] for row in listed]
    assert (await router.read_resource(path_params_request(resource_id=key))).status_code == 404
    refusal = f"cannot store {key!r}: an object that is no stored file holds that key"
    assert _error(await router.upload_resource(_upload_req(key, "over"))) == (409, {"error": refusal})
    row: dict[str, Any] = {
        "content_text": "from the backup",
        "content_type": None,
        "ownership": StoredFileOwnership(owner="deployment").model_dump(mode="json"),
    }
    with tai42_app.bound(instance.app), import_mode("overwrite"):
        report = await storage_section._import_storage({key: row})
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
