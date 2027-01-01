"""The publish's two forms, a JSON body and a multipart upload, and the bounds an upload meets."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from starlette.responses import Response

from tai42_skeleton.app.route_registry.metadata import RouteMetadata
from tai42_skeleton.app.route_registry.scan import load_all_routes
from tai42_skeleton.middleware import body_limit
from tai42_skeleton.middleware.body_limit import BodyLimitMiddleware
from tai42_skeleton.operations.limits.defaults import person_settings_defaults
from tai42_skeleton.routers.publications import publish_version

from .._deployment_settings import turn_default_database_on
from .._fakes.caller_identity import bound_caller_identity
from .._http_requests import http_request, json_request
from .._http_responses import response_data, response_error, response_json
from ._publishing_world import SESSION, PublishingWorld, stand_publishing_world

pytestmark = pytest.mark.usefixtures("process_app_bound", "publications_pg")

_PATH = "/api/publications/notes/versions"

#: What a form gives beside its files: the kind of the publication the publish makes.
_FILES_KIND = {"kind": "files"}


@pytest.fixture(autouse=True)
def world(monkeypatch: pytest.MonkeyPatch) -> PublishingWorld:
    turn_default_database_on(monkeypatch)
    return stand_publishing_world(monkeypatch)


@pytest.fixture(autouse=True)
def alice() -> Iterator[None]:
    with bound_caller_identity("alice"):
        yield


async def _uploaded(files: dict[str, bytes], **texts: str) -> Response:
    """The route's answer to a form of ``files`` by their paths, and ``texts``."""
    parts = [("files", (path, data)) for path, data in files.items()]
    form = httpx.Request("POST", f"http://platform{_PATH}", files=parts, data=texts)
    return await publish_version(
        http_request("POST", _PATH, body=form.read(), headers=form.headers, path_params={"name": "notes"})
    )


async def _sent(body: dict[str, Any]) -> Response:
    return await publish_version(json_request("POST", _PATH, body=body, name="notes"))


async def test_a_json_body_publishes_a_session_s_folder(world: PublishingWorld) -> None:
    world.put_folder("site", {"index.html": b"<p>hi</p>"})
    answer = await _sent({"session": SESSION, "path": "site", "kind": "files"})
    assert answer.status_code == 201
    published = response_data(answer)
    assert (published["version"], published["is_live"]) == (1, True)
    assert published["address"] == "https://notes.pages.example.net"


async def test_an_upload_publishes_each_file_at_its_path(world: PublishingWorld) -> None:
    answer = await _uploaded({"index.html": b"<p>hi</p>", "img/a.png": b"\x89PNG"}, **_FILES_KIND)
    assert answer.status_code == 201
    assert response_data(answer)["body"]["files"] == {"count": 2, "bytes": 13}
    assert sorted(key.split("/", 2)[-1].rsplit("/", 1)[-1] for key in world.storage.items) == ["a.png", "index.html"]


@pytest.mark.parametrize("form", ["json", "upload"])
async def test_both_forms_publish_without_going_live(world: PublishingWorld, form: str) -> None:
    world.limit(publish_not_live=True)
    world.store_file("notes.txt", b"hi")
    if form == "json":
        answer = await _sent({"stored": "notes.txt", "kind": "files", "live": False})
    else:
        answer = await _uploaded({"notes.txt": b"hi"}, live="false", **_FILES_KIND)
    assert (answer.status_code, response_data(answer)["is_live"]) == (201, False)


async def test_a_form_field_the_publish_does_not_know_is_refused() -> None:
    answer = await _uploaded({"a.txt": b"a"}, colour="red", **_FILES_KIND)
    assert answer.status_code == 400
    assert response_error(answer) == "invalid publish: Extra inputs are not permitted"


async def test_a_body_that_is_no_form_is_refused() -> None:
    headers = {"content-type": "multipart/form-data"}
    answer = await publish_version(
        http_request("POST", _PATH, body=b"x", headers=headers, path_params={"name": "notes"})
    )
    assert (answer.status_code, response_json(answer)) == (400, {"error": "the upload is not a multipart form"})


async def test_an_upload_has_no_count_of_files_it_stops_at() -> None:
    answer = await _uploaded({f"page-{number}.txt": b"x" for number in range(1001)}, **_FILES_KIND)
    assert answer.status_code == 201
    assert response_data(answer)["body"]["files"]["count"] == 1001


async def test_files_up_to_the_person_s_limit_are_taken_and_one_byte_more_is_refused(world: PublishingWorld) -> None:
    world.limit(max_publication_version_bytes=1000)
    taken = await _uploaded({"a.txt": b"a" * 600, "b.txt": b"b" * 400}, **_FILES_KIND)
    assert taken.status_code == 201
    refused = await _uploaded({"a.txt": b"a" * 600, "b.txt": b"b" * 401})
    assert refused.status_code == 413
    assert "1000" in response_error(refused)


def _publish_route() -> RouteMetadata:
    [route] = [m for m in load_all_routes() if m.path == "/api/publications/{name}/versions" and "POST" in m.methods]
    return route


def test_the_body_bound_leaves_the_largest_version_as_much_again_for_its_framing() -> None:
    assert _publish_route().max_body_bytes == 2 * person_settings_defaults().publications_max_version_bytes


async def test_an_upload_past_the_body_bound_is_refused_naming_the_setting() -> None:
    limit = person_settings_defaults().publications_max_version_bytes
    body_limit._reset_body_limit_route_matchers_cache()
    request = http_request("POST", _PATH, headers={"content-length": str(2 * limit + 1)})
    sent: list[Any] = []

    async def never_reached(*_asgi: object) -> None:
        raise AssertionError("the upload past the bound reached the route")

    async def send(message: Any) -> None:
        sent.append(message)

    await BodyLimitMiddleware(never_reached)(request.scope, request.receive, send)

    refused = Response(sent[1]["body"], status_code=sent[0]["status"])
    assert refused.status_code == 413
    assert f"TAI_PUBLICATIONS_MAX_VERSION_BYTES ({limit})" in response_error(refused)
