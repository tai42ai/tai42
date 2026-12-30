"""The state, the state template and the jq library file as owned kinds: their kinds, records and views."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from tai42_contract.ownership import OwnedKind, OwnedRecord, OwnershipLevel, created_ownership
from tai42_contract.states import (
    JQ_LIBRARY_FILE_KIND,
    STATE_KIND,
    STATE_TEMPLATE_KIND,
    JqLibraryFileOwnership,
    JqLibraryFileView,
    StateDeclaration,
    StateOwnership,
    StateTemplateDocument,
    StateTemplateOwnership,
    StateTemplateView,
    StateView,
)

NOW = datetime(2030, 1, 1, tzinfo=UTC)

OWNER: dict[str, Any] = {
    "owner": "alice",
    "owner_display_name": "Alice",
    "enabled": True,
    "transferred_by": None,
    "transferred_at": None,
}
OWNERSHIP: dict[str, Any] = {**OWNER, "visibility": "shared", "shared_with": ["bob"]}

DECLARATION: dict[str, Any] = {"name": "alerts", "subject_kinds": ["thread"], "default_subject_kind": "thread"}


@pytest.mark.parametrize(
    ("kind", "key", "feature", "one", "many"),
    [
        (STATE_KIND, "states", "states", "state", "states"),
        (STATE_TEMPLATE_KIND, "state-templates", "states", "state template", "state templates"),
        (JQ_LIBRARY_FILE_KIND, "jq-library-files", "jq-library", "jq library file", "jq library files"),
    ],
)
def test_each_kind_is_a_team_thing_under_its_key(kind: OwnedKind, key: str, feature: str, one: str, many: str):
    assert kind.level is OwnershipLevel.TEAM
    assert (kind.key, kind.feature) == (key, feature)
    assert (kind.noun.one, kind.noun.many) == (one, many)


@pytest.mark.parametrize(
    ("record", "kind"),
    [
        (StateOwnership, STATE_KIND),
        (StateTemplateOwnership, STATE_TEMPLATE_KIND),
        (JqLibraryFileOwnership, JQ_LIBRARY_FILE_KIND),
    ],
)
def test_each_record_is_its_kind_s_and_reads_back_as_stored(record: type[OwnedRecord], kind: OwnedKind):
    created = record.model_validate(created_ownership("alice"))

    assert record.ownership_kind is kind
    assert (created.owner, created.visibility, created.enabled, created.runs_as) == ("alice", "private", True, None)
    shared = created.reshared(["bob"])
    assert record.model_validate(shared.model_dump(mode="json")) == shared


def test_a_state_view_is_the_declaration_beside_its_ownership():
    view = StateView.model_validate({**DECLARATION, **OWNERSHIP, "updated_at": NOW})
    dumped = view.model_dump(mode="json")

    assert {name: dumped[name] for name in OWNERSHIP} == OWNERSHIP
    assert (dumped["name"], dumped["schema"]) == ("alerts", {})


def test_a_template_view_is_the_document_beside_its_ownership():
    view = StateTemplateView.model_validate({"name": "planner", "schema": {"type": "object"}, **OWNERSHIP})
    dumped = view.model_dump(mode="json")

    assert {name: dumped[name] for name in OWNERSHIP} == OWNERSHIP
    assert (dumped["kind"], dumped["schema"]) == ("state-template", {"type": "object"})


@pytest.mark.parametrize(
    ("document", "body"), [(StateDeclaration, DECLARATION), (StateTemplateDocument, {"name": "planner"})]
)
def test_a_written_document_takes_no_ownership(document: type[StateDeclaration | StateTemplateDocument], body: Any):
    with pytest.raises(ValidationError, match="owner"):
        document.model_validate({**body, "owner": "alice"})


def test_a_library_file_view_carries_the_typed_text_or_none():
    copy = {"key": "util/strings.jq", "text": "def trim: .;", **OWNER}

    assert JqLibraryFileView.model_validate({**copy, "source": "# trims\ndef trim: .;"}).source is not None
    assert JqLibraryFileView.model_validate({**copy, "source": None}).source is None
    with pytest.raises(ValidationError, match="source"):
        JqLibraryFileView.model_validate(copy)
