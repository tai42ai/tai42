"""The session record's model and the agent template's document."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal, get_args

import pytest
from pydantic import BaseModel, ValidationError

from tai42_contract.ownership import OwnershipLevel
from tai42_contract.sessions import (
    AGENT_TEMPLATE_KIND,
    SESSION_KIND,
    STORED_FOLDER_ANNOTATION_KEY,
    STORED_FOLDERS_BUILT_KEY,
    AgentTemplate,
    AgentTemplateBody,
    AgentTemplateOwnership,
    SessionInput,
    SessionRecord,
    SessionState,
    StoredFolder,
    tools_entry_refusal,
)

_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _record(**over: object) -> dict[str, object]:
    record: dict[str, object] = {
        "owner": "p-1",
        "id": "0b9e4c7e-0000-4000-8000-000000000001",
        "key": None,
        "origin": {"route": "relay", "address": "chat-line:1"},
        "forked_from": None,
        "agent": "assistant",
        "agent_version": 2,
        "built_version": None,
        "kind": "neutral",
        "state": "idle",
        "keep_running": False,
        "network": "none",
        "sandbox_session_id": None,
        "opened_at": _NOW,
        "last_turn_at": None,
        "last_work_at": None,
        "last_files_at": None,
        "closed_at": None,
        "expires_at": _NOW,
        "expiry_cause": "lifetime",
        "kind_state_until": None,
        "removal_at": None,
        "idle_shutdown_seconds": 1800,
        "open_work": {"w-1": 1},
        "holder": None,
        "lease_until": None,
    }
    record.update(over)
    return record


def test_the_state_is_one_of_the_eight_names() -> None:
    assert set(get_args(SessionState)) == {
        "opening",
        "idle",
        "running",
        "waiting",
        "failed",
        "expired",
        "closing",
        "closed",
    }


def test_a_record_reads_and_is_read_only() -> None:
    record = SessionRecord.model_validate(_record())
    assert record.origin is not None
    assert record.origin.route == "relay"
    assert record.open_work == {"w-1": 1}
    with pytest.raises(ValidationError):
        record.state = "running"  # type: ignore[misc]


def test_a_record_refuses_a_state_outside_the_eight() -> None:
    with pytest.raises(ValidationError):
        SessionRecord.model_validate(_record(state="asleep"))


def test_a_session_is_personal_and_cannot_be_shared() -> None:
    assert SESSION_KIND.level is OwnershipLevel.PERSONAL
    with pytest.raises(ValidationError, match="personal and cannot be shared"):
        SessionRecord.model_validate(_record(visibility="shared", shared_with="*"))


def test_a_template_is_a_team_thing_named_agent() -> None:
    assert AGENT_TEMPLATE_KIND.level is OwnershipLevel.TEAM
    assert AgentTemplateOwnership(owner="p-1").ownership_kind.noun.one == "agent"


def test_a_template_body_with_no_tools_and_no_network_stores_neither() -> None:
    body = AgentTemplateBody(kind="neutral", instructions="")
    assert body.tools is None
    assert body.network is None
    assert "network" not in body.model_dump(exclude_none=True)


def test_a_template_body_refuses_a_field_it_does_not_know() -> None:
    with pytest.raises(ValidationError, match="Extra inputs"):
        AgentTemplateBody.model_validate({"kind": "neutral", "instructions": "", "persona": "x"})


@pytest.mark.parametrize("tools", [["docs_*", "generate_uuid"], "all-readable", []])
def test_a_template_takes_names_patterns_or_all_readable(tools: object) -> None:
    assert AgentTemplateBody.model_validate({"kind": "neutral", "instructions": "", "tools": tools}).tools == tools


@pytest.mark.parametrize("entry", ["do*cs", "*docs", "", "**"])
def test_a_tools_entry_that_is_neither_a_name_nor_a_pattern_ending_in_a_star_is_refused(entry: str) -> None:
    assert tools_entry_refusal(entry) == f"invalid tools entry '{entry}': a tool name or a pattern ending in *"


@pytest.mark.parametrize("entry", ["docs_*", "generate_uuid", "*"])
def test_a_tool_name_or_a_pattern_ending_in_a_star_is_a_tools_entry(entry: str) -> None:
    assert tools_entry_refusal(entry) is None


def test_the_template_model_leaves_the_value_rules_to_the_save() -> None:
    body = AgentTemplateBody.model_validate(
        {
            "kind": "neutral",
            "instructions": "",
            "tools": ["do*cs"],
            "skills": [{"name": "a/b", "source": "x"}, {"name": "a/b", "source": "y", "files": ["y/z"]}],
        }
    )
    assert [skill.files for skill in body.skills] == [None, ["y/z"]]


def test_a_stored_folder_names_a_non_empty_source() -> None:
    with pytest.raises(ValidationError, match="source"):
        StoredFolder.model_validate({"name": "notes", "source": ""})


def test_a_stored_folder_s_request_schema_holds_its_name_and_source_and_its_read_schema_its_files() -> None:
    assert set(StoredFolder.model_json_schema()["properties"]) == {"name", "source"}
    assert set(StoredFolder.model_json_schema(mode="serialization")["properties"]) == {"name", "source", "files"}


def test_a_stored_folder_inside_a_kind_s_settings_schema_is_its_name_and_source() -> None:
    class _Settings(BaseModel):
        docs: StoredFolder

    definition = _Settings.model_json_schema()["$defs"]["StoredFolder"]
    assert set(definition["properties"]) == {"name", "source"}
    assert definition["additionalProperties"] is False


@pytest.mark.parametrize(
    ("mode", "properties"),
    [("validation", {"name", "source"}), ("serialization", {"name", "source", "files"})],
)
def test_a_stored_folder_is_found_by_its_mark_at_every_site_of_a_kind_s_settings_schema(
    mode: Literal["validation", "serialization"], properties: set[str]
) -> None:
    class _Settings(BaseModel):
        docs: StoredFolder
        shelf: list[StoredFolder]
        extra: StoredFolder | None = None
        named: dict[str, StoredFolder]

    schema = _Settings.model_json_schema(mode=mode)
    definition = schema["$defs"]["StoredFolder"]
    assert definition[STORED_FOLDER_ANNOTATION_KEY] is True
    assert set(definition["properties"]) == properties
    ref = "#/$defs/StoredFolder"
    sites = schema["properties"]
    assert sites["docs"]["$ref"] == ref
    assert sites["shelf"]["items"]["$ref"] == ref
    assert {"$ref": ref} in sites["extra"]["anyOf"]
    assert sites["named"]["additionalProperties"]["$ref"] == ref


def test_a_validation_reports_each_folder_it_builds_beside_its_input_where_its_context_asks() -> None:
    class _Settings(BaseModel):
        docs: StoredFolder
        shelf: list[StoredFolder]

    docs = {"name": "d", "source": "docs"}
    shelved = {"name": "s", "source": "shelf", "files": None}
    built: list[tuple[object, StoredFolder]] = []
    settings = _Settings.model_validate({"docs": docs, "shelf": [shelved]}, context={STORED_FOLDERS_BUILT_KEY: built})
    assert [folder for _, folder in built] == [settings.docs, settings.shelf[0]]
    assert built[0][0] is docs
    assert built[1][0] is shelved
    assert "files" in built[1][1].model_fields_set
    assert _Settings.model_validate({"docs": docs, "shelf": []}, context={"other": built}).docs.name == "d"
    assert len(built) == 2


def test_a_template_version_carries_its_name_and_number() -> None:
    template = AgentTemplate(name="assistant", version=3, kind="neutral", instructions="")
    assert (template.name, template.version) == ("assistant", 3)


def test_a_session_input_carries_text_and_media_ids() -> None:
    body = SessionInput.model_validate({"text": "hi", "attachments": ["m-1"]})
    assert (body.text, body.attachments, body.is_empty) == ("hi", ["m-1"], False)
    assert SessionInput().is_empty
    assert not SessionInput(attachments=["m-1"]).is_empty
    with pytest.raises(ValidationError):
        SessionInput.model_validate({"text": "hi", "bytes": "x"})
    with pytest.raises(ValidationError):
        SessionInput.model_validate({"attachments": [""]})
