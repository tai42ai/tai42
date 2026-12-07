"""Oracles for the dry-run validate door: create-mode and version-mode verdict
branches, the write-validator verdict, and the referees store-less 404."""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.ownership import RecordOutOfReachError

from tai42_skeleton.app import instance
from tai42_skeleton.operations import presets as preset_ops

from .conftest import _create, _manifest

# -- validate: create-mode verdict branches ----------------------------------


def test_validate_create_invalid_name_verdict(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            data = await preset_ops.validate_preset(name="bad/name", base_tool="weather")
            assert data["valid"] is False
            assert "invalid preset name" in data["error"]

    asyncio.run(run())


def test_validate_create_quarantined_verdict(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            # A quarantined name whose stored record does not resolve to an active body
            # (create-mode) yields the quarantine verdict.
            instance.app.preset_manager._quarantine["qname"] = "occupied"
            data = await preset_ops.validate_preset(name="qname", base_tool="weather")
            assert data["valid"] is False
            assert "quarantined preset" in data["error"]

    asyncio.run(run())


def test_validate_create_agent_name_collision_verdict(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            monkeypatch.setattr(preset_ops, "_agent_tool_names", lambda: {"agentic"})
            data = await preset_ops.validate_preset(name="agentic", base_tool="weather")
            assert data["valid"] is False
            assert "agent tool name" in data["error"]

    asyncio.run(run())


def test_validate_create_base_is_preset_verdict(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("basep", fixed_kwargs={"units": "v"})
            data = await preset_ops.validate_preset(name="onbasep", base_tool="basep")
            assert data["valid"] is False
            assert "is itself a preset" in data["error"]

    asyncio.run(run())


def test_validate_create_authoring_error_verdict(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            # An agent base baking a field the agent does not honor — the create-mode
            # authoring gate returns an invalid verdict.
            data = await preset_ops.validate_preset(
                name="newauth", base_tool="locked_agent", fixed_kwargs={"unhonored": 1}
            )
            assert data["valid"] is False
            assert data["error"]

    asyncio.run(run())


# -- validate: version-mode authoring error ----------------------------------


def test_validate_version_authoring_error(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            # An authored agent whose new ``fixed_kwargs`` bakes a field the agent does
            # not honor: the version-mode validate runs the full authoring gate.
            await _create("va", base_tool="locked_agent", fixed_kwargs={"secret_config": {"a": 1}})
            data = await preset_ops.validate_preset(name="va", fixed_kwargs={"unhonored": 1})
            assert data["valid"] is False
            assert data["error"]

    asyncio.run(run())


# -- validate: write-validator verdict ---------------------------------------


def test_validate_verdict_carries_write_validator_issues(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):

            async def validator(body):
                return ["draft would be rejected"]

            instance.app.presets.register_write_validator("weather", validator)
            data = await preset_ops.validate_preset(name="w", base_tool="weather", fixed_kwargs={"units": "v"})
            assert data["valid"] is False
            assert data["error"] == "draft would be rejected"

    asyncio.run(run())


def test_validate_create_write_validator_sees_the_state_binding(versioning_pg) -> None:
    # The dry-run write validator must judge the SAME body create's does — state_binding included.
    # Otherwise a base tool whose validator inspects the binding blesses a draft at validate that
    # create would 400.
    from tai42_contract.states import StateAttach, StateBinding
    from tai42_contract.template import TemplatedText

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            seen: dict[str, object] = {}

            async def validator(body):
                seen["state_binding"] = body.state_binding
                return []

            instance.app.presets.register_write_validator("weather", validator)
            binding = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(content=".x"))])
            await preset_ops.validate_preset(
                name="w",
                base_tool="weather",
                fixed_kwargs={"units": "v"},
                state_binding_present=True,
                state_binding_value=binding.model_dump(mode="json"),
            )
            assert seen["state_binding"] is not None

    asyncio.run(run())


# -- referees: store-less 404 ------------------------------------------------


def test_referees_store_less_404(monkeypatch) -> None:
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            with pytest.raises(RecordOutOfReachError, match=r"^preset nope is not yours or does not exist$"):
                await preset_ops.preset_referees(name="nope", action="rename")

    asyncio.run(run())


def test_validate_create_reports_an_empty_combo_as_the_body_rule_verdict(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            for extensions in ([[]], [["exta"], []]):
                data = await preset_ops.validate_preset(
                    name="drafted", base_tool="weather", extensions_present=True, extensions_value=extensions
                )
                assert data["valid"] is False
                assert data["error"].startswith("invalid preset body: extensions.")
                assert data["error"].endswith(
                    "Value error, an extension combo must not be empty; a combo names at least one extension"
                )

    asyncio.run(run())


def test_validate_create_reports_a_malformed_element_as_the_body_rule_verdict(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            data = await preset_ops.validate_preset(
                name="drafted", base_tool="weather", extensions_present=True, extensions_value=[[5]]
            )
            assert data == {
                "valid": False,
                "error": "invalid preset body: extensions.0: Value error, an extension element is a non-empty "
                "extension name or a {'name', 'config'} mapping",
            }

    asyncio.run(run())


def test_validate_create_passes_a_draft_that_omits_its_description(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            data = await preset_ops.validate_preset(name="drafted", base_tool="weather", fixed_kwargs={"units": "v"})
            assert data == {"valid": True, "error": None}

    asyncio.run(run())


def test_validate_create_reports_an_explicit_blank_description_as_the_body_rule_verdict(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            data = await preset_ops.validate_preset(
                name="drafted", base_tool="weather", description="", fixed_kwargs={"units": "v"}
            )
            assert data == {"valid": False, "error": "a preset description must not be empty"}

    asyncio.run(run())


def test_validate_version_reports_a_blank_description_as_the_body_rule_verdict(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("ver", fixed_kwargs={"units": "v"})
            data = await preset_ops.validate_preset(name="ver", description="  ")
            assert data == {"valid": False, "error": "a preset description must not be empty"}

    asyncio.run(run())
