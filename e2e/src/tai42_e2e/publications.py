"""What a publications suite acts through: a publication's writes and reads, a request to a published host, the pages
a visitor reads there, and an app's start commands."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests.sessions import SESSIONS_APP_START_TIMEOUT_SECONDS
from tai42_e2e.session_files import file_put
from tai42_e2e.stack import TaiStack

#: The publications' path.
PUBLICATIONS_PATH = "/api/publications"

#: The path of the deployment's publishing facts.
PUBLISHING_PATH = "/api/publishing"

#: The refusal of a session's whole workspace, or a path of its inbox, as a source.
WORKSPACE_NOT_PUBLISHED = "a session's workspace is not published: pick a folder or a file of your work in it"

#: The refusal of a not-live publish by a person without the grant.
NOT_LIVE_NOT_GRANTED = "publishing without going live is not in your limits"

#: The start command that writes ``NEVER_LISTENS_OUTPUT`` and outlives the sessions stack's start timeout, its port
#: closed.
NEVER_LISTENS_OUTPUT = "this app never listens"
NEVER_LISTENS_START = f"echo '{NEVER_LISTENS_OUTPUT}'; sleep {SESSIONS_APP_START_TIMEOUT_SECONDS * 6}"

#: The start command that writes ``EXITS_OUTPUT`` and exits before it listens.
EXITS_OUTPUT = "this app exits at once"
EXITS_START = f"echo '{EXITS_OUTPUT}'; exit 1"


def publication_path(name: str, act: str = "") -> str:
    """The path of the publication ``name``, or of what is under it: ``/versions``, ``/live``, ``/rename``."""
    return f"{PUBLICATIONS_PATH}/{name}{act}"


def publication_name(uniq: Callable[[str], str]) -> str:
    """A name no other publication of the stack has."""
    return uniq("site").replace("_", "-")


async def create_publication(api: ApiClient, name: str, kind: str, **settings: Any) -> dict[str, Any]:
    """Make the publication ``name`` with no content, under the ``settings`` named; the publication."""
    return await api.post(PUBLICATIONS_PATH, json={"name": name, "kind": kind, **settings}, expect=201)


async def publish(api: ApiClient, name: str, **body: Any) -> dict[str, Any]:
    """Publish a version of ``name`` from ``session`` and ``path``, or from ``stored``; the version, with the
    publication's ``address`` and its own ``preview_address``."""
    return await api.post(publication_path(name, "/versions"), json=body, expect=201)


def upload_form(files: Mapping[str, bytes], **options: Any) -> tuple[bytes, dict[str, str]]:
    """The form that publishes ``files``, the bytes of each by its path in the version, and its headers; ``options``
    are the publish's other fields."""
    form = httpx.Request("POST", PUBLICATIONS_PATH, data=options, files=[("file", file) for file in files.items()])
    return form.read(), {"Content-Type": form.headers["Content-Type"]}


async def publish_upload(api: ApiClient, name: str, files: Mapping[str, bytes], **options: Any) -> dict[str, Any]:
    """Publish a version of ``name`` from the uploaded ``files`` (:func:`upload_form`); the version, as
    :func:`publish` answers it."""
    content, headers = upload_form(files, **options)
    answer = await api.request_raw("POST", publication_path(name, "/versions"), content=content, headers=headers)
    assert answer.status_code == 201, answer.text
    return answer.json()["data"]


async def go_live(api: ApiClient, name: str, version: int) -> dict[str, Any]:
    """Make ``version`` the one the address of ``name`` serves; the publication."""
    return await api.post(publication_path(name, "/live"), json={"version": version})


async def save_settings(api: ApiClient, name: str, **settings: Any) -> dict[str, Any]:
    """Save the ``settings`` named, ``None`` clearing one, the others as they stand; the settings after it."""
    return await api.put(publication_path(name, "/settings"), json=settings)


async def app_lane(api: ApiClient, name: str, lane: Literal["live", "test"] = "live") -> dict[str, Any]:
    """The state of one sandbox of the app ``name``, with its last start."""
    return (await api.get(publication_path(name, "/app")))[lane]


async def grant_not_live(admin: ApiClient, person: str) -> None:
    """Let ``person`` publish without going live."""
    await admin.put(f"/api/limits/{person}", json={"publish_not_live": True})


async def put_folder(api: ApiClient, session_id: str, folder: str, files: Mapping[str, bytes]) -> None:
    """Write ``files``, the bytes of each by its path below ``folder``, in the session's workspace."""
    for path, data in files.items():
        await file_put(api, session_id, f"{folder}/{path}", data)


def app_start(port: int) -> str:
    """The start command of an app that serves its folder on ``port``; the line it writes once it listens names the
    port."""
    return f"python3 -u -m http.server --bind 127.0.0.1 {port}"


async def publish_app(
    api: ApiClient, name: str, session_id: str, folder: str, *, port: int, start: str | None = None, **options: Any
) -> dict[str, Any]:
    """Publish the session's ``folder`` as a version of the app ``name`` on ``port``, started by ``start``, by default
    :func:`app_start`; the version, as :func:`publish` answers it."""
    app = {"kind": "app", "start": app_start(port) if start is None else start, "port": port}
    return await publish(api, name, session=session_id, path=folder, **app, **options)


def host_header(url: str) -> dict[str, str]:
    """The ``Host`` header of a request to ``url``."""
    return {"Host": urlsplit(url).netloc}


async def visit(
    stack: TaiStack,
    url: str,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    json: Any = None,
    port: int | None = None,
) -> httpx.Response:
    """The answer a visitor, who has no key, gets at ``url``, an address the API answered or a path under it.

    No name of a published host resolves, so the request goes to the stack's app ``port``, by default its first, with
    the ``Host`` of ``url``. A redirect is not followed.
    """
    parts = urlsplit(url)
    path = f"{parts.path or '/'}{f'?{parts.query}' if parts.query else ''}"
    visitor = ApiClient(stack.origin(port))
    return await visitor.request_raw(method, path, json=json, headers={**host_header(url), **(headers or {})})


@dataclass(frozen=True)
class VisitorPage:
    """A plain page of a published host: its status, its heading and its line."""

    status: int
    heading: str
    line: str


NOTHING_HERE = VisitorPage(404, "Nothing here", "There is nothing at this address.")
NOTHING_PUBLISHED = VisitorPage(
    404, "Nothing published yet", "This address is reserved. Nothing has been published to it."
)
APP_DID_NOT_START = VisitorPage(
    502,
    "The app did not start",
    "This app did not start, or did not answer in time. Its owner can read why on its page.",
)


def not_served(status: int) -> VisitorPage:
    """The page of a request the address does not serve, answered ``status``."""
    return VisitorPage(status, "Not served", "This address does not serve that request.")


def files_page(count: int) -> VisitorPage:
    """The page that lists a version of ``count`` files with no ``index.html``."""
    return VisitorPage(200, "Files", f"{count} files are published at this address.")


def assert_page(answer: httpx.Response, page: VisitorPage) -> None:
    """``answer`` is the plain page ``page``."""
    assert answer.status_code == page.status, answer.text
    assert f"<h1>{page.heading}</h1>" in answer.text
    assert f"<p>{page.line}</p>" in answer.text


__all__ = [
    "APP_DID_NOT_START",
    "EXITS_OUTPUT",
    "EXITS_START",
    "NEVER_LISTENS_OUTPUT",
    "NEVER_LISTENS_START",
    "NOTHING_HERE",
    "NOTHING_PUBLISHED",
    "NOT_LIVE_NOT_GRANTED",
    "PUBLICATIONS_PATH",
    "PUBLISHING_PATH",
    "WORKSPACE_NOT_PUBLISHED",
    "VisitorPage",
    "app_lane",
    "app_start",
    "assert_page",
    "create_publication",
    "files_page",
    "go_live",
    "grant_not_live",
    "host_header",
    "not_served",
    "publication_name",
    "publication_path",
    "publish",
    "publish_app",
    "publish_upload",
    "put_folder",
    "save_settings",
    "upload_form",
    "visit",
]
