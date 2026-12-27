"""``POST /api/media``: one multipart file ingested as the caller's pending media, each refusal its status and text."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.interactions import MediaKind, MediaStoreUnavailableError

from tai42_skeleton.interactions.media_ingest import (
    MediaOverCapError,
    MediaTypeDisagreesError,
    MediaTypeRefusedError,
)
from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.routers import media as router

from .._http_responses import response_json
from .interactions._harness import make_request

_BOUNDARY = "xyz"
_NO_METADATA_BACKEND = "inbound media metadata requires the redis conversations backend"


def _multipart(*, with_file: bool = True) -> bytes:
    parts = [f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="note"\r\n\r\nhi\r\n']
    if with_file:
        parts.append(
            f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="a.png"\r\n'
            "Content-Type: image/png\r\n\r\nPNGDATA\r\n"
        )
    parts.append(f"--{_BOUNDARY}--\r\n")
    return "".join(parts).encode()


def _request(body: bytes) -> Any:
    return make_request("POST", body=body, headers={"content-type": f"multipart/form-data; boundary={_BOUNDARY}"})


@pytest.fixture
def ingest(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {"raise": None}

    async def fake(*, source: Any, declared_mime: str | None, filename: str | None, **kw: Any) -> Any:
        seen["bytes"] = b"".join([chunk async for chunk in source])
        seen.update(declared_mime=declared_mime, filename=filename, principal=kw["principal"])
        if seen["raise"] is not None:
            raise seen["raise"]
        item = SimpleNamespace(kind=MediaKind.IMAGE)
        return SimpleNamespace(media_id="m1", item=item, mime="image/png")

    monkeypatch.setattr(router, "ingest_principal_media", fake)
    monkeypatch.setattr(router, "caller", lambda: "alice")
    return seen


async def test_a_file_is_ingested_as_the_caller_s_pending_media(ingest: dict[str, Any]) -> None:
    response = await router.upload_media(_request(_multipart()))
    assert response.status_code == 200
    assert response_json(response) == {"data": {"media_id": "m1", "kind": "image", "mime": "image/png"}}
    assert ingest["bytes"] == b"PNGDATA"
    assert (ingest["filename"], ingest["principal"]) == ("a.png", "alice")


@pytest.mark.parametrize(
    ("error", "status", "text"),
    [
        (MediaOverCapError("over", cap=10), 413, "the file exceeds the media read bound (10 bytes)"),
        (MediaTypeRefusedError("no", mime="text/html"), 415, "text/html is not an accepted media type"),
        (
            MediaTypeDisagreesError(declared="audio/ogg", mime="image/png"),
            415,
            "the file is stated as audio/ogg, but its content is image/png",
        ),
        (MediaStoreUnavailableError("no blob provider"), 503, "no blob provider"),
        (NotSupportedError(_NO_METADATA_BACKEND), 501, _NO_METADATA_BACKEND),
    ],
)
async def test_each_refusal_answers_its_status(
    ingest: dict[str, Any], error: Exception, status: int, text: str
) -> None:
    ingest["raise"] = error
    response = await router.upload_media(_request(_multipart()))
    assert response.status_code == status
    assert response_json(response) == {"error": text}


async def test_a_form_without_a_file_is_refused(ingest: dict[str, Any]) -> None:
    response = await router.upload_media(_request(_multipart(with_file=False)))
    assert response.status_code == 400
    assert response_json(response) == {"error": "the upload carries no file"}
