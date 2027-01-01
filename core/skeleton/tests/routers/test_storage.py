"""Storage management router: CRUD over a fake in-memory ``Storage`` provider,
plus the honest 501 when none is registered.

Handlers are driven directly (the router-test pattern). The provider is installed
by setting the process app's storage-registry provider to a stateful fake; the
absent case sets it to ``None`` so every management door answers a loud 501. The
presence read ``GET /api/storage`` lives in the core presence router and is covered
by ``test_storage_presence.py``.
"""

from __future__ import annotations

import base64
import json
from typing import cast

import pytest
from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.storage import Storage
from tai42_contract.tools import ReferenceHolder
from tai42_kit.settings import NotConfiguredError

from tai42_skeleton.app import instance
from tai42_skeleton.app.template_delete_referees import agent_holders_of
from tai42_skeleton.operations.storage import _content_disposition
from tai42_skeleton.routers import storage as router
from tai42_skeleton.states import db as states_db
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.storage.ownership import stored_ids_starting_with
from tai42_skeleton.template import ResourceManager

from .._fakes.bus import FakeBus
from .._fakes.content_fixtures import (
    FILES_INSTALL_LINE,
    JAVASCRIPT,
    LOCKED_PDF_MESSAGE,
    NOTES_PDF,
    RAGGED_CSV,
    SQL,
    SQL_LATIN1,
    locked_pdf,
    png,
)
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.served_references import no_media_of_this_deployment, unread_served_media
from .._fakes.states_gate import set_states_service_gate
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership, install_stored_file_ownership
from .._fakes.stored_use import EveryStoredIdUsable
from .._fakes.template_holders import (
    HELD_DIRECTORY_REFUSAL,
    HELD_HOLDERS,
    HELD_TEMPLATE_REFUSAL,
    HOOK_HOLDER,
    PRESET_HOLDER,
    app_held_templates,
    fresh_referees,
    hold_jq_gate,
)
from .._http_requests import http_request, path_params_request
from .._http_responses import response_data, response_error, response_json
from ..states.fake_service_store import FakeStatesStore


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> MemoryStoredFileOwnership:
    return install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())


@pytest.fixture
def install(monkeypatch, files: MemoryStoredFileOwnership):
    def _install(provider: Storage | None) -> Storage | None:
        monkeypatch.setattr(instance.app._storage_registry, "_provider", provider)
        # A write evicts the template render state of what it wrote, here and fleet-wide.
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

    return _install


def _body_req(body: bytes) -> Request:
    return http_request("POST", "/api/storage/resources", body=body, after_body="disconnect")


async def _with(install, files, objects: dict[str, tuple[bytes, str | None]]) -> InMemoryBytesStorage:
    """Install a store holding each of ``objects`` with its stored type, each a stored file of the deployment."""
    fake = cast(InMemoryBytesStorage, install(InMemoryBytesStorage()))
    for staged, (data, content_type) in objects.items():
        fake.put(staged, data, content_type)
        files.own(staged)
    return fake


# -- 501 when no provider ----------------------------------------------------


async def test_list_501_when_absent(install):
    install(None)
    resp = await router.list_resources(path_params_request())
    assert resp.status_code == 501
    assert response_json(resp) == {"error": "storage needs a storage-provider plugin"}


async def test_stat_501_when_absent(install):
    install(None)
    resp = await router.stat_resource(path_params_request(resource_id="x"))
    assert resp.status_code == 501


async def test_entry_501_when_absent(install):
    install(None)
    resp = await router.read_resource(path_params_request(resource_id="x"))
    assert resp.status_code == 501
    assert response_json(resp) == {"error": "storage needs a storage-provider plugin"}


async def test_download_501_when_absent(install):
    install(None)
    resp = await router.download_resource(path_params_request(resource_id="x"))
    assert resp.status_code == 501


async def test_upload_501_when_absent(install):
    install(None)
    resp = await router.upload_resource(_body_req(b'{"id": "x", "content_text": "hi"}'))
    assert resp.status_code == 501


async def test_delete_501_when_absent(install):
    install(None)
    resp = await router.delete_resource(path_params_request(resource_id="x"))
    assert resp.status_code == 501


async def test_delete_dir_501_when_absent(install):
    install(None)
    resp = await router.delete_dir(path_params_request(dir_path="d"))
    assert resp.status_code == 501


@pytest.mark.parametrize("recorded", [True, False], ids=["record-left", "no-record"])
@pytest.mark.parametrize("door", ["share", "unshare"])
async def test_share_and_unshare_501_when_absent_whatever_the_records_hold(
    files: MemoryStoredFileOwnership, install, door: str, recorded: bool
) -> None:
    if recorded:
        files.own("x")
    before = dict(files.records)
    install(None)
    request = http_request(
        "POST", f"/api/storage/resources/x/{door}", body=b'{"share_with": "*"}', path_params={"resource_id": "x"}
    )
    resp = await (router.share_resource if door == "share" else router.unshare_resource)(request)
    assert (resp.status_code, response_json(resp)) == (501, {"error": "storage needs a storage-provider plugin"})
    assert files.records == before


@pytest.mark.parametrize("door", ["share", "unshare"])
async def test_a_share_and_an_unshare_evict_the_file_s_render_state_here_and_fleet_wide(
    files: MemoryStoredFileOwnership, install, monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    await _with(install, files, {"x": (b"hi", "text/plain")})
    evicted: list[str] = []
    monkeypatch.setattr(instance.app.storage.resource_manager, "evict_compiled", evicted.append)
    request = http_request(
        "POST", f"/api/storage/resources/x/{door}", body=b'{"share_with": "*"}', path_params={"resource_id": "x"}
    )
    resp = await (router.share_resource if door == "share" else router.unshare_resource)(request)
    assert resp.status_code == 200, response_json(resp)
    assert evicted == ["x"]
    assert [call[0] for call in cast(FakeBus, instance.app.bus).publish_calls] == [
        {"op": "evict_template", "path": "x"}
    ]


# -- list / stat -------------------------------------------------------------


async def test_list_sorted(files, install):
    await _with(install, files, {"z.txt": (b"", "text/plain"), "a/b.txt": (b"", "text/plain")})
    resp = await router.list_resources(path_params_request())
    assert [row["id"] for row in response_data(resp)["resources"]] == ["a/b.txt", "z.txt"]


async def test_stat_returns_content_type(files, install):
    await _with(install, files, {"logo.png": (b"x", "image/png")})
    resp = await router.stat_resource(path_params_request(resource_id="logo.png"))
    assert response_json(resp) == {"data": {"id": "logo.png", "content_type": "image/png"}}


async def test_stat_content_type_null(files, install):
    await _with(install, files, {"data.unknownext": (b"x", None)})
    resp = await router.stat_resource(path_params_request(resource_id="data.unknownext"))
    assert response_json(resp) == {"data": {"id": "data.unknownext", "content_type": None}}


# -- download ----------------------------------------------------------------


async def test_download_content_type_and_disposition(files, install):
    await _with(install, files, {"docs/report.pdf": (b"%PDF-bytes", "application/pdf")})
    resp = await router.download_resource(path_params_request(resource_id="docs/report.pdf"))
    assert resp.status_code == 200
    assert bytes(resp.body) == b"%PDF-bytes"
    assert resp.headers["content-type"] == "application/pdf"
    # An ASCII basename emits the quoted ``filename`` fallback plus the additive ``filename*``.
    assert resp.headers["content-disposition"] == "attachment; filename=\"report.pdf\"; filename*=UTF-8''report.pdf"


async def test_download_octet_stream_fallback(files, install):
    await _with(install, files, {"blob": (b"\x00\x01", None)})
    resp = await router.download_resource(path_params_request(resource_id="blob"))
    assert resp.headers["content-type"] == "application/octet-stream"


async def test_download_is_one_provider_read(files, install):
    store = cast(InMemoryBytesStorage, install(InMemoryBytesStorage()))
    store.put("docs/report.pdf", b"%PDF-bytes", "application/pdf")
    files.own("docs/report.pdf")
    resp = await router.download_resource(path_params_request(resource_id="docs/report.pdf"))
    assert resp.headers["content-type"] == "application/pdf"
    assert store.calls == [("load_object", "docs/report.pdf")]


async def test_download_404_missing(install):
    install(InMemoryBytesStorage())
    resp = await router.download_resource(path_params_request(resource_id="nope.txt"))
    assert resp.status_code == 404
    assert "nope.txt" in response_error(resp)


# -- upload ------------------------------------------------------------------


async def test_upload_text(install):
    fake = cast(InMemoryBytesStorage, install(InMemoryBytesStorage()))
    resp = await router.upload_resource(_body_req(b'{"id": "notes/todo.txt", "content_text": "buy milk"}'))
    assert resp.status_code == 200
    assert response_json(resp) == {"data": {"id": "notes/todo.txt", "stored": True}}
    assert fake.items["notes/todo.txt"] == b"buy milk"


async def test_upload_base64(install):
    fake = cast(InMemoryBytesStorage, install(InMemoryBytesStorage()))
    encoded = base64.b64encode(b"\x00\x01\x02").decode("ascii")
    resp = await router.upload_resource(_body_req(json.dumps({"id": "b.bin", "content_base64": encoded}).encode()))
    assert resp.status_code == 200
    assert fake.items["b.bin"] == b"\x00\x01\x02"


async def test_upload_overwrite(files, install):
    fake = await _with(install, files, {"a.txt": (b"old", "text/plain")})
    await router.upload_resource(_body_req(b'{"id": "a.txt", "content_text": "new"}'))
    assert fake.items["a.txt"] == b"new"


async def test_upload_requires_exactly_one_content_field(install):
    install(InMemoryBytesStorage())
    both = await router.upload_resource(_body_req(b'{"id": "a", "content_text": "t", "content_base64": "eA=="}'))
    assert both.status_code == 400
    both_error = response_error(both)
    assert "content_text" in both_error
    assert "content_base64" in both_error
    neither = await router.upload_resource(_body_req(b'{"id": "a"}'))
    assert neither.status_code == 400


async def test_upload_invalid_base64_400(install):
    install(InMemoryBytesStorage())
    resp = await router.upload_resource(_body_req(b'{"id": "a", "content_base64": "not!base64!"}'))
    assert resp.status_code == 400
    assert "base64" in response_error(resp)


async def test_upload_missing_id_400(install):
    install(InMemoryBytesStorage())
    resp = await router.upload_resource(_body_req(b'{"content_text": "t"}'))
    assert resp.status_code == 400
    assert "id" in response_error(resp)


async def test_upload_invalid_json_400(install):
    install(InMemoryBytesStorage())
    resp = await router.upload_resource(_body_req(b"not json"))
    assert resp.status_code == 400
    assert "invalid JSON body" in response_error(resp)


async def test_upload_non_object_body_400(install):
    install(InMemoryBytesStorage())
    resp = await router.upload_resource(_body_req(b'"a string"'))
    assert resp.status_code == 400
    assert "must be a JSON object" in response_error(resp)


# -- delete ------------------------------------------------------------------


async def test_delete_resource(files, install):
    fake = await _with(install, files, {"a.txt": (b"x", None)})
    resp = await router.delete_resource(path_params_request(resource_id="a.txt"))
    assert response_json(resp) == {"data": {"id": "a.txt", "deleted": True}}
    assert "a.txt" not in fake.items


async def test_delete_404_missing(install):
    install(InMemoryBytesStorage())
    resp = await router.delete_resource(path_params_request(resource_id="nope.txt"))
    assert resp.status_code == 404


async def test_delete_dir(files, install):
    fake = await _with(install, files, {"d/a.txt": (b"x", None), "d/b.txt": (b"y", None), "other.txt": (b"z", None)})
    resp = await router.delete_dir(path_params_request(dir_path="d"))
    assert response_json(resp) == {"data": {"dir": "d", "deleted": True}}
    assert set(fake.items) == {"other.txt"}


@pytest.mark.parametrize(
    ("handler", "params", "refusal"),
    [
        (router.delete_resource, {"resource_id": "jq/gate"}, HELD_TEMPLATE_REFUSAL),
        (router.delete_dir, {"dir_path": "jq"}, HELD_DIRECTORY_REFUSAL),
    ],
    ids=["file", "dir"],
)
@pytest.mark.usefixtures("admin_caller")
async def test_a_held_delete_is_409_naming_its_holders(files, install, monkeypatch, handler, params, refusal):
    fake = await _with(install, files, {"jq/gate": (b".a", None)})
    hold_jq_gate(monkeypatch)
    resp = await handler(path_params_request(**params))
    assert resp.status_code == 409
    assert response_json(resp) == {"error": refusal, "holders": HELD_HOLDERS}
    assert list(fake.items) == ["jq/gate"]


async def test_a_held_id_naming_a_directory_does_not_hold_an_unrelated_delete(files, install, monkeypatch):
    fake = await _with(install, files, {"jq/gate": (b".a", None), "a.txt": (b"x", None)})
    registry = fresh_referees(monkeypatch)

    async def directory_held() -> dict[str, list[ReferenceHolder]]:
        return {"jq": [HOOK_HOLDER], "jq/gate/inner": [PRESET_HOLDER]}

    registry.register(directory_held)
    resp = await router.delete_resource(path_params_request(resource_id="a.txt"))
    assert response_json(resp) == {"data": {"id": "a.txt", "deleted": True}}
    assert list(fake.items) == ["jq/gate"]


async def test_delete_dir_404_missing(install):
    install(InMemoryBytesStorage())
    resp = await router.delete_dir(path_params_request(dir_path="nope"))
    assert resp.status_code == 404


# -- non-canonical keys: 400 with the guard's message on every id/path input -----
#
# The handlers receive the path parameter as given (a ``//``-prefixed request captures
# a leading ``/``), so every spelling reaches the guard here, the dot segments included.

_NON_CANONICAL = ["a//b", "./x", "x/.", "x/", "../x", "/a", "a/../b", ".", "a/.."]


def _non_canonical(key: str) -> str:
    return f"non-canonical store key {key!r}: a key is '/'-separated names with no empty, '.' or '..' segment"


@pytest.mark.parametrize("key", _NON_CANONICAL)
async def test_every_storage_door_refuses_a_non_canonical_key_and_changes_nothing(files, install, key: str):
    fake = await _with(install, files, {"x": (b"kept", None), "a/b": (b"kept", None), "b": (b"kept", None)})
    before = dict(fake.items)
    responses = [
        await router.stat_resource(path_params_request(resource_id=key)),
        await router.download_resource(path_params_request(resource_id=key)),
        await router.read_resource(path_params_request(resource_id=key)),
        await router.delete_resource(path_params_request(resource_id=key)),
        await router.delete_dir(path_params_request(dir_path=key)),
        await router.upload_resource(_body_req(json.dumps({"id": key, "content_text": "t"}).encode())),
    ]
    for resp in responses:
        assert resp.status_code == 400
        assert response_json(resp) == {"error": _non_canonical(key)}
    assert fake.items == before


async def test_the_storage_and_template_upload_doors_refuse_a_key_in_the_same_words(install):
    from tai42_skeleton.routers import templates as templates_router

    install(InMemoryBytesStorage())
    storage = await router.upload_resource(_body_req(b'{"id": "a//b", "content_text": "t"}'))
    template = await templates_router.upload_template(_body_req(b'{"path": "a//b", "content": "t"}'))
    assert storage.status_code == template.status_code == 400
    assert response_json(storage) == response_json(template) == {"error": _non_canonical("a//b")}


async def test_stat_provider_valueerror_is_400(files, install, monkeypatch):
    fake = cast(InMemoryBytesStorage, install(InMemoryBytesStorage()))
    files.own("ok.txt")

    async def boom(path: str):
        raise ValueError("path escapes the storage root")

    monkeypatch.setattr(fake, "stat", boom)
    resp = await router.stat_resource(path_params_request(resource_id="ok.txt"))
    assert resp.status_code == 400
    assert "escapes" in response_error(resp)


async def test_download_provider_valueerror_is_400(files, install, monkeypatch):
    fake = cast(InMemoryBytesStorage, install(InMemoryBytesStorage()))
    files.own("ok.txt")

    async def boom(path: str):
        raise ValueError("path escapes the storage root")

    monkeypatch.setattr(fake, "load_object", boom)
    resp = await router.download_resource(path_params_request(resource_id="ok.txt"))
    assert resp.status_code == 400
    assert "escapes" in response_error(resp)


async def test_delete_provider_valueerror_is_400(files, install, monkeypatch):
    fake = cast(InMemoryBytesStorage, install(InMemoryBytesStorage()))
    files.own("ok.txt")

    async def boom(path: str):
        raise ValueError("path escapes the storage root")

    monkeypatch.setattr(fake, "delete", boom)
    resp = await router.delete_resource(path_params_request(resource_id="ok.txt"))
    assert resp.status_code == 400
    assert "escapes" in response_error(resp)


async def test_upload_provider_valueerror_is_400(install, monkeypatch):
    fake = cast(InMemoryBytesStorage, install(InMemoryBytesStorage()))

    async def boom(path: str, data: bytes, content_type: str | None = None):
        raise ValueError("content is not storable by this provider")

    monkeypatch.setattr(fake, "upload_bytes", boom)
    encoded = base64.b64encode(b"\x00\x01\x02").decode("ascii")
    resp = await router.upload_resource(_body_req(json.dumps({"id": "b.bin", "content_base64": encoded}).encode()))
    assert resp.status_code == 400
    assert "not storable" in response_error(resp)


async def test_upload_of_bytes_a_text_only_provider_refuses_is_400_in_the_restores_words(install, monkeypatch):
    fake = cast(InMemoryBytesStorage, install(InMemoryBytesStorage()))

    async def text_only(path: str, data: bytes, content_type: str | None = None):
        data.decode("utf-8")

    monkeypatch.setattr(fake, "upload_bytes", text_only)
    encoded = base64.b64encode(b"\xff\xfe").decode("ascii")
    resp = await router.upload_resource(_body_req(json.dumps({"id": "b.bin", "content_base64": encoded}).encode()))
    assert resp.status_code == 400
    assert response_json(resp) == {"error": "the storage provider holds text only and cannot store this object"}


@pytest.mark.usefixtures("process_app_bound")
async def test_template_upload_of_a_new_key_the_provider_refuses_is_400_writing_nothing(files, install, monkeypatch):
    from tai42_skeleton.routers import templates as templates_router

    fake = cast(InMemoryBytesStorage, install(InMemoryBytesStorage()))

    async def refuse(path: str):
        raise ValueError(f"key {path} is kept by the store")

    monkeypatch.setattr(fake, "stat", refuse)
    resp = await templates_router.upload_template(_body_req(b'{"path": "kept/x", "content": "t"}'))
    assert resp.status_code == 400
    assert response_json(resp) == {"error": "key kept/x is kept by the store"}
    assert files.records == {}
    assert fake.items == {}


@pytest.mark.usefixtures("process_app_bound")
async def test_template_upload_over_a_stored_file_the_provider_refuses_is_400_leaving_its_record(
    files, install, monkeypatch
):
    from tai42_skeleton.routers import templates as templates_router

    fake = cast(InMemoryBytesStorage, install(InMemoryBytesStorage({"kept/x": b"live"})))
    live = files.own("kept/x")

    async def refuse(path: str, content: str):
        raise ValueError(f"key {path} is kept by the store")

    monkeypatch.setattr(fake, "upload", refuse)
    resp = await templates_router.upload_template(_body_req(b'{"path": "kept/x", "content": "t"}'))
    assert resp.status_code == 400
    assert response_json(resp) == {"error": "key kept/x is kept by the store"}
    assert files.records == {"kept/x": live}
    assert fake.items == {"kept/x": b"live"}


async def test_delete_dir_store_valueerror_is_400(files, install, monkeypatch):
    fake = cast(InMemoryBytesStorage, install(InMemoryBytesStorage({"d/a.txt": b"x"})))
    files.own("d/a.txt")

    async def refuse(path: str, ids: list[str], *, standing):
        raise ValueError("Refusing to delete the storage root or above it; a directory path is required.")

    monkeypatch.setattr(instance.app.storage.resource_manager, "delete_template_dir", refuse)
    resp = await router.delete_dir(path_params_request(dir_path="d"))
    assert resp.status_code == 400
    assert response_json(resp) == {
        "error": "Refusing to delete the storage root or above it; a directory path is required."
    }
    assert list(fake.items) == ["d/a.txt"]
    assert list(files.records) == ["d/a.txt"]


@pytest.mark.parametrize("name", ["....", "...", " ", "  ", "\t", " . "])
async def test_delete_dir_of_a_name_the_key_guard_admits_deletes_the_files_stored_under_it(files, install, name):
    fake = cast(InMemoryBytesStorage, install(InMemoryBytesStorage({"d/a.txt": b"x"})))
    files.own("d/a.txt")
    stored = await router.upload_resource(_body_req(json.dumps({"id": f"{name}/a.txt", "content_text": "t"}).encode()))
    assert stored.status_code == 200
    resp = await router.delete_dir(path_params_request(dir_path=name))
    assert response_json(resp) == {"data": {"dir": name, "deleted": True}}
    assert fake.items == {"d/a.txt": b"x"}
    assert list(files.records) == ["d/a.txt"]


# -- a provider whose setting is unset is a 501 that names the variable ---------

_UNSET = "local storage is not configured: set STORAGE_LOCAL_ROOT_PATH to the storage root directory."


@pytest.mark.parametrize(
    ("door", "request_"),
    [
        ("read_resource", lambda: path_params_request(resource_id="a.txt")),
        ("stat_resource", lambda: path_params_request(resource_id="a.txt")),
        ("download_resource", lambda: path_params_request(resource_id="a.txt")),
        ("upload_resource", lambda: _body_req(json.dumps({"id": "a.txt", "content_text": "x"}).encode())),
        ("delete_resource", lambda: path_params_request(resource_id="a.txt")),
    ],
)
async def test_an_unconfigured_provider_is_501_naming_the_variable(install, files, monkeypatch, door, request_):
    fake = install(InMemoryBytesStorage())
    files.own("a.txt")

    async def unset(*_args, **_kwargs):
        raise NotConfiguredError(_UNSET)

    for call in ("list", "stat", "load_range", "load_bytes", "load_object", "upload", "upload_bytes", "delete"):
        monkeypatch.setattr(fake, call, unset)
    resp = await getattr(router, door)(request_())
    assert (resp.status_code, response_json(resp)) == (501, {"error": _UNSET})


async def test_a_delete_reading_several_held_texts_from_an_unconfigured_provider_is_501(files, install, monkeypatch):
    fake = install(InMemoryBytesStorage())
    files.own("a.txt")
    registry = fresh_referees(monkeypatch)

    async def two_held() -> dict[str, list[ReferenceHolder]]:
        return {"jq/a": [HOOK_HOLDER], "jq/b": [PRESET_HOLDER]}

    registry.register(two_held)

    async def unset(*_args, **_kwargs):
        raise NotConfiguredError(_UNSET)

    for call in ("load", "load_bytes", "load_object", "stat", "delete"):
        monkeypatch.setattr(fake, call, unset)
    resp = await router.delete_resource(path_params_request(resource_id="a.txt"))
    assert (resp.status_code, response_json(resp)) == (501, {"error": _UNSET})


# -- with states on, a store fault is the store's and a states record fault is unreadable ----------

_STATES_TEMPLATE = {
    "kind": "state-template",
    "name": "tee",
    "schema": {"type": "object"},
    "template_jq": {"uses": {"purpose": "input", "jq": {"id": "jq/body"}}},
}


def _states_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn the states feature on over a store holding one template whose program body reads ``jq/body``."""
    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    set_states_service_gate(monkeypatch, configured=True)
    store = FakeStatesStore()
    store.templates["tee"] = {"name": "tee", "body": _STATES_TEMPLATE, "shipped_hash": None, "updated_at": 1}
    monkeypatch.setattr(instance.app._serving_core, "_states_service", StatesService(store=store))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("door", "request_"),
    [
        ("upload_resource", lambda: _body_req(json.dumps({"id": "a.txt", "content_text": "x"}).encode())),
        ("delete_resource", lambda: path_params_request(resource_id="a.txt")),
    ],
)
async def test_with_states_on_a_provider_whose_reads_are_unconfigured_is_501_naming_the_variable(
    install, files, monkeypatch, door, request_
):
    fake = install(InMemoryBytesStorage())
    files.own("a.txt")
    _states_on(monkeypatch)

    async def unset(*_args, **_kwargs):
        raise NotConfiguredError(_UNSET)

    for call in ("stat", "load_range", "load_bytes", "load_object", "load", "upload", "upload_bytes", "delete"):
        monkeypatch.setattr(fake, call, unset)
    with tai42_app.bound(instance.app):
        resp = await getattr(router, door)(request_())
    assert (resp.status_code, response_json(resp)) == (501, {"error": _UNSET})


# -- Content-Disposition filename is a well-formed quoted-string ---------------


async def test_download_disposition_escapes_quote_in_basename(files, install):
    await _with(install, files, {'weird".txt': (b"x", "text/plain")})
    resp = await router.download_resource(path_params_request(resource_id='weird".txt'))
    assert resp.status_code == 200
    # The literal ``"`` in the basename is backslash-escaped in the ASCII fallback, and the
    # additive ``filename*`` percent-encodes it — RFC 6266 § 4.3.
    assert resp.headers["content-disposition"] == 'attachment; filename="weird\\".txt"; filename*=UTF-8\'\'weird%22.txt'


def test_content_disposition_ascii_name_emits_both_parameters():
    # An ASCII name yields the quoted ``filename`` fallback plus an additive
    # ``filename*`` whose attr-char percent-encoding is a no-op.
    assert _content_disposition("report.pdf") == "attachment; filename=\"report.pdf\"; filename*=UTF-8''report.pdf"


def test_content_disposition_non_ascii_name_fallback_and_ext_value():
    # Every non-ASCII character becomes ``_`` in the fallback; ``filename*`` carries the
    # percent-encoded UTF-8 bytes.
    assert (
        _content_disposition("café☕.pdf")
        == "attachment; filename=\"caf__.pdf\"; filename*=UTF-8''caf%C3%A9%E2%98%95.pdf"
    )


def test_content_disposition_escaping_preserved(
    files,
):
    # A control character is stripped; ``"`` and ``\`` are backslash-escaped in the
    # fallback and percent-encoded in ``filename*``.
    assert (
        _content_disposition('a"b\\c\x01.txt')
        == 'attachment; filename="a\\"b\\\\c.txt"; filename*=UTF-8\'\'a%22b%5Cc.txt'
    )


# -- the entry door: GET /api/storage/entries/{id} ------------------------------------


@pytest.mark.parametrize(("resource_id", "data"), [("queries/lookup.sql", SQL), ("app/greet.js", JAVASCRIPT)])
async def test_entry_text_types_answer_their_content(files, install, resource_id: str, data: bytes):
    await _with(install, files, {resource_id: (data, None)})
    resp = await router.read_resource(path_params_request(resource_id=resource_id))
    assert resp.status_code == 200
    assert response_json(resp) == {
        "data": {"kind": "text", "id": resource_id, "content_type": None, "size": len(data), "content": data.decode()}
    }


async def test_entry_empty_object_is_empty_text(files, install):
    await _with(install, files, {"empty.txt": (b"", "text/plain")})
    resp = await router.read_resource(path_params_request(resource_id="empty.txt"))
    assert response_data(resp) == {
        "kind": "text",
        "id": "empty.txt",
        "content_type": "text/plain",
        "size": 0,
        "content": "",
    }


async def test_entry_pdf_is_a_document(files, install):
    await _with(install, files, {"docs/notes.pdf": (NOTES_PDF, "application/pdf")})
    data = response_data(await router.read_resource(path_params_request(resource_id="docs/notes.pdf")))
    assert data["kind"] == "document"
    assert "Quarterly notes" in data["content"]


async def test_entry_png_is_binary(files, install):
    image = png()
    await _with(install, files, {"img/a.png": (image, "image/png")})
    resp = await router.read_resource(path_params_request(resource_id="img/a.png"))
    assert response_json(resp) == {
        "data": {"kind": "binary", "id": "img/a.png", "content_type": "image/png", "size": len(image)}
    }


async def test_entry_missing_is_404(files, install):
    await _with(install, files, {})
    files.own("nope.txt")
    resp = await router.read_resource(path_params_request(resource_id="nope.txt"))
    assert resp.status_code == 404
    assert response_json(resp) == {"error": "resource 'nope.txt' not found"}


async def test_entry_refusals_answer_400_with_their_text(files, install):
    await _with(
        install,
        files,
        {
            "queries/latin.sql": (SQL_LATIN1, None),
            "docs/locked.pdf": (locked_pdf(), None),
        },
    )
    latin = await router.read_resource(path_params_request(resource_id="queries/latin.sql"))
    assert latin.status_code == 400
    assert response_error(latin).startswith("resource 'queries/latin.sql' cannot be loaded: ")
    locked = await router.read_resource(path_params_request(resource_id="docs/locked.pdf"))
    assert locked.status_code == 400
    assert response_json(locked) == {"error": f"resource 'docs/locked.pdf' cannot be loaded: {LOCKED_PDF_MESSAGE}"}


async def test_entry_of_a_csv_with_uneven_rows_is_its_text(files, install):
    await _with(install, files, {"data/scores.csv": (RAGGED_CSV, None)})
    body = response_data(await router.read_resource(path_params_request(resource_id="data/scores.csv")))
    assert (body["kind"], body["content"]) == ("text", RAGGED_CSV.decode())


async def test_entry_genuine_provider_failure_is_not_mapped(files, install, monkeypatch):
    fake = await _with(install, files, {"a.txt": (b"hello", None)})

    async def _fail(path: str, start: int, length: int) -> bytes:
        raise RuntimeError("upstream 502")

    monkeypatch.setattr(fake, "load_range", _fail)
    # Unmapped, it reaches the server's 500 handler.
    with pytest.raises(RuntimeError, match="upstream 502"):
        await router.read_resource(path_params_request(resource_id="a.txt"))


@pytest.mark.usefixtures("files_extra_missing")
async def test_entry_without_the_files_extra_is_501_while_presence_still_answers(files, install, monkeypatch):
    from tai42_skeleton.routers import storage_presence

    await _with(install, files, {"a.txt": (b"hello", None)})
    resp = await router.read_resource(path_params_request(resource_id="a.txt"))
    assert resp.status_code == 501
    assert response_json(resp) == {"error": FILES_INSTALL_LINE, "code": "files-not-configured"}
    monkeypatch.setattr(instance.app, "effective_router_modules", lambda: ["tai42_skeleton.routers.storage"])
    presence = await storage_presence.storage_info(path_params_request())
    assert presence.status_code == 200
