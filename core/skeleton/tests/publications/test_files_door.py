"""The files of a version at a published host: the paths, the root, the redirects, the headers and the ranges."""

from __future__ import annotations

from urllib.parse import unquote

import pytest
from starlette.requests import Request
from starlette.responses import Response
from tai42_contract.publications import PublicationVersionBody

from tai42_skeleton.publications.files_door import serve_files
from tai42_skeleton.publications.places import version_file_key, version_place
from tai42_skeleton.template.errors import NoStorageProviderError

from .._fakes.app_storage import install_app_storage
from .._fakes.memory_storage import InMemoryBytesStorage

_LIVE = PublicationVersionBody(kind="files", store="s1", preview="abcd1234")
_OLDER = PublicationVersionBody(kind="files", store="s1", preview="wxyz9876")
_TAG = '"s1.abcd1234"'
_SITE = {
    "index.html": b"<h1>home</h1>",
    "css/site.css": b"body{}",
    "docs/index.html": b"<h1>docs</h1>",
    "data.bin": b"0123456789",
}


class _Host:
    """A published host of the kind ``files`` over an in-memory storage."""

    def __init__(self, storage: InMemoryBytesStorage) -> None:
        self.storage = storage

    def publish(self, files: dict[str, bytes], body: PublicationVersionBody = _LIVE) -> None:
        assert body.preview is not None
        for path, data in files.items():
            self.storage.put(version_file_key(body.store, body.preview, path), data, "text/x-stored")

    async def ask(
        self,
        target: str,
        *,
        method: str = "GET",
        body: PublicationVersionBody = _LIVE,
        root_path: str = "",
        headers: dict[str, str] | None = None,
    ) -> Response:
        """The answer to a request for ``target``, a path as sent with its query string."""
        self.storage.calls.clear()
        path, _, query = target.partition("?")
        scope = {
            "type": "http",
            "method": method,
            "path": unquote(path),
            "raw_path": path.encode("ascii"),
            "root_path": root_path,
            "query_string": query.encode("ascii"),
            "headers": [(name.lower().encode(), value.encode()) for name, value in (headers or {}).items()],
        }
        return await serve_files(Request(scope), body)


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> _Host:
    storage = InMemoryBytesStorage()
    install_app_storage(monkeypatch, storage)
    return _Host(storage)


@pytest.fixture
def site(host: _Host) -> _Host:
    host.publish(_SITE)
    return host


def _assert_page(answer: Response, status: int, heading: str) -> None:
    assert answer.status_code == status
    assert f"<h1>{heading}</h1>" in bytes(answer.body).decode()
    assert not {"etag", "accept-ranges", "cache-control", "set-cookie"} & set(answer.headers)


@pytest.mark.parametrize(
    ("target", "path"),
    [
        ("/", "index.html"),
        ("/index.html", "index.html"),
        ("/css/site.css", "css/site.css"),
        ("/css%2Fsite.css", "css/site.css"),
        ("/docs/", "docs/index.html"),
        ("/data.bin?v=2", "data.bin"),
    ],
)
async def test_a_path_serves_its_file_and_a_folder_its_index_in_one_storage_read(
    site: _Host, target: str, path: str
) -> None:
    answer = await site.ask(target)
    assert (answer.status_code, answer.body) == (200, _SITE[path])
    assert site.storage.calls == [("load_bytes", version_file_key("s1", "abcd1234", path))]


async def test_a_file_name_is_percent_decoded(host: _Host) -> None:
    host.publish({"my #1 é.txt": b"one", "other.txt": b"two"})
    assert (await host.ask("/my%20%231%20%C3%A9.txt")).body == b"one"


async def test_a_mounted_platform_s_prefix_is_no_part_of_the_path(site: _Host) -> None:
    assert (await site.ask("/tai/css/site.css", root_path="/tai")).body == _SITE["css/site.css"]


@pytest.mark.parametrize(
    "target",
    [
        "/absent.html",
        "/css",
        "/css/",
        "/index.html/",
        "/docs//index.html",
        "//docs",
        "///[docs",
        "/docs//",
        "/css/../index.html",
        "/%2e%2e/abcd1234/index.html",
        "/..",
        "/a%00b",
        "/a%5Cb",
    ],
)
@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_a_path_with_no_file_and_no_folder_is_the_page(site: _Host, target: str, method: str) -> None:
    _assert_page(await site.ask(target, method=method), 404, "Nothing here")


async def test_a_key_the_store_refuses_is_the_page(site: _Host, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(path: str) -> bytes:
        raise ValueError(f"{path} is too long")

    monkeypatch.setattr(site.storage, "load_bytes", refuse)
    monkeypatch.setattr(site.storage, "stat", refuse)
    _assert_page(await site.ask("/long"), 404, "Nothing here")


async def test_a_failing_store_is_no_missing_file(site: _Host, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(path: str) -> bytes:
        raise ConnectionError("the store is down")

    monkeypatch.setattr(site.storage, "load_bytes", fail)
    with pytest.raises(ConnectionError):
        await site.ask("/index.html")


async def test_no_storage_provider_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    install_app_storage(monkeypatch, None)
    with pytest.raises(NoStorageProviderError):
        await _Host(InMemoryBytesStorage()).ask("/")


@pytest.mark.parametrize(
    ("target", "location"),
    [("/docs", "/docs/"), ("/docs?a=1&b=%20", "/docs/?a=1&b=%20"), ("/my%20docs", "/my%20docs/")],
)
async def test_a_folder_without_its_slash_redirects_to_it(site: _Host, target: str, location: str) -> None:
    site.publish({"my docs/index.html": b"mine"})
    answer = await site.ask(target)
    assert (answer.status_code, answer.headers["location"], answer.body) == (301, location, b"")
    assert set(answer.headers) == {"location", "content-length"}


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize(("query", "kept"), [("", ""), ("?a=1", "?a=1")])
async def test_the_root_of_one_file_redirects_to_it(host: _Host, method: str, query: str, kept: str) -> None:
    host.publish({"notes/my #1.pdf": b"%PDF"})
    answer = await host.ask(f"/{query}", method=method, headers={"If-None-Match": _TAG})
    location = answer.headers["location"]
    assert (answer.status_code, location, answer.body) == (302, f"/notes/my%20%231.pdf{kept}", b"")
    assert set(answer.headers) == {"location", "content-length"}
    assert [call for call in host.storage.calls if call[0] == "list"] == [("list", version_place("s1", "abcd1234"))]
    served = await host.ask(location)
    assert (served.status_code, served.body) == (200, b"%PDF")


async def test_one_file_that_is_the_index_is_served_at_the_root(host: _Host) -> None:
    host.publish({"index.html": b"only"})
    answer = await host.ask("/")
    assert (answer.status_code, answer.body) == (200, b"only")


async def test_the_root_of_several_files_with_no_index_lists_them(host: _Host) -> None:
    host.publish({"b.txt": b"b", "a/<i>.txt": b"i", "a.txt": b"a"})
    host.publish({"older.txt": b"o"}, _OLDER)
    answer = await host.ask("/", headers={"If-None-Match": _TAG})
    _assert_page(answer, 200, "Files")
    text = bytes(answer.body).decode()
    links = [
        '<a href="/a.txt">a.txt</a>',
        '<a href="/a/%3Ci%3E.txt">a/&lt;i&gt;.txt</a>',
        '<a href="/b.txt">b.txt</a>',
    ]
    assert text.count("<a ") == 3
    positions = [text.index(link) for link in links]
    assert positions == sorted(positions)
    assert host.storage.calls[-1] == ("list", version_place("s1", "abcd1234"))


async def test_no_path_but_the_root_is_listed(host: _Host) -> None:
    host.publish({"a/one.txt": b"1", "a/two.txt": b"2"})
    for target in ("/a", "/a/", "/absent"):
        _assert_page(await host.ask(target), 404, "Nothing here")
        assert not [call for call in host.storage.calls if call[0] == "list"]


async def test_the_root_of_a_version_whose_place_is_empty_is_the_page(host: _Host) -> None:
    _assert_page(await host.ask("/"), 404, "Nothing here")


@pytest.mark.parametrize(
    ("path", "content_type"),
    [("a.html", "text/html"), ("a.css", "text/css"), ("a.png", "image/png"), ("LICENSE", "application/octet-stream")],
)
@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_a_file_s_headers(host: _Host, path: str, content_type: str, method: str) -> None:
    host.publish({path: b"12345"})
    answer = await host.ask(f"/{path}", method=method)
    assert dict(answer.headers) == {
        "content-type": content_type,
        "content-length": "5",
        "etag": _TAG,
        "cache-control": "no-cache",
        "accept-ranges": "bytes",
    }
    assert answer.body == (b"12345" if method == "GET" else b"")


async def test_a_head_reads_no_content(site: _Host) -> None:
    await site.ask("/data.bin", method="HEAD", headers={"Range": "bytes=0-1"})
    assert site.storage.calls == [("stat", version_file_key("s1", "abcd1234", "data.bin"))]


async def test_each_version_has_its_own_files_and_tag(site: _Host) -> None:
    site.publish({"index.html": b"old"}, _OLDER)
    answer = await site.ask("/", body=_OLDER)
    assert (answer.body, answer.headers["etag"]) == (b"old", '"s1.wxyz9876"')


@pytest.mark.parametrize("held", [_TAG, f"W/{_TAG}", f'"other", {_TAG}'])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_a_held_tag_answers_304_and_reads_no_content(site: _Host, held: str, method: str) -> None:
    answer = await site.ask("/data.bin", method=method, headers={"If-None-Match": held, "Range": "bytes=0-1"})
    assert (answer.status_code, answer.body, answer.headers["etag"]) == (304, b"", _TAG)
    assert site.storage.calls == [("stat", version_file_key("s1", "abcd1234", "data.bin"))]


async def test_another_tag_answers_the_file(site: _Host) -> None:
    answer = await site.ask("/data.bin", headers={"If-None-Match": '"s1.wxyz9876"'})
    assert (answer.status_code, answer.body) == (200, _SITE["data.bin"])


async def test_a_held_tag_changes_no_page_and_no_redirect(site: _Host) -> None:
    _assert_page(await site.ask("/absent", headers={"If-None-Match": _TAG}), 404, "Nothing here")
    assert (await site.ask("/docs", headers={"If-None-Match": _TAG})).status_code == 301


@pytest.mark.parametrize(
    ("asked", "first", "last"),
    [
        ("bytes=2-4", 2, 4),
        ("bytes=0-0", 0, 0),
        ("bytes=7-", 7, 9),
        ("bytes=7-99", 7, 9),
        ("bytes=-3", 7, 9),
        ("bytes=-99", 0, 9),
        ("Bytes=2-4", 2, 4),
    ],
)
async def test_one_range_answers_that_part_alone(site: _Host, asked: str, first: int, last: int) -> None:
    answer = await site.ask("/data.bin", headers={"Range": asked, "If-Range": _TAG})
    length = last - first + 1
    assert (answer.status_code, answer.body) == (206, _SITE["data.bin"][first : last + 1])
    assert answer.headers["content-range"] == f"bytes {first}-{last}/10"
    assert answer.headers["content-length"] == str(length)
    assert (answer.headers["etag"], answer.headers["accept-ranges"]) == (_TAG, "bytes")
    key = version_file_key("s1", "abcd1234", "data.bin")
    assert site.storage.calls == [("stat", key), ("load_range", key, first, length)]


@pytest.mark.parametrize("asked", ["bytes=10-", "bytes=10-12", "bytes=-0"])
async def test_a_range_with_no_byte_of_the_file_is_the_page(site: _Host, asked: str) -> None:
    answer = await site.ask("/data.bin", headers={"Range": asked})
    _assert_page(answer, 416, "Not served")
    assert answer.headers["content-range"] == "bytes */10"


async def test_an_empty_file_has_no_range(host: _Host) -> None:
    host.publish({"empty.txt": b""})
    assert (await host.ask("/empty.txt")).status_code == 200
    answer = await host.ask("/empty.txt", headers={"Range": "bytes=0-"})
    assert (answer.status_code, answer.headers["content-range"]) == (416, "bytes */0")


@pytest.mark.parametrize(
    "headers",
    [
        {"Range": "bytes=0-1,3-4"},
        {"Range": "bytes=-"},
        {"Range": "bytes=4-2"},
        {"Range": "bytes=a-b"},
        {"Range": f"bytes=0-{'9' * 5000}"},
        {"Range": "lines=0-1"},
        {"Range": "bytes=0-1", "If-Range": '"s1.wxyz9876"'},
        {"Range": "bytes=0-1", "If-Range": f"W/{_TAG}"},
        {"Range": "bytes=0-1", "If-Range": "Wed, 21 Oct 2026 07:28:00 GMT"},
    ],
    ids=["several", "no-end", "reversed", "no-digits", "endless-digits", "unit", "other-tag", "weak-tag", "date"],
)
async def test_a_range_the_door_does_not_read_answers_the_whole_file(site: _Host, headers: dict[str, str]) -> None:
    answer = await site.ask("/data.bin", headers=headers)
    assert (answer.status_code, answer.body) == (200, _SITE["data.bin"])
    assert "content-range" not in answer.headers


async def test_a_range_of_a_missing_file_is_the_page(site: _Host) -> None:
    _assert_page(await site.ask("/absent", headers={"Range": "bytes=0-1"}), 404, "Nothing here")


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "OPTIONS"])
async def test_another_method_is_not_served(site: _Host, method: str) -> None:
    answer = await site.ask("/index.html", method=method)
    _assert_page(answer, 405, "Not served")
    assert answer.headers["allow"] == "GET, HEAD"
    assert site.storage.calls == []


async def test_a_version_with_no_content_is_refused(host: _Host) -> None:
    with pytest.raises(ValueError, match="no content"):
        await host.ask("/", body=PublicationVersionBody(kind="files", store="s1"))
