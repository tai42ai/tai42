"""A version's body: what a new publication's holds, what the next one carries over and how it is stored."""

from __future__ import annotations

import re

import pytest
from pydantic import ValidationError
from tai42_contract.publications import PublishedFiles, SessionSource, UploadSource
from tai42_contract.sandbox.models import PreparedEnvironment

from tai42_skeleton.publications.bodies import content_body, empty_body, read_body, stored_body

_FILES = PublishedFiles(count=2, bytes=30)


def test_a_new_publication_s_version_without_content_holds_its_kind_and_a_store_of_its_own() -> None:
    first, second = empty_body("files"), empty_body("files")

    assert stored_body(first) == {"kind": "files", "store": first.store}
    assert re.fullmatch("[0-9a-f]{32}", first.store)
    assert first.store != second.store


def test_a_version_with_content_carries_the_kind_and_the_store_and_a_preview_of_its_own() -> None:
    held = content_body(empty_body("files"), files=_FILES, source=UploadSource())
    following = content_body(held, files=PublishedFiles(count=1, bytes=5), source=UploadSource())

    assert (following.kind, following.store) == (held.kind, held.store)
    assert held.preview is not None
    assert re.fullmatch("[a-z0-9]{8}", held.preview)
    assert following.preview != held.preview
    assert following.files == PublishedFiles(count=1, bytes=5)


def test_a_version_carries_nothing_else_of_the_one_before() -> None:
    environment = PreparedEnvironment(image="image:1", home_path="/home/agent")
    source = SessionSource(session="s", agent="helper", agent_version=3, path="/site")
    app = content_body(
        empty_body("app"), files=_FILES, source=source, environment=environment, start="serve", port=8080
    )
    following = content_body(app, files=_FILES, source=source)

    assert (following.environment, following.start, following.port) == (None, None, None)
    assert read_body(stored_body(app)) == app


def test_a_stored_body_no_publication_has_does_not_read() -> None:
    with pytest.raises(ValidationError):
        read_body({"kind": "files", "store": "s", "title": "home"})
