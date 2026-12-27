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


_RECORD = "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"


def _body(spec: dict, path: str, method: str) -> dict:
    schema = spec["paths"][path][method]["requestBody"]["content"]["application/json"]["schema"]
    return spec["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]


@pytest.mark.parametrize(
    ("path", "method", "fields", "required"),
    [
        (f"{_RECORD}/deltas", "post", {"ops", "op_id"}, ["ops"]),
        (f"{_RECORD}/fold", "post", {"into", "mode"}, ["into", "mode"]),
        (f"{_RECORD}/template-jq/{{program}}", "post", {"input", "op_id"}, []),
        ("/api/states/{name}/records/search", "post", {"filters", "cursor", "page_size"}, []),
        (
            "/api/states/{name}/attachments/{template}",
            "patch",
            {"declarations", "options"},
            ["declarations"],
        ),
        ("/api/conversations/persons/{person_id}/locale", "put", {"locale"}, []),
    ],
)
def test_a_body_its_door_reads_itself_is_published_with_its_fields(
    spec: dict, path: str, method: str, fields: set[str], required: list[str]
) -> None:
    body = _body(spec, path, method)
    assert set(body["properties"]) == fields
    assert body.get("required", []) == required


@pytest.mark.parametrize(
    ("path", "method"),
    [(_RECORD, "put"), (_RECORD, "patch"), ("/api/states/{name}/records/validate", "post")],
)
def test_a_document_that_is_the_whole_body_is_published_as_an_open_object(spec: dict, path: str, method: str) -> None:
    body = _body(spec, path, method)
    assert body["type"] == "object"
    assert "properties" not in body


def test_the_media_upload_publishes_its_one_file_part(spec: dict) -> None:
    schema = spec["paths"]["/api/media"]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]
    name = schema["$ref"].rsplit("/", 1)[1]
    assert spec["components"]["schemas"][name]["properties"]["file"] == {
        "format": "binary",
        "title": "File",
        "type": "string",
    }
