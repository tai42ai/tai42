"""Commits on the one branch: made in turn, and made again where one made elsewhere got in between."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable

import pytest
from httpx import HTTPStatusError
from tai42_kit.time_testing import in_virtual_time

from tai42_storage_github import GithubStorage
from tai42_storage_github.branch_commits import CONFLICT_WAITS

from .conftest import head_answer, make_response

CONTENTS = "https://api.github.com/repos/acme/content/contents/"


class _Branch:
    """A branch that answers 409 to a commit when another landed while it was being made."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.commits = 0
        self.refused = 0
        #: Run once, while the next commit is being made: a commit made elsewhere.
        self.elsewhere: Callable[[], None] | None = None

    def _sha(self, path: str) -> str:
        return f"sha-{self.files[path].hex()}"

    async def get(self, url: str, **_: object):
        if not url.startswith(CONTENTS):
            return head_answer()
        path = url.removeprefix(CONTENTS)
        if path not in self.files:
            return make_response(status=404)
        return make_response(json_body={"type": "file", "sha": self._sha(path)})

    async def _commit(self, url: str, sha: str | None, change: Callable[[str], object]):
        path = url.removeprefix(CONTENTS)
        head = self.commits
        await asyncio.sleep(0.1)
        if self.elsewhere is not None:
            land, self.elsewhere = self.elsewhere, None
            land()
            self.commits += 1
        if self.commits != head or sha != (self._sha(path) if path in self.files else None):
            self.refused += 1
            return make_response(status=409)
        change(path)
        self.commits += 1
        return make_response()

    async def put(self, url: str, *, json: dict[str, str], **_: object):
        data = base64.b64decode(json["content"])
        return await self._commit(url, json.get("sha"), lambda path: self.files.update({path: data}))

    async def request(self, method: str, url: str, *, json: dict[str, str], **_: object):
        assert method == "DELETE"
        return await self._commit(url, json["sha"], self.files.pop)


@pytest.fixture
def branch(client) -> _Branch:
    standing = _Branch()
    client.get.side_effect = standing.get
    client.put.side_effect = standing.put
    client.request.side_effect = standing.request
    return standing


@in_virtual_time
async def test_writes_and_deletes_asked_at_once_all_land_and_none_is_refused(branch):
    branch.files = {"old/a": b"a", "old/b": b"b"}
    storage = GithubStorage()

    async with asyncio.TaskGroup() as group:
        for n in range(6):
            group.create_task(storage.upload_bytes(f"site/{n}", bytes([n])))
        group.create_task(GithubStorage().upload("note", "text"))
        group.create_task(storage.delete("old/a"))
        group.create_task(storage.delete("old/b"))

    assert branch.files == {**{f"site/{n}": bytes([n]) for n in range(6)}, "note": b"text"}
    assert branch.refused == 0


@in_virtual_time
async def test_a_write_that_meets_a_commit_made_elsewhere_lands_over_the_file_it_left(branch):
    branch.files["a"] = b"first"
    branch.elsewhere = lambda: branch.files.update({"a": b"theirs"})

    await GithubStorage().upload_bytes("a", b"ours")

    assert branch.files == {"a": b"ours"}
    assert branch.refused == 1


@in_virtual_time
async def test_a_delete_that_meets_a_commit_made_elsewhere_deletes_the_file_it_left(branch):
    branch.files["a"] = b"first"
    branch.elsewhere = lambda: branch.files.update({"a": b"theirs"})

    await GithubStorage().delete("a")

    assert branch.files == {}
    assert branch.refused == 1


@in_virtual_time
async def test_a_delete_whose_file_a_commit_made_elsewhere_removed_raises_filenotfound(branch):
    branch.files["a"] = b"first"
    branch.elsewhere = branch.files.clear

    with pytest.raises(FileNotFoundError):
        await GithubStorage().delete("a")


@in_virtual_time
async def test_a_write_refused_on_every_try_raises_githubs_error_and_the_next_one_goes_on(client):
    client.get.return_value = make_response(status=404)
    client.put.return_value = make_response(status=409)

    with pytest.raises(HTTPStatusError) as refused:
        await GithubStorage().upload_bytes("a", b"a")

    assert refused.value.response.status_code == 409
    assert client.put.await_count == len(CONFLICT_WAITS) + 1

    client.put.return_value = make_response()
    await GithubStorage().upload_bytes("a", b"a")
