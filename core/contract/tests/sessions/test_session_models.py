"""The session record's model and the agent template's document."""

from __future__ import annotations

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


def test_a_pattern_star_stands_last() -> None:
    with pytest.raises(ValidationError, match="is its last character"):
        AgentTemplateBody.model_validate({"kind": "neutral", "instructions": "", "tools": ["do*cs"]})


@pytest.mark.parametrize("name", ["../up", "a/b", ".", "..", ""])
def test_a_skill_name_is_one_path_segment(name: str) -> None:
    with pytest.raises(ValidationError, match="must be one path segment"):
        AgentTemplateBody.model_validate(
            {"kind": "neutral", "instructions": "", "skills": [{"name": name, "source": "notes.md"}]}
        )


@pytest.mark.parametrize("name", ["my skill", "notes.v2", "-draft"])
def test_any_one_path_segment_names_a_skill(name: str) -> None:
    body = AgentTemplateBody.model_validate(
        {"kind": "neutral", "instructions": "", "skills": [{"name": name, "source": "notes.md"}]}
    )
    assert body.skills[0].name == name


def test_two_skills_never_share_a_name() -> None:
    with pytest.raises(ValidationError, match="share one name"):
        AgentTemplateBody.model_validate(
            {
                "kind": "neutral",
                "instructions": "",
                "skills": [{"name": "a", "source": "x.md"}, {"name": "a", "source": "y.md"}],
            }
        )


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
