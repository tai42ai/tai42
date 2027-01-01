"""A version published without going live: it answers at its preview address while the publication's address keeps the
live one, until a go-live makes it live. Every version of files keeps its preview address; an app has one version under
test, run in a sandbox beside the live one's.

Both sandboxes of an app listen on the host's loopback here, so its version under test takes a port of its own, and one
that goes live is not visited at its preview address first: the sandbox that visit starts would hold the port.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.publications import (
    NOT_LIVE_NOT_GRANTED,
    NOTHING_HERE,
    NOTHING_PUBLISHED,
    app_lane,
    app_start,
    assert_page,
    go_live,
    grant_not_live,
    publication_name,
    publication_path,
    publish,
    publish_app,
    put_folder,
    save_settings,
    visit,
)
from tai42_e2e.session_setup import opened, person_key, template
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:publishing", "kind:versioning", "kind:storage", "setting:agent-kind:e2e-fake-kind")

#: The folder of the session's workspace each version is published from.
_FOLDER = "site"


@dataclass(frozen=True)
class _Publisher:
    """A person with a session, publishing one publication; each version is a page of one text."""

    api: ApiClient
    session_id: str
    name: str

    async def files(self, text: str, *, live: bool = True) -> dict[str, Any]:
        """Publish a files version whose page reads ``text``."""
        await self._write(text)
        return await publish(self.api, self.name, session=self.session_id, path=_FOLDER, kind="files", live=live)

    async def app(self, text: str, *, port: int, live: bool = True) -> dict[str, Any]:
        """Publish an app version that listens on ``port`` and whose page reads ``text``."""
        await self._write(text)
        return await publish_app(self.api, self.name, self.session_id, _FOLDER, port=port, live=live)

    async def _write(self, text: str) -> None:
        await put_folder(self.api, self.session_id, _FOLDER, {"index.html": text.encode()})

    async def versions(self) -> list[dict[str, Any]]:
        return await self.api.get(publication_path(self.name, "/versions"))

    async def preview_addresses(self) -> list[str | None]:
        """The preview address of each version, in their order, ``None`` where it does not answer."""
        return [version["preview_address"] for version in await self.versions()]

    async def version_under_test(self) -> int | None:
        """The number of the app's version under test, as the publication and its versions both name it."""
        test = (await self.api.get(publication_path(self.name)))["test"]
        number = None if test is None else test["version"]
        assert [version["version"] for version in await self.versions() if version["is_test"]] == (
            [] if number is None else [number]
        )
        return number


async def _publisher(stack: TaiStack, uniq: Callable[[str], str], *, granted: bool = True) -> _Publisher:
    """A person with an open session who may publish without going live where ``granted``."""
    key = person_key(stack, uniq)
    if granted:
        await grant_not_live(stack.api(), key.owner_id)
    api = key.api(stack.base_url())
    return _Publisher(api, await opened(api, await template(api, uniq)), publication_name(uniq))


async def _assert_reads(stack: TaiStack, url: str, text: str) -> None:
    """A visitor of ``url`` reads the page ``text``."""
    answer = await visit(stack, url)
    assert (answer.status_code, answer.text) == (200, text)


async def _assert_nothing_here(stack: TaiStack, url: str) -> None:
    assert_page(await visit(stack, url), NOTHING_HERE)


async def test_a_files_version_not_live_answers_at_its_preview_address_until_it_goes_live(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    publisher = await _publisher(sessions_stack, uniq)
    first = await publisher.files("one")
    second = await publisher.files("two", live=False)
    assert (second["version"], second["is_live"], second["is_test"]) == (2, False, False)
    await _assert_reads(sessions_stack, second["preview_address"], "two")
    await _assert_reads(sessions_stack, second["address"], "one")

    assert (await go_live(publisher.api, publisher.name, 2))["live"]["version"] == 2
    await _assert_reads(sessions_stack, second["address"], "two")
    assert [
        (version["version"], version["is_live"], version["preview_address"]) for version in await publisher.versions()
    ] == [
        (1, False, first["preview_address"]),
        (2, True, second["preview_address"]),
    ]
    await _assert_reads(sessions_stack, first["preview_address"], "one")
    await _assert_reads(sessions_stack, second["preview_address"], "two")


async def test_a_first_files_version_not_live_leaves_the_address_with_nothing_published(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    publisher = await _publisher(sessions_stack, uniq)
    content = await publisher.files("one", live=False)
    assert content["version"] == 2
    assert_page(await visit(sessions_stack, content["address"]), NOTHING_PUBLISHED)
    await _assert_reads(sessions_stack, content["preview_address"], "one")

    await go_live(publisher.api, publisher.name, 2)
    await _assert_reads(sessions_stack, content["address"], "one")


async def test_a_publish_not_live_without_the_grant_is_refused_and_writes_nothing(
    sessions_stack: TaiStack, uniq: Callable[[str], str], app_port: Callable[[], int]
) -> None:
    publisher = await _publisher(sessions_stack, uniq, granted=False)
    await publisher.files("one")
    source = {"session": publisher.session_id, "path": _FOLDER, "live": False}
    held = publication_path(publisher.name, "/versions")
    assert await publisher.api.post(held, json=source, expect=403) == {"error": NOT_LIVE_NOT_GRANTED}
    assert [version["version"] for version in await publisher.versions()] == [1]

    port = app_port()
    app = publication_name(uniq)
    first = {**source, "kind": "app", "start": app_start(port), "port": port}
    refused = await publisher.api.post(publication_path(app, "/versions"), json=first, expect=403)
    assert refused == {"error": NOT_LIVE_NOT_GRANTED}
    await publisher.api.get(publication_path(app), expect=404)


async def test_an_app_s_version_under_test_runs_beside_the_live_one_and_the_next_one_replaces_it(
    sessions_stack: TaiStack, uniq: Callable[[str], str], app_port: Callable[[], int]
) -> None:
    publisher = await _publisher(sessions_stack, uniq)
    live = await publisher.app("one", port=app_port())
    await _assert_reads(sessions_stack, live["address"], "one")
    live_start = (await app_lane(publisher.api, publisher.name))["started_at"]

    second = await publisher.app("two", port=app_port(), live=False)
    assert (second["is_live"], second["is_test"]) == (False, True)
    before = await app_lane(publisher.api, publisher.name, "test")
    assert (before["state"], before["version"], before["held_version"]) == ("asleep", 2, None)
    await _assert_reads(sessions_stack, second["preview_address"], "two")
    started = await app_lane(publisher.api, publisher.name, "test")
    assert (started["state"], started["held_version"]) == ("up", 2)
    assert await publisher.preview_addresses() == [None, second["preview_address"]]

    third = await publisher.app("three", port=app_port(), live=False)
    assert await publisher.version_under_test() == 3
    await _assert_nothing_here(sessions_stack, second["preview_address"])
    # The third version's port is its own, so what answers there is its process, not the second's.
    await _assert_reads(sessions_stack, third["preview_address"], "three")
    replaced = await app_lane(publisher.api, publisher.name, "test")
    assert (replaced["state"], replaced["held_version"]) == ("up", 3)

    await _assert_reads(sessions_stack, live["address"], "one")
    untouched = await app_lane(publisher.api, publisher.name)
    assert (untouched["held_version"], untouched["started_at"]) == (1, live_start)


async def test_a_first_app_version_not_live_leaves_the_address_with_nothing_published(
    sessions_stack: TaiStack, uniq: Callable[[str], str], app_port: Callable[[], int]
) -> None:
    publisher = await _publisher(sessions_stack, uniq)
    content = await publisher.app("one", port=app_port(), live=False)
    assert await publisher.version_under_test() == content["version"] == 2
    assert_page(await visit(sessions_stack, content["address"]), NOTHING_PUBLISHED)
    await _assert_reads(sessions_stack, content["preview_address"], "one")
    assert (await app_lane(publisher.api, publisher.name))["state"] == "nothing published"


async def test_a_go_live_with_the_version_under_test_restarts_the_live_app_and_leaves_none_under_test(
    sessions_stack: TaiStack, uniq: Callable[[str], str], app_port: Callable[[], int]
) -> None:
    publisher = await _publisher(sessions_stack, uniq)
    first = await publisher.app("one", port=app_port())
    await _assert_reads(sessions_stack, first["address"], "one")
    first_start = (await app_lane(publisher.api, publisher.name))["started_at"]

    port = app_port()
    second = await publisher.app("two", port=port, live=False)
    assert (await go_live(publisher.api, publisher.name, 2))["test"] is None
    await _assert_reads(sessions_stack, second["address"], "two")
    restarted = await app_lane(publisher.api, publisher.name)
    assert (restarted["state"], restarted["held_version"]) == ("up", 2)
    assert restarted["started_at"] != first_start

    third = await publisher.app("three", port=port)
    assert await publisher.version_under_test() is None
    await _assert_reads(sessions_stack, third["address"], "three")
    assert await publisher.preview_addresses() == [None, None, None]
    await _assert_nothing_here(sessions_stack, second["preview_address"])


async def test_a_settings_save_and_a_live_publish_leave_the_version_under_test(
    sessions_stack: TaiStack, uniq: Callable[[str], str], app_port: Callable[[], int]
) -> None:
    publisher = await _publisher(sessions_stack, uniq)
    live_port = app_port()
    await publisher.app("one", port=live_port)
    under_test = await publisher.app("two", port=app_port(), live=False)

    await save_settings(publisher.api, publisher.name, domain=f"{publisher.name}.localhost")
    assert await publisher.version_under_test() == 2
    third = await publisher.app("three", port=live_port)
    assert await publisher.version_under_test() == 2
    await _assert_reads(sessions_stack, third["address"], "three")
    await _assert_reads(sessions_stack, under_test["preview_address"], "two")


async def test_a_go_live_with_an_older_app_version_puts_none_under_test(
    sessions_stack: TaiStack, uniq: Callable[[str], str], app_port: Callable[[], int]
) -> None:
    publisher = await _publisher(sessions_stack, uniq)
    port = app_port()
    first = await publisher.app("one", port=port)
    await publisher.app("two", port=port)
    await go_live(publisher.api, publisher.name, 1)
    assert await publisher.version_under_test() is None
    await _assert_reads(sessions_stack, first["address"], "one")
    assert await publisher.preview_addresses() == [None, None]
