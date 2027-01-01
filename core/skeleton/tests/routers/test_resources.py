"""Resources router: load a stored resource by id, with the text/media/404/400
surface and the adapter's media serialization over HTTP."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastmcp.utilities.types import Image

import tai42_skeleton.operations.resources as resources_ops
import tai42_skeleton.routers.resources as router
from tai42_skeleton.app.template_delete_referees import agent_holders_of
from tai42_skeleton.template import ResourceManager

from .._fakes.content_fixtures import (
    FILES_INSTALL_LINE,
    LOCKED_PDF_MESSAGE,
    RAGGED_CSV,
    RAGGED_CSV_MESSAGE,
    locked_pdf,
)
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.resource_loader import ScriptedResourceLoader
from .._fakes.served_references import no_media_of_this_deployment, unread_served_media
from .._fakes.stored_use import EveryStoredIdUsable
from .._fakes.template_holders import app_held_templates
from .._http_responses import response_data, response_error, response_json
from ._json_body_stand_in import json_body_stand_in


@pytest.fixture
def bind(monkeypatch):
    def _bind(manager: ScriptedResourceLoader) -> ScriptedResourceLoader:
        fake_app = SimpleNamespace(storage=SimpleNamespace(resource_manager=manager))
        monkeypatch.setattr(resources_ops, "tai42_app", fake_app)
        return manager

    return _bind


async def test_get_text_unrendered(bind):
    bind(ScriptedResourceLoader(loaded="raw {{ body }}"))
    resp = await router.get_resource_by_id(json_body_stand_in({"resource_id": "doc.txt"}))
    assert resp.status_code == 200
    assert response_data(resp) == "raw {{ body }}"


async def test_get_route_fetches_as_is_from_query(bind):
    # The read-classed GET door parses ``resource_id`` from the query string (no body)
    # and returns the stored resource as-is. The manager renders to "", so getting the
    # raw loaded text back proves no render happened.
    bind(ScriptedResourceLoader(loaded="raw {{ body }}", rendered="RENDERED"))
    resp = await router.fetch_resource(json_body_stand_in(query_params={"resource_id": "doc.txt"}))
    assert resp.status_code == 200
    assert response_data(resp) == "raw {{ body }}"


async def test_get_renders_with_kwargs(bind):
    bind(ScriptedResourceLoader(loaded="Hello {{ name }}", rendered="Hello Ada"))
    resp = await router.get_resource_by_id(json_body_stand_in({"resource_id": "greet.j2", "kwargs": {"name": "Ada"}}))
    assert response_data(resp) == "Hello Ada"


async def test_get_media_serializes_over_http(bind):
    # The adapter converts a fastmcp media return to its JSON-native MCP wire block.
    bind(ScriptedResourceLoader(loaded=Image(data=b"\x89PNG\r\n", format="png")))
    resp = await router.get_resource_by_id(json_body_stand_in({"resource_id": "logo.png"}))
    assert resp.status_code == 200
    block = response_data(resp)
    assert block["type"] == "image"
    assert block["mimeType"] == "image/png"
    assert "data" in block  # base64 payload


async def test_get_missing_is_404(bind):
    bind(ScriptedResourceLoader(raise_exc=FileNotFoundError("gone")))
    resp = await router.get_resource_by_id(json_body_stand_in({"resource_id": "gone.txt"}))
    assert resp.status_code == 404
    assert "not found" in response_error(resp)


async def test_render_media_is_400(bind):
    bind(ScriptedResourceLoader(loaded=Image(data=b"\x89PNG", format="png")))
    resp = await router.get_resource_by_id(json_body_stand_in({"resource_id": "logo.png", "kwargs": {"x": 1}}))
    assert resp.status_code == 400
    assert "Cannot render media" in response_error(resp)


def _bind_recording(monkeypatch, objects: dict[str, bytes]) -> InMemoryBytesStorage:
    provider = InMemoryBytesStorage(objects)
    manager = ResourceManager(
        provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )
    monkeypatch.setattr(resources_ops, "tai42_app", SimpleNamespace(storage=SimpleNamespace(resource_manager=manager)))
    return provider


async def _both_doors(resource_id: str):
    return [
        await router.fetch_resource(json_body_stand_in(query_params={"resource_id": resource_id})),
        await router.get_resource_by_id(json_body_stand_in({"resource_id": resource_id})),
    ]


async def test_an_extractors_failure_is_400_with_its_text_on_both_doors(monkeypatch):
    _bind_recording(monkeypatch, {"docs/locked.pdf": locked_pdf(), "data/scores.csv": RAGGED_CSV})
    for resp in await _both_doors("docs/locked.pdf"):
        assert resp.status_code == 400
        assert response_json(resp) == {"error": f"resource 'docs/locked.pdf' cannot be loaded: {LOCKED_PDF_MESSAGE}"}
    for resp in await _both_doors("data/scores.csv"):
        assert resp.status_code == 400
        assert response_json(resp) == {"error": f"resource 'data/scores.csv' cannot be loaded: {RAGGED_CSV_MESSAGE}"}


@pytest.mark.parametrize(
    ("address", "reason"),
    [
        ("ftp://host/x", "bare storage ids and the references of files this deployment serves are supported"),
        ("data:text/plain", "Malformed data URI"),
        ("http://127.0.0.1/x", "SSRF guard blocked host '127.0.0.1'"),
    ],
)
async def test_an_address_the_loader_refuses_is_400_with_the_reason_on_both_doors(monkeypatch, address, reason):
    _bind_recording(monkeypatch, {})
    for resp in await _both_doors(address):
        assert resp.status_code == 400
        assert reason in response_error(resp)


@pytest.mark.usefixtures("files_extra_missing")
async def test_without_the_files_extra_both_doors_answer_501(monkeypatch):
    _bind_recording(monkeypatch, {"a.txt": b"hello"})
    for resp in await _both_doors("a.txt"):
        assert resp.status_code == 501
        assert response_json(resp) == {"error": FILES_INSTALL_LINE, "code": "files-not-configured"}
