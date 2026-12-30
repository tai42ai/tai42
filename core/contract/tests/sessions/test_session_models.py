"""The session record's model and the agent template's document."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime
from typing import get_args

import pytest
from pydantic import ValidationError

from tai42_contract.ownership import OwnershipLevel
from tai42_contract.sessions import (
    AGENT_TEMPLATE_KIND,
    SESSION_KIND,
    AgentTemplate,
    AgentTemplateBody,
    AgentTemplateOwnership,
    SessionInput,
    SessionRecord,
    SessionState,
    StoredFolder,
    input_is_empty,
    tools_entry_refusal,
)

_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _record(**over: object) -> dict[str, object]:
    record: dict[str, object] = {
        "owner": "p-1",
        "id": "0b9e4c7e-0000-4000-8000-000000000001",
        "key": None,
        "origin": {"record": {"kind": "route", "name": "relay"}, "key": "chat-line:1"},
        "forked_from": None,
        "agent": "assistant",
        "agent_version": 2,
        "built_version": None,
        "started_builds": [],
        "kind": "neutral",
        "state": "idle",
        "keep_running": False,
        "sandbox_profile": "default",
        "network": "none",
        "cpu": None,
        "memory_mb": None,
        "disk_class": None,
        "idle_seconds": 1800,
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
    assert (record.origin.record.kind, record.origin.record.name, record.origin.key) == (
        "route",
        "relay",
        "chat-line:1",
    )
    assert record.open_work == {"w-1": 1}
    with pytest.raises(ValidationError):
        record.state = "running"  # type: ignore[misc]


def test_a_record_s_compute_and_disk_class_are_values_or_none_for_the_provider_s_own_defaults() -> None:
    unset = SessionRecord.model_validate(_record())
    assert (unset.cpu, unset.memory_mb, unset.disk_class) == (None, None, None)
    record = SessionRecord.model_validate(_record(cpu=0.5, memory_mb=512, disk_class="fast"))
    assert (record.cpu, record.memory_mb, record.disk_class) == (0.5, 512, "fast")


@pytest.mark.parametrize("field", ["sandbox_profile", "network", "cpu", "memory_mb", "disk_class", "idle_seconds"])
def test_a_record_without_a_part_of_its_profile_is_refused(field: str) -> None:
    fields = _record()
    del fields[field]
    with pytest.raises(ValidationError, match=field):
        SessionRecord.model_validate(fields)


def test_a_record_reads_the_versions_whose_builds_started_oldest_first() -> None:
    record = SessionRecord.model_validate(_record(built_version=1, started_builds=[2, 1]))
    assert record.started_builds == [2, 1]


def test_a_record_without_the_versions_whose_builds_started_is_refused() -> None:
    fields = _record()
    del fields["started_builds"]
    with pytest.raises(ValidationError, match="started_builds"):
        SessionRecord.model_validate(fields)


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


def test_a_template_body_with_no_tools_and_no_sandbox_profile_stores_neither() -> None:
    body = AgentTemplateBody(kind="neutral", instructions="")
    assert body.tools is None
    assert body.sandbox_profile is None
    assert "sandbox_profile" not in body.model_dump(exclude_none=True)


def test_a_template_body_keeps_its_own_retention_and_stores_none_it_was_not_given() -> None:
    body = AgentTemplateBody(kind="neutral", instructions="", retention_seconds=60)
    assert body.model_dump(exclude_none=True)["retention_seconds"] == 60
    assert "retention_seconds" not in AgentTemplateBody(kind="neutral", instructions="").model_dump(exclude_none=True)


@pytest.mark.parametrize("seconds", [0, -1])
def test_a_template_body_refuses_a_retention_that_is_not_positive(seconds: int) -> None:
    with pytest.raises(ValidationError, match="greater than 0"):
        AgentTemplateBody(kind="neutral", instructions="", retention_seconds=seconds)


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
            "kind_folders": [{"name": "a/b", "source": "x"}, {"name": "a/b", "source": "y", "files": ["y/z"]}],
        }
    )
    assert [skill.files for skill in body.skills] == [None, ["y/z"]]
    assert [folder.files for folder in body.kind_folders] == [None, ["y/z"]]


def test_a_stored_folder_names_a_non_empty_source() -> None:
    with pytest.raises(ValidationError, match="source"):
        StoredFolder.model_validate({"name": "notes", "source": ""})


def test_a_stored_folder_s_request_schema_leaves_out_its_version_and_files() -> None:
    request = StoredFolder.model_json_schema()
    read = StoredFolder.model_json_schema(mode="serialization")
    assert set(request["properties"]) == {"name", "source", "item"}
    assert request["required"] == ["name"]
    assert set(read["properties"]) == {"name", "item", "version", "source", "files"}


def test_a_stored_folder_names_a_non_empty_item() -> None:
    with pytest.raises(ValidationError, match=r"item\s+String should have at least 1 character"):
        StoredFolder.model_validate({"name": "notes", "item": ""})


@pytest.mark.parametrize(
    "entry",
    [
        {"name": "notes", "source": "docs/notes", "files": ["docs/notes/a.md"]},
        {
            "name": "review",
            "item": "code-review",
            "version": "1.2.0",
            "source": ".tai42-skills/code-review/1.2.0",
            "files": [".tai42-skills/code-review/1.2.0/SKILL.md"],
        },
    ],
)
def test_a_stored_folder_and_an_installed_skill_s_entry_read_back_as_given(entry: dict[str, object]) -> None:
    assert StoredFolder.model_validate(entry).model_dump() == entry


@pytest.mark.parametrize(
    "entry",
    [
        {"name": "notes"},
        {"name": "notes", "source": "docs/notes", "item": "code-review"},
        {"name": "notes", "item": "code-review", "version": "1.2.0"},
    ],
)
def test_the_stored_folder_model_leaves_the_member_rules_to_the_save(entry: dict[str, object]) -> None:
    assert StoredFolder.model_validate(entry).model_fields_set == set(entry)


def test_a_template_s_kind_folders_are_stored_folders_beside_its_skills_and_none_by_default() -> None:
    assert AgentTemplateBody(kind="neutral", instructions="").kind_folders == []
    schema = AgentTemplateBody.model_json_schema()
    assert schema["properties"]["kind_folders"]["items"] == schema["properties"]["skills"]["items"]
    assert list(schema["properties"]).index("kind_folders") == list(schema["properties"]).index("skills") + 1


def test_a_template_version_carries_its_name_and_number() -> None:
    template = AgentTemplate(name="assistant", version=3, kind="neutral", instructions="")
    assert (template.name, template.version) == ("assistant", 3)


def test_a_session_input_carries_text_and_media_ids() -> None:
    body = SessionInput.model_validate({"text": "hi", "attachments": ["m-1"]})
    assert (body.text, body.attachments, body.is_empty) == ("hi", ["m-1"], False)
    assert SessionInput().is_empty
    assert SessionInput(text="").is_empty
    assert not SessionInput(text="", attachments=["m-1"]).is_empty
    assert not SessionInput(attachments=["m-1"]).is_empty
    with pytest.raises(ValidationError):
        SessionInput.model_validate({"text": "hi", "bytes": "x"})
    with pytest.raises(ValidationError):
        SessionInput.model_validate({"attachments": [""]})


@pytest.mark.parametrize(
    ("text", "attachments", "empty"),
    [(None, [], True), ("", (), True), ("hi", [], False), (None, [object()], False), ("", [object()], False)],
)
def test_an_input_is_empty_where_it_holds_no_text_and_no_attachment_of_any_form(
    text: str | None, attachments: Collection[object], empty: bool
) -> None:
    assert input_is_empty(text, attachments) is empty


@pytest.mark.parametrize(
    ("kind", "name", "key"),
    [("route", "relay", "@person:p-9"), ("schedule", "daily", "daily"), ("hook", "on-event", "acct-7")],
)
def test_the_origin_names_the_record_whose_fire_opened_the_session(kind: str, name: str, key: str) -> None:
    origin = {"record": {"kind": kind, "name": name}, "key": key}
    record = SessionRecord.model_validate(_record(origin=origin))
    assert record.origin is not None
    assert record.origin.model_dump() == origin


@pytest.mark.parametrize(
    "origin",
    [
        {"route": "relay", "address": "chat-line:1"},
        {"record": {"kind": "trigger-link", "name": "x"}, "key": "x"},
        {"record": {"kind": "route", "name": "relay"}},
    ],
)
def test_an_origin_of_another_shape_is_refused(origin: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SessionRecord.model_validate(_record(origin=origin))
