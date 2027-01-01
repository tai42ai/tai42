"""The pages a visitor reads: each case's status, heading and line, and the list of a version's files."""

from __future__ import annotations

import re

import pytest
from starlette.responses import Response

from tai42_skeleton.publications.visitor_pages import (
    APP_DID_NOT_START,
    APP_UNAVAILABLE,
    NOTHING_HERE,
    NOTHING_PUBLISHED,
    VisitorCase,
    file_url_path,
    files_page,
    not_served,
    visitor_page,
)

_NOT_SERVED_STATUSES = (405, 413, 416, 501)

_CASES = [
    (NOTHING_HERE, 404, "Nothing here", "There is nothing at this address."),
    (NOTHING_PUBLISHED, 404, "Nothing published yet", "This address is reserved. Nothing has been published to it."),
    (
        APP_DID_NOT_START,
        502,
        "The app did not start",
        "This app did not start, or did not answer in time. Its owner can read why on its page.",
    ),
    (APP_UNAVAILABLE, 503, "The app is unavailable", "This app could not be started. Try again later."),
    *(
        (not_served(status), status, "Not served", "This address does not serve that request.")
        for status in _NOT_SERVED_STATUSES
    ),
]


def _text(page: Response) -> str:
    return bytes(page.body).decode()


def _assert_plain_page(page: Response, heading: str, line: str) -> None:
    text = _text(page)
    assert f"<title>{heading}</title>" in text
    assert f"<h1>{heading}</h1>" in text
    assert f"<p>{line}</p>" in text
    assert not re.search(r"<(style|link|script)|style=", text)
    assert page.headers["content-type"] == "text/html; charset=utf-8"
    assert set(page.headers) == {"content-type", "content-length"}


@pytest.mark.parametrize(("case", "status", "heading", "line"), _CASES)
def test_each_case_has_its_status_its_heading_and_its_line(
    case: VisitorCase, status: int, heading: str, line: str
) -> None:
    page = visitor_page(case)
    assert page.status_code == status
    _assert_plain_page(page, heading, line)


def test_every_request_not_served_reads_one_page() -> None:
    assert len({_text(visitor_page(not_served(status))) for status in _NOT_SERVED_STATUSES}) == 1


def test_a_page_carries_the_headers_its_status_asks_for() -> None:
    page = visitor_page(not_served(405), headers={"Allow": "GET, HEAD"})
    assert page.headers["allow"] == "GET, HEAD"
    assert page.headers["content-type"] == "text/html; charset=utf-8"


def test_the_files_page_lists_every_file_as_a_link_sorted_by_path() -> None:
    page = files_page(["notes.txt", "css/site.css", "a.pdf"])
    assert page.status_code == 200
    _assert_plain_page(page, "Files", "3 files are published at this address.")
    assert re.findall(r'<li><a href="([^"]*)">([^<]*)</a></li>', _text(page)) == [
        ("/a.pdf", "a.pdf"),
        ("/css/site.css", "css/site.css"),
        ("/notes.txt", "notes.txt"),
    ]


def test_a_file_s_name_is_escaped_in_its_text_and_encoded_in_its_link() -> None:
    text = _text(files_page(["<img src=x>&\"'.html", "b.txt"]))
    assert "<img" not in text
    assert '<a href="/%3Cimg%20src%3Dx%3E%26%22%27.html">&lt;img src=x&gt;&amp;&quot;&#x27;.html</a>' in text


@pytest.mark.parametrize(
    ("path", "url_path"),
    [
        ("report.pdf", "/report.pdf"),
        ("my report #1?.pdf", "/my%20report%20%231%3F.pdf"),
        ("50%/é.txt", "/50%25/%C3%A9.txt"),
    ],
)
def test_a_file_s_url_path_encodes_each_segment_and_keeps_the_slashes(path: str, url_path: str) -> None:
    assert file_url_path(path) == url_path
