"""Publishing on a deployment with no public address: its reads and writes are refused with the setting that turns it
on, the kinds list it off, and a host a publication would stand at is the platform's."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.manifests.feature_env import PUBLIC_HOST
from tai42_e2e.publications import (
    PUBLICATIONS_PATH,
    PUBLISHING_PATH,
    publication_name,
    publication_path,
    upload_form,
    visit,
)
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:storage", "setting:TAI_PUBLIC_BASE_URL=unset")

_NOT_CONFIGURED = {
    "error": "publishing requires TAI_PUBLIC_BASE_URL to be set",
    "code": "publishing-not-configured",
}


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", PUBLISHING_PATH, None),
        ("GET", PUBLICATIONS_PATH, None),
        ("POST", PUBLICATIONS_PATH, {"name": "site", "kind": "files"}),
        ("POST", publication_path("site", "/versions"), {"stored": "site/index.html", "kind": "files"}),
    ],
)
async def test_a_read_and_a_write_are_refused_with_the_setting_that_turns_publishing_on(
    sessions_without_public_address_stack: TaiStack, method: str, path: str, body: dict[str, Any] | None
) -> None:
    refused = await sessions_without_public_address_stack.api().request_raw(method, path, json=body)
    assert (refused.status_code, refused.json()) == (501, _NOT_CONFIGURED)


async def test_an_upload_is_refused_the_same(
    sessions_without_public_address_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    content, headers = upload_form({"index.html": b"<p>nowhere</p>"}, kind="files")
    path = publication_path(publication_name(uniq), "/versions")
    api = sessions_without_public_address_stack.api()
    refused = await api.request_raw("POST", path, content=content, headers=headers)
    assert (refused.status_code, refused.json()) == (501, _NOT_CONFIGURED)


async def test_the_kinds_list_publishing_off(sessions_without_public_address_stack: TaiStack) -> None:
    kinds = await sessions_without_public_address_stack.api().get("/api/system/kinds")
    [publishing] = [row for row in kinds if row["kind"] == "publishing"]
    assert (publishing["state"], publishing["detail"]) == ("off", "TAI_PUBLIC_BASE_URL not configured")


async def test_a_published_host_reaches_the_platform(
    sessions_without_public_address_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    url = f"https://{publication_name(uniq)}.{PUBLIC_HOST}/health"
    health = await visit(sessions_without_public_address_stack, url)
    assert (health.status_code, health.text) == (200, "OK")
