"""The kind plug point's members, the runtime's members, and a kind's registration refusals."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from pydantic import BaseModel

from tai42_contract.agent_kinds import (
    AgentKind,
    KindCapabilities,
    SessionRuntime,
    TurnRuntime,
    WorkRuntime,
    kind_registration_refusals,
)

from ._helpers import protocol_members


class _NoSettings(BaseModel):
    pass


@dataclass
class _Declaration:
    name: str = "neutral"
    skills_path: str = ".skills"
    credential_settings: list[str] = field(default_factory=lambda: ["NEUTRAL_KEY"])
    signin_connector: str | None = None
    signin_fallback_setting: str | None = None
    capabilities: KindCapabilities = field(default_factory=KindCapabilities)
    kind_settings_schema: type[BaseModel] = _NoSettings


def test_the_kind_declares_every_member_the_plug_point_names() -> None:
    assert protocol_members(AgentKind) == {
        "name",
        "capabilities",
        "kind_settings_schema",
        "skills_path",
        "credential_settings",
        "signin_connector",
        "signin_fallback_setting",
        "engine_hosts",
        "remove",
        "state_lifetime_seconds",
        "environment",
        "build",
        "start",
        "place_credentials",
        "attach",
        "turn",
        "answer",
        "interrupt",
        "fork",
        "rewind",
        "shutdown",
    }


def test_the_unbound_runtime_offers_open_turn_and_fail_and_no_emit() -> None:
    members = protocol_members(SessionRuntime)
    assert members == {
        "session",
        "template",
        "event_result_max_bytes",
        "sandbox",
        "bridge",
        "credentials",
        "ask",
        "work",
        "open_turn",
        "fail",
    }
    assert "emit" not in members


def test_the_bound_runtimes_emit_and_the_turn_one_ends() -> None:
    assert protocol_members(WorkRuntime) == {"bridge", "ask", "emit"}
    assert protocol_members(TurnRuntime) == {"turn", "bridge", "ask", "emit", "end"}


def test_a_sound_declaration_registers() -> None:
    assert kind_registration_refusals(_Declaration(), shipped_connectors=set()) == []  # type: ignore[arg-type]


def test_a_signin_connector_its_item_ships_registers() -> None:
    declaration = _Declaration(signin_connector="neutral-signin", signin_fallback_setting="NEUTRAL_FALLBACK")
    assert kind_registration_refusals(declaration, shipped_connectors={"neutral-signin"}) == []  # type: ignore[arg-type]


def test_a_signin_connector_its_item_does_not_ship_is_refused() -> None:
    declaration = _Declaration(signin_connector="elsewhere")
    assert kind_registration_refusals(declaration, shipped_connectors={"neutral-signin"}) == [  # type: ignore[arg-type]
        "agent kind neutral: signin_connector elsewhere names no connector its item ships"
    ]


def test_a_fallback_setting_among_the_credential_settings_is_refused() -> None:
    declaration = _Declaration(signin_fallback_setting="NEUTRAL_KEY")
    assert kind_registration_refusals(declaration, shipped_connectors=set()) == [  # type: ignore[arg-type]
        "agent kind neutral: NEUTRAL_KEY is both a credential setting and its sign-in fall-back"
    ]


@pytest.mark.parametrize("path", ["/workspace/skills", "../skills", "skills/../../etc", ""])
def test_a_skills_path_outside_the_workspace_is_refused(path: str) -> None:
    assert kind_registration_refusals(_Declaration(skills_path=path), shipped_connectors=set()) == [  # type: ignore[arg-type]
        f"agent kind neutral: skills_path {path} is not a directory inside /workspace"
    ]


def test_every_refusal_of_one_declaration_is_named() -> None:
    declaration = _Declaration(signin_connector="elsewhere", signin_fallback_setting="NEUTRAL_KEY", skills_path="/x")
    assert len(kind_registration_refusals(declaration, shipped_connectors=set())) == 3  # type: ignore[arg-type]
