"""The files door's routes: the put's body and tar form, the get's three answers, refusals as their status."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from tai42_skeleton.operations.errors import ConflictError, NotSupportedError
from tai42_skeleton.operations.sessions.session_files import WorkspaceRead
from tai42_skeleton.routers import sessions as router

from .interactions._harness import make_request

_PARAMS = {"session_id": "s1", "path": "dir/a.txt"}


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {"raise": None}

    async def reached(session_id: str) -> None:
        seen["reached"] = session_id

    async def put(session_id: str, path: str, data: bytes, *, directory: bool) -> dict[str, Any]:
        seen["put"] = (session_id, path, data, directory)
        if seen["raise"] is not None:
            raise seen["raise"]
        return {"path": path, "bytes": len(data)}

    async def get(session_id: str, path: str) -> WorkspaceRead:
        if seen["raise"] is not None:
            raise seen["raise"]
        directory = not path.endswith(".txt")
        return WorkspaceRead(content=b"tar" if directory else b"file", directory=directory)

    async def listing(session_id: str, path: str) -> list[Any]:
        return [SimpleNamespace(model_dump=lambda mode: {"name": "a.txt"})]

    monkeypatch.setattr(router, "reached_session", reached)
    monkeypatch.setattr(router.files, "put_session_file", put)
    monkeypatch.setattr(router.files, "get_session_file", get)
    monkeypatch.setattr(router.files, "list_session_files", listing)
    return seen


async def test_a_put_writes_the_body_and_a_tar_body_as_a_directory(files: dict[str, Any]) -> None:
    response = await router.put_session_file(make_request("PUT", path_params=_PARAMS, body=b"abc"))
    assert json.loads(bytes(response.body)) == {"data": {"path": "dir/a.txt", "bytes": 3}}
    assert files["put"] == ("s1", "dir/a.txt", b"abc", False)
    headers = {"content-type": "application/x-tar"}
    await router.put_session_file(make_request("PUT", path_params=_PARAMS, body=b"t", headers=headers))
    assert files["put"][3] is True


async def test_a_refusal_answers_its_status(files: dict[str, Any]) -> None:
    files["raise"] = ConflictError("session s1 is closed")
    response = await router.put_session_file(make_request("PUT", path_params=_PARAMS, body=b"a"))
    assert (response.status_code, json.loads(bytes(response.body))) == (409, {"error": "session s1 is closed"})


async def test_a_directory_verb_the_provider_lacks_answers_501_with_its_text(files: dict[str, Any]) -> None:
    files["raise"] = NotSupportedError("get_file(directory=True): not supported by SomeSandbox")
    response = await router.get_session_file(make_request("GET", path_params={**_PARAMS, "path": "dir"}))
    assert (response.status_code, json.loads(bytes(response.body))) == (
        501,
        {"error": "get_file(directory=True): not supported by SomeSandbox"},
    )


async def test_a_put_under_a_file_answers_409_with_its_text(files: dict[str, Any]) -> None:
    files["raise"] = ConflictError("path 'dir/a.txt' lies under a file")
    response = await router.put_session_file(make_request("PUT", path_params=_PARAMS, body=b"a"))
    assert (response.status_code, json.loads(bytes(response.body))) == (
        409,
        {"error": "path 'dir/a.txt' lies under a file"},
    )


async def test_a_get_answers_a_file_a_directory_s_tar_or_a_listing(files: dict[str, Any]) -> None:
    plain = await router.get_session_file(make_request("GET", path_params=_PARAMS))
    assert (plain.body, plain.media_type) == (b"file", "application/octet-stream")
    tar = await router.get_session_file(make_request("GET", path_params={**_PARAMS, "path": "dir"}))
    assert (tar.body, tar.media_type) == (b"tar", "application/x-tar")
    listing = await router.get_session_file(
        make_request("GET", path_params=_PARAMS, headers={"accept": "application/json"})
    )
    assert json.loads(bytes(listing.body)) == {"data": {"entries": [{"name": "a.txt"}]}}
