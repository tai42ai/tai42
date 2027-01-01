"""The plain HTML pages a visitor of a published host reads: one template, with no style sheet, script or cookie."""

from __future__ import annotations

import html
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from urllib.parse import quote

from starlette.responses import HTMLResponse


@dataclass(frozen=True)
class VisitorCase:
    """Why a visitor gets a page in place of an answer: the page's status, heading and line."""

    status: int
    heading: str
    line: str


NOTHING_HERE = VisitorCase(404, "Nothing here", "There is nothing at this address.")
NOTHING_PUBLISHED = VisitorCase(
    404, "Nothing published yet", "This address is reserved. Nothing has been published to it."
)
APP_DID_NOT_START = VisitorCase(
    502,
    "The app did not start",
    "This app did not start, or did not answer in time. Its owner can read why on its page.",
)
APP_UNAVAILABLE = VisitorCase(503, "The app is unavailable", "This app could not be started. Try again later.")


def not_served(status: int) -> VisitorCase:
    """The case of a request the address does not serve, answered with ``status``."""
    return VisitorCase(status, "Not served", "This address does not serve that request.")


def visitor_page(case: VisitorCase, *, headers: Mapping[str, str] | None = None) -> HTMLResponse:
    """The page of ``case``, with the ``headers`` its status asks for."""
    return HTMLResponse(_page(case.heading, case.line), status_code=case.status, headers=headers)


def files_page(paths: Sequence[str]) -> HTMLResponse:
    """The page listing a version's files as links, sorted; ``paths`` are below the version's place."""
    links = "".join(f"<li>{_file_link(path)}</li>\n" for path in sorted(paths))
    line = f"{len(paths)} files are published at this address."
    return HTMLResponse(_page("Files", line, f"<ul>\n{links}</ul>\n"))


def file_url_path(path: str) -> str:
    """The URL path the file at ``path`` is served at, each segment percent-encoded."""
    return f"/{quote(path)}"


def _file_link(path: str) -> str:
    return f'<a href="{html.escape(file_url_path(path))}">{html.escape(path)}</a>'


def _page(heading: str, line: str, content: str = "") -> str:
    return (
        "<!doctype html>\n"
        f'<html lang="en"><head><meta charset="utf-8"><title>{heading}</title></head><body>\n'
        f"<h1>{heading}</h1>\n"
        f"<p>{line}</p>\n"
        f"{content}"
        "</body></html>\n"
    )


__all__ = [
    "APP_DID_NOT_START",
    "APP_UNAVAILABLE",
    "NOTHING_HERE",
    "NOTHING_PUBLISHED",
    "VisitorCase",
    "file_url_path",
    "files_page",
    "not_served",
    "visitor_page",
]
