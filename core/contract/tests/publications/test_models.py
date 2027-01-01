"""The publication's version body, its settings, its ownership and the page-kind plug point."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from pydantic import ValidationError

from tai42_contract.ownership import OwnershipLevel
from tai42_contract.publications import (
    PUBLICATION_KIND,
    PublicationOwnership,
    PublicationSettings,
    PublicationVersionBody,
    PublishedFiles,
    PublishedPageKind,
    SessionSource,
    StoredSource,
    UploadSource,
)
from tai42_contract.sandbox.models import PreparedEnvironment, PreparedEnvironmentPackages
from tai42_contract.schema_export import build_document_schemas
from tai42_contract.schema_export.registry import SERVED_DOCUMENTS

_SESSION_SOURCE = {"kind": "session", "session": "s-1", "agent": "assistant", "agent_version": 3, "path": "site"}


def _body(**fields: Any) -> PublicationVersionBody:
    return PublicationVersionBody.model_validate({"kind": "files", "store": "store-token", **fields})


def test_the_kind_is_a_team_thing_named_publication():
    assert PUBLICATION_KIND.level is OwnershipLevel.TEAM
    assert (PUBLICATION_KIND.key, PUBLICATION_KIND.feature) == ("publications", "publications")
    assert (PUBLICATION_KIND.noun.one, PUBLICATION_KIND.noun.many) == ("publication", "publications")


def test_a_publication_may_be_shared():
    record = PublicationOwnership(owner="alice", visibility="shared", shared_with=["bob"])
    assert record.is_shared_with("bob")


@pytest.mark.parametrize("kind", ["files", "app", "chat"])
def test_a_version_with_no_content_holds_its_kind_and_store_alone(kind: str):
    body = _body(kind=kind)
    assert body.model_dump(exclude_none=True) == {"kind": kind, "store": "store-token"}


@pytest.mark.parametrize("missing", ["kind", "store"])
def test_a_version_without_its_kind_or_store_is_refused(missing: str):
    fields = {"kind": "files", "store": "store-token"}
    del fields[missing]
    with pytest.raises(ValidationError, match=missing):
        PublicationVersionBody.model_validate(fields)


@pytest.mark.parametrize("preview", ["abcdefgh", "a1b2c3d4", "00000000"])
def test_a_preview_token_is_eight_lower_case_letters_and_digits(preview: str):
    assert _body(preview=preview).preview == preview


@pytest.mark.parametrize("preview", ["", "abc", "abcdefghi", "ABCDEFGH", "abcd-fgh", "../../ab", "abcdefgh\n"])
def test_a_token_of_another_form_is_refused(preview: str):
    with pytest.raises(ValidationError, match="preview"):
        _body(preview=preview)


def test_the_files_are_measured_and_never_listed():
    assert _body(files={"count": 2, "bytes": 10}).files == PublishedFiles(count=2, bytes=10)
    with pytest.raises(ValidationError, match="paths"):
        _body(files={"count": 2, "bytes": 10, "paths": ["index.html"]})


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (_SESSION_SOURCE, SessionSource(session="s-1", agent="assistant", agent_version=3, path="site")),
        ({"kind": "stored", "stored": "reports/2030"}, StoredSource(stored="reports/2030")),
        ({"kind": "upload"}, UploadSource()),
    ],
)
def test_a_source_is_read_by_its_kind(source: dict[str, Any], expected: object):
    assert _body(source=source).source == expected


@pytest.mark.parametrize(
    "source",
    [
        {"kind": "elsewhere"},
        {"stored": "reports"},
        {"kind": "upload", "path": "site"},
        {key: value for key, value in _SESSION_SOURCE.items() if key != "path"},
    ],
)
def test_a_source_of_no_kind_or_with_another_kinds_fields_is_refused(source: dict[str, Any]):
    with pytest.raises(ValidationError, match="source"):
        _body(source=source)


def test_an_apps_version_reads_back_as_it_was_written():
    environment = PreparedEnvironment(
        base_image="base:1", packages=PreparedEnvironmentPackages(pip=["httpx"]), home_path="/home/app"
    )
    body = _body(
        kind="app",
        preview="a1b2c3d4",
        files={"count": 2, "bytes": 10},
        source=_SESSION_SOURCE,
        environment=environment,
        start="python app.py",
        port=8000,
    )
    written = body.model_dump(mode="json")
    assert "cache_key" not in written["environment"]
    read = PublicationVersionBody.model_validate_json(json.dumps(written))
    assert read == body
    assert read.environment is not None
    assert read.environment.cache_key == environment.cache_key


def test_the_body_has_one_schema_for_what_is_read_and_what_is_written():
    read = PublicationVersionBody.model_json_schema(mode="validation")
    assert PublicationVersionBody.model_json_schema(mode="serialization") == read
    assert read["properties"]["environment"]["anyOf"] == [{"$ref": "#/$defs/PreparedEnvironment"}, {"type": "null"}]


@pytest.mark.parametrize("port", [0, 65536])
def test_a_port_that_is_none_is_refused(port: int):
    with pytest.raises(ValidationError, match="port"):
        _body(kind="app", port=port)


def test_the_settings_default_to_no_tools_and_nothing_named():
    assert PublicationSettings().model_dump() == {
        "tools": [],
        "sandbox_profile": None,
        "target": None,
        "domain": None,
    }


@pytest.mark.parametrize("field", ["test_token", "start", "port", "runs_as"])
def test_the_settings_hold_nothing_else(field: str):
    with pytest.raises(ValidationError, match=field):
        PublicationSettings.model_validate({field: None})


def test_tools_take_no_null():
    with pytest.raises(ValidationError, match="tools"):
        PublicationSettings.model_validate({"tools": None})


class _Pages:
    name = "pages"
    label = "Pages"
    target_help = "The id of a page of yours."
    path_prefixes = ("/pages/",)

    def page_path(self, target: str) -> str:
        return f"/pages/{target}"

    async def check_target(self, target: str | None, *, owner: str) -> str:
        if target is None:
            raise ValueError(f"no page of {owner} has the id {target}")
        return target


def test_a_page_kind_names_its_page_and_checks_a_target():
    kind: PublishedPageKind = _Pages()
    assert isinstance(kind, PublishedPageKind)
    assert kind.page_path(asyncio.run(kind.check_target("one", owner="alice"))) == "/pages/one"
    with pytest.raises(ValueError, match="no page of alice"):
        asyncio.run(kind.check_target(None, owner="alice"))


@pytest.mark.parametrize("model", [PublicationVersionBody, PublicationSettings])
def test_the_body_and_the_settings_are_served_documents(model: type):
    assert SERVED_DOCUMENTS[model.__name__] is model
    assert model.__name__ in build_document_schemas()["documents"]
