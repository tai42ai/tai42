"""The versioned-document restore writes an agent only where the agents' store can read it."""

from __future__ import annotations

from typing import Any, Literal

import pytest
from tai42_contract.sessions import AgentTemplateBody, AgentTemplateOwnership

from tai42_skeleton.operations.errors import NotFoundError
from tai42_skeleton.operations.sessions import template_reads, template_writes
from tai42_skeleton.sessions.template_store import agent_template_store
from tai42_skeleton.versioning.backup import export_versioned_documents, import_versioned_documents

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.live_principals import every_owner_live
from .._fakes.ownership_check import every_role_reads_every_feature
from ._backup_pg import FakeVersioningBackupPg
from .conftest import FakeVersioningPg, serve_backup_over

_T0 = "2024-01-01T00:00:00+00:00"
_OWNERSHIP = {"owner": "alice"}
_BODY = {"kind": "neutral", "instructions": "be brief"}
_PDF_TO_TEXT = {"from_format": "application/pdf", "to_format": "text/plain"}


def _archive(*agents: tuple[str, dict[str, Any], dict[str, Any] | None]) -> dict[str, Any]:
    """An archive of ``agents``, each a name, its one version's body and its ownership record."""
    return {
        "documents": [
            {
                "id": number,
                "kind": "agent",
                "name": name,
                "active_version": 1,
                "is_active": True,
                "created_at": _T0,
                "ownership": ownership,
            }
            for number, (name, _body, ownership) in enumerate(agents, start=1)
        ],
        "versions": [
            {"id": number, "document_id": number, "version": 1, "body": body, "tags": [], "created_at": _T0}
            for number, (_name, body, _ownership) in enumerate(agents, start=1)
        ],
    }


@pytest.mark.parametrize("mode", ["skip", "overwrite"])
@pytest.mark.parametrize(
    ("body", "ownership", "reason"),
    [
        ({**_BODY, "network": "egress"}, _OWNERSHIP, "its active version 1 does not read: unknown field network"),
        ({"kind": "neutral"}, _OWNERSHIP, "its active version 1 does not read: instructions: Field required"),
        (_BODY, None, "stored agent 'broken' carries no ownership record"),
        (
            _BODY,
            {**_OWNERSHIP, "enabled": "maybe"},
            "enabled: Input should be a valid boolean, unable to interpret input",
        ),
        (
            {**_BODY, "conversions": [_PDF_TO_TEXT, {**_PDF_TO_TEXT, "to_format": "image/png"}]},
            _OWNERSHIP,
            "application/pdf is converted by two lines: a place has one line per from-format",
        ),
        (
            {**_BODY, "conversions": [{**_PDF_TO_TEXT, "to_format": "application/pdf"}]},
            _OWNERSHIP,
            "its active version 1 does not read: conversions.0.to_format: Value error, the two formats are the same",
        ),
    ],
    ids=[
        "a field no agent has",
        "a field left out",
        "no ownership",
        "an ownership that does not parse",
        "two lines of one from-format",
        "a line of two equal formats",
    ],
)
async def test_an_agent_its_store_cannot_read_is_skipped_with_its_reason_and_the_rest_restore(
    pg: FakeVersioningBackupPg,
    mode: Literal["skip", "overwrite"],
    body: dict[str, Any],
    ownership: dict[str, Any] | None,
    reason: str,
) -> None:
    archive = _archive(("broken", body, ownership), ("helper", {**_BODY, "sandbox_profile": "small"}, _OWNERSHIP))

    report = await import_versioned_documents(archive, mode)

    assert report.errors == [f"agent 'broken': {reason}"]
    assert (report.created, report.skipped) == (1, 1)
    assert [document["name"] for document in pg.documents] == ["helper"]
    assert [version["body"] for version in pg.versions] == [{**_BODY, "sandbox_profile": "small"}]


async def test_an_export_and_a_restore_on_an_empty_server_keep_every_version_s_lines(
    versioning_pg: FakeVersioningPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve_backup_over(versioning_pg, monkeypatch)
    # No conversion is declared for the pair.
    undeclared = {"from_format": "application/x-acme", "to_format": "image/x-acme"}
    lines = [[_PDF_TO_TEXT], [undeclared, _PDF_TO_TEXT]]
    first, second = (AgentTemplateBody.model_validate({**_BODY, "conversions": each}) for each in lines)
    store = agent_template_store()
    await store.create("helper", first, AgentTemplateOwnership(owner="alice"))
    await store.save_version("helper", second)

    archive = await export_versioned_documents()
    versioning_pg.documents.clear()
    versioning_pg.versions.clear()
    report = await import_versioned_documents(archive)

    assert (report.errors, report.created) == ([], 1)
    assert await store.active("helper") == (2, second)
    assert [version.body["conversions"] for version in await store.versions("helper")] == lines


def _agent_with_an_unread_version() -> dict[str, Any]:
    """An archive of one agent whose active version 2 reads and whose version 1 holds a field no agent has."""
    archive = _archive(("helper", {**_BODY, "network": "egress"}, _OWNERSHIP))
    archive["documents"][0]["active_version"] = 2
    archive["versions"].append({**archive["versions"][0], "id": 2, "version": 2, "body": _BODY})
    return archive


_LEFT_OUT = "agent 'helper': version 1 is left out: unknown field network"


@pytest.mark.parametrize("mode", ["skip", "overwrite"])
async def test_an_older_version_that_does_not_read_is_left_out_and_the_agent_s_doors_answer(
    versioning_pg: FakeVersioningPg, monkeypatch: pytest.MonkeyPatch, mode: Literal["skip", "overwrite"]
) -> None:
    serve_backup_over(versioning_pg, monkeypatch)
    every_role_reads_every_feature(monkeypatch)
    every_owner_live(monkeypatch)

    report = await import_versioned_documents(_agent_with_an_unread_version(), mode)

    assert report.errors == [_LEFT_OUT]
    assert (report.created, report.updated, report.skipped) == (1, 0, 1)
    with bound_caller_identity("alice"):
        listed = await template_reads.list_agents()
        assert [(item["name"], item["version"]) for item in listed["items"]] == [("helper", 2)]
        versions = await template_reads.list_agent_versions("helper")
        assert [(version["version"], version["is_current"]) for version in versions] == [(2, True)]
        with pytest.raises(NotFoundError, match=r"^agent helper has no version 1$"):
            await template_reads.get_agent_version("helper", "1")
        with pytest.raises(NotFoundError, match=r"^agent helper has no version 1$"):
            await template_writes.rollback_agent("helper", 1)


async def test_an_overwritten_agent_takes_the_versions_that_read_alone(pg: FakeVersioningBackupPg) -> None:
    standing = _archive(("helper", {**_BODY, "instructions": "be thorough"}, _OWNERSHIP))
    standing["documents"][0]["active_version"] = standing["versions"][0]["version"] = 3
    await import_versioned_documents(standing)

    report = await import_versioned_documents(_agent_with_an_unread_version(), "overwrite")

    assert report.errors == [_LEFT_OUT]
    assert (report.created, report.updated, report.skipped) == (0, 1, 1)
    assert [document["active_version"] for document in pg.documents] == [2]
    assert sorted(version["version"] for version in pg.versions) == [2, 3]


async def test_a_standing_agent_under_skip_is_left_alone_and_its_archived_versions_unread(
    pg: FakeVersioningBackupPg,
) -> None:
    await import_versioned_documents(_archive(("helper", _BODY, _OWNERSHIP)))

    report = await import_versioned_documents(_agent_with_an_unread_version(), "skip")

    assert report.errors == []
    assert (report.created, report.skipped, report.details["skipped_existing"]) == (0, 0, 1)
    assert [version["version"] for version in pg.versions] == [1]
