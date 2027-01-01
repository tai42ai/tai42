"""A files publication published from a session's work: the folder or the file served at the publication's address and
at the version's preview address, as the files door answers a visitor: each file's own type, the version's tag and its
``304``, a range of bytes, a folder's redirect, one file's address, the page that lists the files, and the plain page
of every request nothing answers. A version is a copy of the session's folder; the workspace itself and its inbox are
no source, and a refused publish leaves no publication.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest

from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.publications import (
    NOTHING_HERE,
    NOTHING_PUBLISHED,
    PUBLISHING_PATH,
    WORKSPACE_NOT_PUBLISHED,
    assert_page,
    create_publication,
    files_page,
    not_served,
    publication_name,
    publication_path,
    publish,
    put_folder,
    visit,
)
from tai42_e2e.session_log import turn_tool_call
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import calling_session, close, opened, person, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import act_on_team_thing, out_of_reach

pytestmark = pytest.mark.needs("kind:publishing", "kind:versioning", "kind:storage", "setting:agent-kind:e2e-fake-kind")

#: The folder of the workspace each case publishes.
FOLDER = "work/site"

#: A website: a page at its root, one in a folder, and a folder with no page of its own.
WEBSITE = {
    "index.html": b"<h1>Home</h1>",
    "docs/index.html": b"<h1>Docs</h1>",
    "assets/site.css": b"h1 { color: teal }",
    "assets/data.unknowntype": b"0123456789",
}


async def _session_with(api: ApiClient, uniq: Callable[[str], str], files: Mapping[str, bytes]) -> str:
    """A session holding ``files`` in ``FOLDER``; its id."""
    session_id = await opened(api, await template(api, uniq))
    await put_folder(api, session_id, FOLDER, files)
    return session_id


async def _published_folder(
    stack: TaiStack, uniq: Callable[[str], str], files: Mapping[str, bytes], *, path: str = FOLDER
) -> dict[str, Any]:
    """The version a person's session with ``files`` in ``FOLDER`` publishes from ``path``, the session closed after."""
    api = person(stack, uniq)
    session_id = await _session_with(api, uniq, files)
    version = await publish(api, publication_name(uniq), session=session_id, path=path, kind="files")
    await close(api, session_id)
    return version


def _tag(version: dict[str, Any]) -> str:
    """The ``ETag`` of every file of ``version``."""
    return f'"{version["body"]["store"]}.{version["body"]["preview"]}"'


def _assert_file(answer: httpx.Response, version: dict[str, Any], content: bytes, content_type: str) -> None:
    """``answer`` is the whole file ``content`` of ``version``, as its publisher stored it."""
    assert (answer.status_code, answer.content) == (200, content)
    assert answer.headers["content-type"] == content_type
    assert answer.headers["content-length"] == str(len(content))
    assert answer.headers["etag"] == _tag(version)
    assert answer.headers["cache-control"] == "no-cache"
    assert answer.headers["accept-ranges"] == "bytes"
    assert "set-cookie" not in answer.headers


async def test_a_session_s_folder_is_served_at_the_address_and_at_the_preview_with_each_file_s_type(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await _session_with(api, uniq, WEBSITE)
    session = await api.get(f"/api/sessions/{session_id}")
    name = publication_name(uniq)

    version = await publish(api, name, session=session_id, path=FOLDER, kind="files")
    assert (version["version"], version["is_live"], version["preview_answers"]) == (1, True, True)
    assert version["body"]["files"] == {"count": len(WEBSITE), "bytes": sum(map(len, WEBSITE.values()))}
    assert version["body"]["source"] == {
        "kind": "session",
        "session": session_id,
        "agent": session["agent"],
        "agent_version": session["agent_version"],
        "path": FOLDER,
    }
    domain = (await api.get(PUBLISHING_PATH))["domain"]
    assert urlsplit(version["address"]).hostname == f"{name}.{domain}"

    for address in (version["address"], version["preview_address"]):
        for path, file, content_type in (
            ("/", "index.html", "text/html"),
            ("/index.html", "index.html", "text/html"),
            ("/assets/site.css", "assets/site.css", "text/css"),
            ("/assets/data.unknowntype", "assets/data.unknowntype", "application/octet-stream"),
        ):
            _assert_file(await visit(sessions_stack, f"{address}{path}"), version, WEBSITE[file], content_type)
    await close(api, session_id)


async def test_a_version_is_a_copy_and_the_next_one_changes_what_the_address_serves_and_its_tag(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await _session_with(api, uniq, {"index.html": b"first"})
    name = publication_name(uniq)
    first = await publish(api, name, session=session_id, path=FOLDER, kind="files")
    held = {"If-None-Match": _tag(first)}

    await put_folder(api, session_id, FOLDER, {"index.html": b"second"})
    _assert_file(await visit(sessions_stack, first["address"]), first, b"first", "text/html")
    for tags in (_tag(first), f'"another", W/{_tag(first)}'):
        unchanged = await visit(sessions_stack, first["address"], headers={"If-None-Match": tags})
        assert (unchanged.status_code, unchanged.content) == (304, b"")
        assert unchanged.headers["etag"] == _tag(first)

    second = await publish(api, name, session=session_id, path=FOLDER)
    assert (second["version"], second["address"]) == (2, first["address"])
    assert _tag(second) != _tag(first)
    _assert_file(await visit(sessions_stack, second["address"], headers=held), second, b"second", "text/html")
    _assert_file(await visit(sessions_stack, first["preview_address"]), first, b"first", "text/html")
    await close(api, session_id)


async def test_a_range_is_answered_with_its_part_and_one_the_door_does_not_take_with_the_whole_file(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    version = await _published_folder(sessions_stack, uniq, WEBSITE)
    url = f"{version['address']}/assets/data.unknowntype"

    for headers, part, content_range in (
        ({"Range": "bytes=2-5"}, b"2345", "bytes 2-5/10"),
        ({"Range": "bytes=7-"}, b"789", "bytes 7-9/10"),
        ({"Range": "bytes=-3"}, b"789", "bytes 7-9/10"),
        ({"Range": "bytes=2-5", "If-Range": _tag(version)}, b"2345", "bytes 2-5/10"),
    ):
        answer = await visit(sessions_stack, url, headers=headers)
        assert (answer.status_code, answer.content) == (206, part), headers
        assert answer.headers["content-range"] == content_range
        assert answer.headers["content-length"] == str(len(part))

    for headers in ({"Range": "bytes=0-1,4-5"}, {"Range": "bytes=2-5", "If-Range": '"another"'}):
        whole = await visit(sessions_stack, url, headers=headers)
        _assert_file(whole, version, b"0123456789", "application/octet-stream")

    beyond = await visit(sessions_stack, url, headers={"Range": "bytes=10-"})
    assert_page(beyond, not_served(416))
    assert beyond.headers["content-range"] == "bytes */10"


async def test_a_folder_with_a_page_is_reached_with_its_slash_and_every_other_path_is_nothing(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    version = await _published_folder(sessions_stack, uniq, WEBSITE)
    address = version["address"]

    for path, location in (("/docs", "/docs/"), ("/docs?page=2", "/docs/?page=2")):
        redirect = await visit(sessions_stack, f"{address}{path}")
        assert (redirect.status_code, redirect.headers["location"]) == (301, location)
    _assert_file(await visit(sessions_stack, f"{address}/docs/"), version, WEBSITE["docs/index.html"], "text/html")

    # The dot segments are percent-encoded, since a client resolves bare ones before it sends the path.
    for path in ("/missing.html", "/assets", "/assets/", "/docs//index.html", "/assets/%2E%2E/index.html"):
        missing = await visit(sessions_stack, f"{address}{path}")
        assert_page(missing, NOTHING_HERE)
        assert missing.headers["content-type"].startswith("text/html")
        assert "set-cookie" not in missing.headers


async def test_a_head_answers_the_headers_alone_and_another_method_is_not_served(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    version = await _published_folder(sessions_stack, uniq, WEBSITE)

    head = await visit(sessions_stack, version["address"], method="HEAD")
    assert (head.status_code, head.content) == (200, b"")
    assert head.headers["content-type"] == "text/html"
    assert head.headers["content-length"] == str(len(WEBSITE["index.html"]))
    assert head.headers["etag"] == _tag(version)

    posted = await visit(sessions_stack, version["address"], method="POST", json={})
    assert_page(posted, not_served(405))
    assert posted.headers["allow"] == "GET, HEAD"


async def test_one_file_of_a_session_is_reached_at_the_bare_address_and_served_at_its_name(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    files = {"notes/read me.txt": b"notes", "notes/left out.txt": b"not published"}
    version = await _published_folder(sessions_stack, uniq, files, path=f"{FOLDER}/notes/read me.txt")
    assert version["body"]["files"] == {"count": 1, "bytes": len(b"notes")}

    redirect = await visit(sessions_stack, version["address"])
    assert (redirect.status_code, redirect.content) == (302, b"")
    assert redirect.headers["location"] == "/read%20me.txt"
    served = await visit(sessions_stack, f"{version['address']}{redirect.headers['location']}")
    _assert_file(served, version, b"notes", "text/plain")
    assert_page(await visit(sessions_stack, f"{version['address']}/left%20out.txt"), NOTHING_HERE)


async def test_files_with_no_page_at_their_root_are_listed_there_and_nowhere_below(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    files = {"report.txt": b"report", "a & b.txt": b"both", "more/last.txt": b"last"}
    version = await _published_folder(sessions_stack, uniq, files)

    listing = await visit(sessions_stack, version["address"])
    assert_page(listing, files_page(len(files)))
    links = re.findall(r'<a href="([^"]*)">([^<]*)</a>', listing.text)
    assert links == [
        ("/a%20%26%20b.txt", "a &amp; b.txt"),
        ("/more/last.txt", "more/last.txt"),
        ("/report.txt", "report.txt"),
    ]
    linked = await visit(sessions_stack, f"{version['address']}{links[0][0]}")
    _assert_file(linked, version, b"both", "text/plain")
    assert_page(await visit(sessions_stack, f"{version['address']}/more/"), NOTHING_HERE)


async def test_an_address_with_nothing_to_serve_answers_its_plain_page(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    name = publication_name(uniq)
    address = (await create_publication(api, name, "files"))["address"]
    assert_page(await visit(sessions_stack, address), NOTHING_PUBLISHED)
    assert_page(await visit(sessions_stack, address.replace(name, publication_name(uniq))), NOTHING_HERE)
    assert_page(await visit(sessions_stack, address.replace(name, f"{name}--00000000")), NOTHING_HERE)

    session_id = await _session_with(api, uniq, WEBSITE)
    version = await publish(api, name, session=session_id, path=FOLDER)
    await close(api, session_id)
    root = sessions_stack.api()
    await act_on_team_thing(root, "publications", name, "disable")
    for disabled in (version["address"], version["preview_address"]):
        assert_page(await visit(sessions_stack, disabled), NOTHING_HERE)
    await act_on_team_thing(root, "publications", name, "enable")
    _assert_file(await visit(sessions_stack, address), version, WEBSITE["index.html"], "text/html")


async def test_the_workspace_and_its_inbox_are_refused_as_the_source_of_any_kind(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await _session_with(api, uniq, WEBSITE)
    name = publication_name(uniq)
    for kind in ({"kind": "files"}, {"kind": "app", "start": "true", "port": 8000}):
        for path in ("/", ".", "work/..", ".inbox", ".inbox/sent.txt"):
            body = {"session": session_id, "path": path, **kind}
            refused = await refusal_of(api, "POST", publication_path(name, "/versions"), json=body)
            assert refused == (400, WORKSPACE_NOT_PUBLISHED), body
    assert await refusal_of(api, "GET", publication_path(name)) == (404, out_of_reach("publication", name))
    await close(api, session_id)


async def test_a_source_that_is_not_there_to_take_is_refused_and_makes_no_publication(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await _session_with(api, uniq, WEBSITE)
    name = publication_name(uniq)
    versions = publication_path(name, "/versions")
    source = {"session": session_id, "path": FOLDER}

    one_source = "give one source: a session and a path, a stored file or folder, or uploaded files"
    for sources in ({}, {"session": session_id}, {**source, "stored": "notes.txt"}):
        assert await refusal_of(api, "POST", versions, json={"kind": "files", **sources}) == (400, one_source)
    missing = {**source, "path": "work/missing", "kind": "files"}
    assert await refusal_of(api, "POST", versions, json=missing) == (
        404,
        "nothing at work/missing in the session's workspace",
    )
    other = person(sessions_stack, uniq)
    assert await refusal_of(other, "POST", versions, json={**source, "kind": "files"}) == (
        404,
        out_of_reach("session", session_id),
    )
    status, text = await refusal_of(api, "POST", versions, json=source)
    assert (status, text.partition(":")[0]) == (400, "name the kind")

    await close(api, session_id)
    await state(api, session_id, "closed")
    assert await refusal_of(api, "POST", versions, json={**source, "kind": "files"}) == (409, "the session is closed")
    assert await refusal_of(api, "GET", publication_path(name)) == (404, out_of_reach("publication", name))


async def test_a_session_s_own_turn_publishes_a_folder_of_its_workspace(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await calling_session(api, uniq, ["publish_version"])
    await put_folder(api, session_id, FOLDER, WEBSITE)
    name = publication_name(uniq)

    # The call names no session: the calling one is the source.
    called = await turn_tool_call(api, session_id, "publish_version", name=name, path=FOLDER, kind="files")
    assert called["ok"] is True, called
    [version] = await api.get(publication_path(name, "/versions"))
    assert version["body"]["source"]["session"] == session_id
    address = (await api.get(publication_path(name)))["address"]
    _assert_file(await visit(sessions_stack, address), version, WEBSITE["index.html"], "text/html")
    await close(api, session_id)
