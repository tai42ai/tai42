"""OpenAPI emission — request bodies: each published under the content type its route reads."""

from __future__ import annotations

import pytest


@pytest.mark.parametrize(
    ("path", "method", "media_types"),
    [
        ("/api/media", "post", ["multipart/form-data"]),
        ("/api/sessions/{session_id}/files/{path}", "put", ["application/octet-stream", "application/x-tar"]),
        ("/api/sessions", "post", ["application/json"]),
    ],
)
def test_a_request_body_is_published_under_the_content_types_its_route_reads(
    spec: dict, path: str, method: str, media_types: list[str]
) -> None:
    assert list(spec["paths"][path][method]["requestBody"]["content"]) == media_types


def test_the_media_upload_publishes_its_one_file_part(spec: dict) -> None:
    schema = spec["paths"]["/api/media"]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]
    name = schema["$ref"].rsplit("/", 1)[1]
    assert spec["components"]["schemas"][name]["properties"]["file"] == {
        "format": "binary",
        "title": "File",
        "type": "string",
    }
