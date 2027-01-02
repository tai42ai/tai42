"""A version is copied whole from its one source; a source or a size that is refused writes nothing."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.publications import (
    PublicationVersionBody,
    PublishedFiles,
    SessionSource,
    StoredSource,
    UploadSource,
)
from tai42_contract.sandbox.models import PreparedEnvironment

from tai42_skeleton.interactions.asker_context import session_asker
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError, PayloadTooLargeError
from tai42_skeleton.operations.publications.publish import PublishOptions, publish_upload, publish_version
from tai42_skeleton.publications import kinds, sources
from tai42_skeleton.publications.places import app_archive_key, version_file_key
from tai42_skeleton.publications.sources import UploadedFile
from tai42_skeleton.publications.store import publication_store

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.calling_session import CallingTurn
from .._fakes.publications_pg import FakePublicationsPg
from ._pages import PagesKind
from ._publishing_world import AGENT, SESSION, PublishingWorld, session_record, stand_publishing_world

pytestmark = pytest.mark.usefixtures("process_app_bound", "publications_pg")

_ONE_SOURCE = "give one source: a session and a path, a stored file or folder, or uploaded files"
_NO_WORKSPACE = "a session's workspace is not published: pick a folder or a file of your work in it"
_SITE = {"index.html": b"<p>hi</p>", "img/a.png": b"\x89PNG"}


@pytest.fixture(autouse=True)
def world(monkeypatch: pytest.MonkeyPatch) -> PublishingWorld:
    return stand_publishing_world(monkeypatch)


@pytest.fixture(autouse=True)
def alice() -> Iterator[None]:
    with bound_caller_identity("alice"):
        yield


@pytest.fixture
def pages() -> Iterator[None]:
    kinds.register_page_kind(PagesKind())
    yield
    kinds.reset_page_kind_registry()


def _files_of(world: PublishingWorld, body: PublicationVersionBody) -> dict[str, bytes]:
    """The storage's objects under the version's own place, by their paths below it."""
    assert body.preview is not None
    place = version_file_key(body.store, body.preview, "")
    return {key.removeprefix(place): data for key, data in world.storage.items.items() if key.startswith(place)}


def _upload(path: str, data: bytes = b"x") -> UploadedFile:
    async def read() -> bytes:
        return data

    return UploadedFile(path, len(data), read)


async def _publish_app(name: str = "tool", **given: Any) -> PublicationVersionBody:
    made = await publish_version(name, session=SESSION, path="site", **{"kind": "app", **given})
    return made.body


async def _refused(
    refusal: type[Exception], text: str, world: PublishingWorld, pg: FakePublicationsPg, **given: Any
) -> None:
    """A publish of ``notes`` is refused with ``text``, nothing written."""
    objects = dict(world.storage.items)
    with pytest.raises(refusal) as raised:
        await publish_version("notes", **{"kind": "files", **given})
    assert str(raised.value) == text
    assert (world.storage.items, pg.documents) == (objects, [])


async def test_a_session_s_folder_is_copied_at_its_paths_below_the_folder(world: PublishingWorld) -> None:
    world.put_folder("work/site", _SITE)

    made = await publish_version("notes", session=SESSION, path="work/site", kind="files")

    assert (made.version, made.is_live, made.address) == (1, True, "https://notes.pages.example.net")
    assert _files_of(world, made.body) == _SITE
    assert made.body.files == PublishedFiles(count=2, bytes=13)
    assert made.body.source == SessionSource(session=SESSION, agent=AGENT[0], agent_version=AGENT[1], path="work/site")
    assert made.body.environment is None


async def test_one_file_of_a_session_stands_at_its_name(world: PublishingWorld) -> None:
    world.put_file("work/report.pdf", b"pdf")

    made = await publish_version("notes", session=SESSION, path="/workspace/work/report.pdf", kind="files")

    assert _files_of(world, made.body) == {"report.pdf": b"pdf"}


async def test_a_link_in_a_folder_is_published_as_the_file_it_leads_to(world: PublishingWorld) -> None:
    world.put_folder("site", _SITE, {"home.html": "index.html"})

    made = await publish_version("notes", session=SESSION, path="site", kind="files")

    assert _files_of(world, made.body) == {**_SITE, "home.html": _SITE["index.html"]}


@pytest.mark.parametrize("target", ["/etc/hosts", "../other.txt", "a-link"])
async def test_a_link_that_leads_to_no_file_of_the_folder_is_refused(
    world: PublishingWorld, publications_pg: FakePublicationsPg, target: str
) -> None:
    world.put_folder("site", _SITE, {"a-link": target})
    text = "a-link is not a file, nor a link to a file of the folder"
    await _refused(BadRequestError, text, world, publications_pg, session=SESSION, path="site")


async def test_the_calling_session_is_the_source_where_none_is_named(world: PublishingWorld) -> None:
    world.put_folder("site", _SITE)
    with session_asker(CallingTurn(SESSION)):
        made = await publish_version("notes", path="site", kind="files")
    assert isinstance(made.body.source, SessionSource)
    assert made.body.source.session == SESSION


@pytest.mark.parametrize("state", ["closing", "closed"])
async def test_a_closed_session_is_refused(
    world: PublishingWorld, publications_pg: FakePublicationsPg, state: str
) -> None:
    world.put_folder("site", _SITE)
    world.session = session_record(state=state)
    await _refused(ConflictError, "the session is closed", world, publications_pg, session=SESSION, path="site")


async def test_a_path_with_nothing_at_it_is_refused(
    world: PublishingWorld, publications_pg: FakePublicationsPg
) -> None:
    text = "nothing at site in the session's workspace"
    await _refused(NotFoundError, text, world, publications_pg, session=SESSION, path="site")


@pytest.mark.parametrize("kind", ["files", "app"])
@pytest.mark.parametrize("path", ["", ".", "/", "/workspace", "site/..", ".inbox", ".inbox/a.txt", "site/../.inbox"])
async def test_the_workspace_itself_and_its_inbox_are_refused(
    world: PublishingWorld, publications_pg: FakePublicationsPg, kind: str, path: str
) -> None:
    given = {"kind": kind, "session": SESSION, "path": path}
    if kind == "app":
        given |= {"start": "run", "port": 8000}
    await _refused(BadRequestError, _NO_WORKSPACE, world, publications_pg, **given)


async def test_a_stored_file_the_caller_owns_or_is_shared_stands_at_its_name(world: PublishingWorld) -> None:
    world.store_file("mine/a.txt", b"mine")
    world.store_file("theirs/b.txt", b"theirs", "bob", visibility="shared", shared_with=["alice"])

    first = await publish_version("notes", stored="mine/a.txt", kind="files")
    second = await publish_version("notes", stored="theirs/b.txt")

    assert _files_of(world, first.body) == {"a.txt": b"mine"}
    assert _files_of(world, second.body) == {"b.txt": b"theirs"}
    assert second.body.source == StoredSource(stored="theirs/b.txt")
    assert second.version == 2


async def test_a_stored_folder_gives_the_files_the_caller_reads_below_it(world: PublishingWorld) -> None:
    world.store_file("docs/a.txt", b"a")
    world.store_file("docs/deep/b.txt", b"bb")
    world.store_file("docs/hidden.txt", b"no", "bob")
    world.store_file("docs-other/c.txt", b"no")

    made = await publish_version("notes", stored="docs", kind="files")

    assert _files_of(world, made.body) == {"a.txt": b"a", "deep/b.txt": b"bb"}
    assert made.body.files == PublishedFiles(count=2, bytes=3)


@pytest.mark.parametrize("stored", ["theirs/b.txt", "theirs", "nowhere"])
async def test_a_stored_file_out_of_reach_or_a_folder_with_none_is_refused(
    world: PublishingWorld, publications_pg: FakePublicationsPg, stored: str
) -> None:
    world.store_file("theirs/b.txt", b"theirs", "bob")
    await _refused(NotFoundError, f"no stored file at {stored}", world, publications_pg, stored=stored)


async def test_an_upload_of_one_file_and_of_many_is_published_whole(world: PublishingWorld) -> None:
    one = await publish_upload("notes", [_upload("a%22b.txt", b"one")], PublishOptions(kind="files"))
    many = [_upload(f"part-{n % 7}/file-{n}.txt", str(n).encode()) for n in range(1200)]
    all_of_them = await publish_upload("notes", many, PublishOptions())

    assert _files_of(world, one.body) == {'a"b.txt': b"one"}
    assert one.body.source == UploadSource()
    files = _files_of(world, all_of_them.body)
    assert files == {f"part-{n % 7}/file-{n}.txt": str(n).encode() for n in range(1200)}
    assert all_of_them.body.files == PublishedFiles(count=1200, bytes=sum(len(data) for data in files.values()))


@pytest.mark.parametrize(
    ("paths", "text"),
    [
        ([], "upload at least one file"),
        (["a.txt", "a.txt"], "two files are sent at a.txt"),
        (["a/b.txt", "a"], "a is sent as a file and as a folder of files"),
        (["../a.txt"], "'../a.txt' is not the path of a file below a folder"),
        (["/a.txt"], "'/a.txt' is not the path of a file below a folder"),
    ],
)
async def test_an_upload_that_is_no_folder_of_files_is_refused(
    world: PublishingWorld, publications_pg: FakePublicationsPg, paths: Sequence[str], text: str
) -> None:
    with pytest.raises(BadRequestError) as raised:
        await publish_upload("notes", [_upload(path) for path in paths], PublishOptions(kind="files"))
    assert str(raised.value) == text
    assert (world.storage.items, publications_pg.documents) == ({}, [])


@pytest.mark.parametrize(
    "given",
    [
        {},
        {"path": "site"},
        {"session": SESSION},
        {"stored": "docs", "path": "site"},
        {"stored": "docs", "session": SESSION, "path": "site"},
    ],
)
async def test_two_sources_or_none_are_refused(
    world: PublishingWorld, publications_pg: FakePublicationsPg, given: dict[str, str]
) -> None:
    await _refused(BadRequestError, _ONE_SOURCE, world, publications_pg, **given)


async def test_content_over_the_person_s_limit_is_refused_from_every_source(
    world: PublishingWorld, publications_pg: FakePublicationsPg
) -> None:
    world.limit(max_publication_version_bytes=12)
    world.put_folder("site", _SITE)
    for path, data in _SITE.items():
        world.store_file(f"docs/{path}", data)
    text = "the files are 13 bytes; a version may be at most 12"

    await _refused(PayloadTooLargeError, text, world, publications_pg, session=SESSION, path="site")
    await _refused(PayloadTooLargeError, text, world, publications_pg, stored="docs")
    assert not [call for call in world.storage.calls if call[0] == "load_bytes"]

    async def unread() -> bytes:
        raise AssertionError("a refused upload is not read")

    with pytest.raises(PayloadTooLargeError, match=text):
        await publish_upload("notes", [UploadedFile("a.txt", 13, unread)], PublishOptions(kind="files"))
    assert publications_pg.documents == []


async def test_an_app_s_archive_is_held_to_the_person_s_limit_though_its_files_are_under_it(
    world: PublishingWorld, publications_pg: FakePublicationsPg
) -> None:
    size = len(world.put_folder("site", _SITE))
    app = {"kind": "app", "start": "run", "port": 8000}
    world.limit(max_publication_version_bytes=size - 1)
    text = f"the files are {size} bytes; a version may be at most {size - 1}"
    await _refused(PayloadTooLargeError, text, world, publications_pg, session=SESSION, path="site", **app)

    world.limit(max_publication_version_bytes=size)
    assert (await _publish_app(start="run", port=8000)).files == PublishedFiles(count=2, bytes=13)


async def test_an_app_over_the_sandbox_s_transfer_bound_is_refused(
    world: PublishingWorld, publications_pg: FakePublicationsPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    tar = world.put_folder("site", _SITE)
    bound = len(tar) - 1
    monkeypatch.setattr(sources, "sandbox_settings", lambda: SimpleNamespace(put_file_max_bytes=bound))
    text = f"the folder is {len(tar)} bytes; an app may be at most TAI_SANDBOX_PUT_FILE_MAX_BYTES, {bound}"
    app = {"kind": "app", "start": "run", "port": 8000}
    await _refused(PayloadTooLargeError, text, world, publications_pg, session=SESSION, path="site", **app)


async def test_an_app_is_its_folder_s_tar_with_the_session_s_environment(world: PublishingWorld) -> None:
    tar = world.put_folder("site", _SITE)

    body = await _publish_app(start="run", port=8000)

    assert body.preview is not None
    assert world.storage.items == {app_archive_key(body.store, body.preview): tar}
    assert body.files == PublishedFiles(count=2, bytes=13)
    assert body.environment == PreparedEnvironment(image="neutral:1", home_path="/home/neutral")
    assert world.templates_read == [AGENT]


async def test_an_app_is_published_from_a_session_s_folder_alone(
    world: PublishingWorld, publications_pg: FakePublicationsPg
) -> None:
    world.put_file("run.py", b"x")
    world.store_file("docs/a.txt", b"a")
    app = {"kind": "app", "start": "run", "port": 8000}
    one_file = "an app is published from a folder: put the app in a folder and publish that"

    await _refused(BadRequestError, one_file, world, publications_pg, session=SESSION, path="run.py", **app)
    from_session = "an app is published from a session"
    await _refused(BadRequestError, from_session, world, publications_pg, stored="docs", **app)
    with pytest.raises(BadRequestError, match=f"^{from_session}$"):
        await publish_upload("notes", [_upload("a.txt")], PublishOptions(kind="app", start="run", port=8000))


async def test_an_app_republished_takes_what_is_given_and_carries_the_rest_from_the_live_version(
    world: PublishingWorld,
) -> None:
    world.put_folder("site", _SITE)
    first = await _publish_app(start="run", port=8000)
    carried = await _publish_app(kind=None)
    new_port = await _publish_app(kind=None, port=9000)
    both = await _publish_app(kind=None, start="serve", port=9001)

    ways = [(body.start, body.port) for body in (first, carried, new_port, both)]
    assert ways == [("run", 8000), ("run", 8000), ("run", 9000), ("serve", 9001)]
    assert len({body.preview for body in (first, carried, new_port, both)}) == 4
    assert len({body.store for body in (first, carried, new_port, both)}) == 1


@pytest.mark.parametrize("given", [{}, {"start": "run"}, {"port": 8000}])
async def test_an_app_with_no_start_or_no_port_is_refused(
    world: PublishingWorld, publications_pg: FakePublicationsPg, given: dict[str, Any]
) -> None:
    text = "an app needs a start command and a port"
    source = {"session": SESSION, "path": "site", "kind": "app"}
    await _refused(BadRequestError, text, world, publications_pg, **source, **given)


async def test_the_kind_is_the_publication_s_own_and_named_where_it_is_made(
    world: PublishingWorld, publications_pg: FakePublicationsPg, pages: None
) -> None:
    source: dict[str, Any] = {"session": SESSION, "path": "site"}
    world.put_folder("site", _SITE)
    kinds_there = "files, app, pages"
    await _refused(BadRequestError, f"name the kind: {kinds_there}", world, publications_pg, **source, kind=None)
    unknown = f"no such kind: other; the kinds are {kinds_there}"
    await _refused(BadRequestError, unknown, world, publications_pg, **source, kind="other")
    no_files = "a pages publication takes no files; its content is its target"
    await _refused(BadRequestError, no_files, world, publications_pg, **source, kind="pages")
    await _refused(BadRequestError, "a files publication has no app", world, publications_pg, **source, start="run")

    await publish_version("notes", **source, kind="files")
    with pytest.raises(ConflictError, match=r"^notes is a files publication$"):
        await publish_version("notes", **source, kind="app")


async def test_another_owner_s_name_is_taken(world: PublishingWorld) -> None:
    world.put_folder("site", _SITE)
    await publish_version("notes", session=SESSION, path="site", kind="files")
    taken = r"^a publication named notes exists$"
    with bound_caller_identity("bob"), pytest.raises(ConflictError, match=taken) as refused:
        await publish_upload("notes", [_upload("a.txt")], PublishOptions(kind="files"))
    assert refused.value.extra == {"field": "name"}


async def test_a_first_publish_whose_files_do_not_land_leaves_no_publication(
    world: PublishingWorld, publications_pg: FakePublicationsPg
) -> None:
    world.put_folder("site", _SITE)
    world.storage.room = 1
    with pytest.raises(ConnectionError):
        await publish_version("notes", session=SESSION, path="site", kind="files")
    assert (publications_pg.documents, world.storage.items) == ([], {})


async def test_a_later_publish_whose_files_do_not_land_leaves_the_versions_as_they_were(world: PublishingWorld) -> None:
    world.put_folder("site", _SITE)
    first = await publish_version("notes", session=SESSION, path="site", kind="files")
    world.storage.room = 3
    with pytest.raises(ConnectionError):
        await publish_version("notes", session=SESSION, path="site")
    assert len(await publication_store().versions("notes")) == 1
    assert _files_of(world, first.body) == _SITE
    assert len(world.storage.items) == 2
