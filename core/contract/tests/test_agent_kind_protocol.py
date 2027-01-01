"""The kind plug point's members, the runtime's members, and a kind's registration refusals."""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from typing import get_type_hints

import pytest
from pydantic import BaseModel

from tai42_contract.agent_kinds import (
    Acknowledged,
    AgentKind,
    ConnectionEntries,
    ConnectionsSetting,
    HoldEnded,
    KindCapabilities,
    RuntimeRefused,
    SessionRuntime,
    TurnRuntime,
    WorkRuntime,
    kind_registration_refusals,
)
from tai42_contract.sessions import AgentTemplate

from ._helpers import protocol_members


class _NoSettings(BaseModel):
    pass


def _connections(name: str) -> ConnectionsSetting:
    return ConnectionsSetting(name=name, entries=ConnectionEntries)


@dataclass
class _Declaration:
    name: str = "neutral"
    skills_path: str = ".skills"
    credential_settings: list[str] = field(default_factory=lambda: ["NEUTRAL_KEY"])
    connections_setting: ConnectionsSetting | None = None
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
        "connections_setting",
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


def test_the_build_is_handed_the_documents_whose_files_may_stand_in_the_workspace() -> None:
    hints = get_type_hints(AgentKind.build)
    assert hints["template"] is AgentTemplate
    assert hints["previous"] == list[AgentTemplate]


def test_the_unbound_runtime_offers_open_turn_fail_and_engine_gone_and_no_emit() -> None:
    members = protocol_members(SessionRuntime)
    assert members == {
        "session",
        "template",
        "event_result_max_bytes",
        "sandbox",
        "bridge",
        "credentials",
        "connection_entries",
        "ask",
        "work",
        "open_turn",
        "fail",
        "engine_gone",
        "acknowledged",
        "hold_ended",
        "wait_hold_end",
    }
    assert "emit" not in members
    assert list(inspect.signature(SessionRuntime.engine_gone).parameters) == ["self", "message"]


def test_the_unbound_runtime_reads_its_hold_s_end_and_waits_for_it() -> None:
    assert isinstance(inspect.getattr_static(SessionRuntime, "hold_ended"), property)
    assert inspect.iscoroutinefunction(SessionRuntime.wait_hold_end)
    assert list(inspect.signature(SessionRuntime.wait_hold_end).parameters) == ["self"]


def test_the_unbound_runtime_reads_what_the_log_holds_of_the_engine_s_frames() -> None:
    assert inspect.iscoroutinefunction(SessionRuntime.acknowledged)
    assert list(inspect.signature(SessionRuntime.acknowledged).parameters) == ["self"]
    assert get_type_hints(SessionRuntime.acknowledged)["return"] is Acknowledged


def test_a_runtime_s_refusals_are_two_types_a_kind_tells_apart_by_type_alone() -> None:
    assert issubclass(HoldEnded, Exception)
    assert issubclass(RuntimeRefused, Exception)
    assert not issubclass(HoldEnded, RuntimeRefused)
    assert not issubclass(RuntimeRefused, HoldEnded)
    assert str(HoldEnded("engine turn fe1 was lost with its worker")) == "engine turn fe1 was lost with its worker"
    assert str(RuntimeRefused("a turn is running")) == "a turn is running"


def test_the_bound_runtimes_emit_and_the_turn_one_ends() -> None:
    assert protocol_members(WorkRuntime) == {"bridge", "ask", "emit"}
    assert protocol_members(TurnRuntime) == {"turn", "bridge", "ask", "emit", "end"}


def test_the_turn_ends_with_the_origin_kind_the_engine_named_or_none() -> None:
    origin_kind = inspect.signature(TurnRuntime.end).parameters["origin_kind"]
    assert origin_kind.default is None
    assert origin_kind.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD


def _refusals(
    declaration: _Declaration, *, shipped: frozenset[str] = frozenset(), item_fallback: str | None = None
) -> list[str]:
    return kind_registration_refusals(
        declaration,  # pyright: ignore[reportArgumentType] - the checks read the declared settings alone, all of which the stand-in has
        shipped_connectors=shipped,
        item_signin_fallback_setting=item_fallback,
    )


def test_a_sound_declaration_registers() -> None:
    assert _refusals(_Declaration()) == []


def test_a_signin_connector_and_fallback_its_item_ships_and_declares_registers() -> None:
    declaration = _Declaration(
        connections_setting=_connections("NEUTRAL_CONNECTIONS"),
        signin_connector="neutral-signin",
        signin_fallback_setting="NEUTRAL_FALLBACK",
    )
    assert _refusals(declaration, shipped=frozenset({"neutral-signin"}), item_fallback="NEUTRAL_FALLBACK") == []


def test_a_signin_connector_its_item_does_not_ship_is_refused() -> None:
    declaration = _Declaration(signin_connector="elsewhere")
    assert _refusals(declaration) == [
        "agent kind neutral: signin_connector elsewhere names no connector its item ships"
    ]


@pytest.mark.parametrize("signin_connector", [None, "elsewhere"])
def test_a_shipped_connector_the_declaration_does_not_name_as_its_signin_is_refused(
    signin_connector: str | None,
) -> None:
    declaration = _Declaration(signin_connector=signin_connector)
    refusals = _refusals(declaration, shipped=frozenset({"neutral-signin"}))
    assert "agent kind neutral: its item ships connector neutral-signin, which signin_connector does not name" in (
        refusals
    )


def test_a_fallback_setting_its_item_does_not_declare_is_refused() -> None:
    declaration = _Declaration(signin_connector="neutral-signin", signin_fallback_setting="NEUTRAL_FALLBACK")
    assert _refusals(declaration, shipped=frozenset({"neutral-signin"})) == [
        "agent kind neutral: signin_fallback_setting NEUTRAL_FALLBACK is not declared by its item"
    ]


def test_a_fallback_setting_its_item_declares_and_the_declaration_does_not_name_is_refused() -> None:
    declaration = _Declaration(signin_connector="neutral-signin")
    assert _refusals(declaration, shipped=frozenset({"neutral-signin"}), item_fallback="NEUTRAL_FALLBACK") == [
        "agent kind neutral: its item declares signin_fallback_setting NEUTRAL_FALLBACK, "
        "which the kind's signin_fallback_setting does not name"
    ]


def test_a_fallback_setting_its_item_declares_otherwise_is_refused_both_ways() -> None:
    declaration = _Declaration(signin_connector="neutral-signin", signin_fallback_setting="NEUTRAL_FALLBACK")
    assert _refusals(declaration, shipped=frozenset({"neutral-signin"}), item_fallback="NEUTRAL_OTHER") == [
        "agent kind neutral: signin_fallback_setting NEUTRAL_FALLBACK is not declared by its item",
        "agent kind neutral: its item declares signin_fallback_setting NEUTRAL_OTHER, "
        "which the kind's signin_fallback_setting does not name",
    ]


@pytest.mark.parametrize(
    ("declaration", "refusal"),
    [
        (
            _Declaration(connections_setting=_connections("NEUTRAL_KEY"), signin_connector="neutral_signin"),
            "agent kind neutral: NEUTRAL_KEY is both a credential setting and its connections setting",
        ),
        (
            _Declaration(signin_connector="neutral_signin", signin_fallback_setting="NEUTRAL_KEY"),
            "agent kind neutral: NEUTRAL_KEY is both a credential setting and its sign-in fall-back",
        ),
        (
            _Declaration(
                connections_setting=_connections("NEUTRAL_SHARED"),
                signin_connector="neutral_signin",
                signin_fallback_setting="NEUTRAL_SHARED",
            ),
            "agent kind neutral: NEUTRAL_SHARED is both its connections setting and its sign-in fall-back",
        ),
    ],
)
def test_a_setting_named_in_two_roles_is_refused(declaration: _Declaration, refusal: str) -> None:
    shipped = frozenset({"neutral_signin"})
    assert _refusals(declaration, shipped=shipped, item_fallback=declaration.signin_fallback_setting) == [refusal]


def test_a_credential_setting_named_twice_holds_one_role() -> None:
    assert _refusals(_Declaration(credential_settings=["NEUTRAL_KEY", "NEUTRAL_KEY"])) == []


@pytest.mark.parametrize("path", ["/workspace/skills", "../skills", "skills/../../etc", ""])
def test_a_skills_path_outside_the_workspace_is_refused(path: str) -> None:
    assert _refusals(_Declaration(skills_path=path)) == [
        f"agent kind neutral: skills_path {path} is not a directory inside /workspace"
    ]


def test_every_refusal_of_one_declaration_and_its_item_is_named() -> None:
    declaration = _Declaration(signin_connector="elsewhere", signin_fallback_setting="NEUTRAL_KEY", skills_path="/x")
    assert _refusals(declaration) == [
        "agent kind neutral: signin_connector elsewhere names no connector its item ships",
        "agent kind neutral: signin_fallback_setting NEUTRAL_KEY is not declared by its item",
        "agent kind neutral: NEUTRAL_KEY is both a credential setting and its sign-in fall-back",
        "agent kind neutral: skills_path /x is not a directory inside /workspace",
    ]


def test_a_fallback_setting_with_no_signin_connector_its_item_declaring_none_meets_both_refusals() -> None:
    declaration = _Declaration(credential_settings=[], signin_fallback_setting="NEUTRAL_FALLBACK")
    assert _refusals(declaration) == [
        "agent kind neutral: signin_fallback_setting NEUTRAL_FALLBACK names no signin_connector",
        "agent kind neutral: signin_fallback_setting NEUTRAL_FALLBACK is not declared by its item",
    ]
