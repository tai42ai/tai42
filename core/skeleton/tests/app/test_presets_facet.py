"""The in-process preset create / save-version facet doors (``app.presets.create`` /
``app.presets.save_version``).

These drive the facet over the REAL engine + the true ``PostgresVersionedStore`` /
``PresetStoreView`` on the stateful fake Postgres (the ``versioning_pg`` fixture) and the real
``PresetManager`` — so the in-process door runs the identical content path (name
pre-checks, write validators, input-schema support) and returns the same record view
as the HTTP door, proven by comparing the two doors' outputs for one input.
"""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.media_formats import ConversionLine
from tai42_contract.presets.errors import PresetNotFoundError

from tai42_skeleton.app import instance
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.routers import presets as router

from .._fakes.mcp_surface import presets_and_tools_removed_after
from .._http_requests import json_request
from .._http_responses import response_data

pytestmark = [
    pytest.mark.usefixtures("door_context"),
    pytest.mark.usefixtures(presets_and_tools_removed_after.__name__),
    pytest.mark.usefixtures("ownership_gate_off"),
]


_MANIFEST = {
    "extensions_modules": ["tests.presets._ext_fixtures"],
    "tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["weather", "echo"]}],
}


def _manifest() -> Manifest:
    return Manifest.model_validate(_MANIFEST)


# -- create ------------------------------------------------------------------


@pytest.mark.usefixtures("as_the_platform")
def test_create_persists_and_registers(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            view = await instance.app.presets.create("fp", "weather", "d", {"units": "imperial"})
            assert view["name"] == "fp"
            assert view["active_version"] == 1
            assert view["conflicted"] is False
            assert "fanout" in view
            # The binding serves the baked kwargs — created AND registered.
            assert await instance.app.tools.run_tool("fp", {"city": "x"}) == {
                "city": "x",
                "units": "imperial",
            }

    asyncio.run(run())


def test_create_runs_write_validator_like_http_door(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):

            async def validator(name, body):
                return ["weather rejects this"]

            instance.app.presets.register_write_validator("weather", validator)
            with pytest.raises(BadRequestError) as exc_info:
                await instance.app.presets.create("fp", "weather", "d", {"units": "v"})
            assert exc_info.value.message == "weather rejects this"
            # A rejected create persisted no row.
            with pytest.raises(PresetNotFoundError):
                await instance.app.presets.store.get_preset("fp")

    asyncio.run(run())


def test_create_consults_input_schema_support(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            # ``weather`` registers no input-schema support, so an input_schema is the
            # same loud 400 the HTTP door raises, and no row persists.
            with pytest.raises(BadRequestError) as exc_info:
                await instance.app.presets.create("fp", "weather", "d", {"units": "v"}, input_schema={"type": "object"})
            assert "input_schema" in exc_info.value.message
            with pytest.raises(PresetNotFoundError):
                await instance.app.presets.store.get_preset("fp")

    asyncio.run(run())


def test_create_response_shape_equals_http_door(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            http_view = response_data(
                await router.create_preset(
                    json_request(
                        "POST",
                        "/api/presets",
                        body={"name": "rp", "base_tool": "weather", "description": "d", "fixed_kwargs": {"units": "v"}},
                    )
                )
            )
            facet_view = await instance.app.presets.create("fp", "weather", "d", {"units": "v"})
            assert set(facet_view) == set(http_view)
            # Every field but the identity is identical for the identical input.
            assert {k: v for k, v in facet_view.items() if k != "name"} == {
                k: v for k, v in http_view.items() if k != "name"
            }

    asyncio.run(run())


# -- save_version ------------------------------------------------------------


@pytest.mark.usefixtures("as_the_platform")
def test_save_version_creates_new_active_keeping_earlier(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await instance.app.presets.create("fp", "weather", "d", {"units": "v1"})
            row = await instance.app.presets.save_version("fp", fixed_kwargs={"units": "v2"})
            assert row["version"] == 2
            assert "fanout" in row
            # The new version is active and serves the new kwargs.
            assert await instance.app.tools.run_tool("fp", {"city": "x"}) == {"city": "x", "units": "v2"}
            # Version 1 is kept as history.
            versions = await instance.app.presets.store.list_versions("fp")
            assert sorted(v.version for v in versions) == [1, 2]

    asyncio.run(run())


def test_save_version_response_shape_equals_http_door(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await instance.app.presets.create("fp", "weather", "d", {"units": "v1"})
            facet_row = await instance.app.presets.save_version("fp", fixed_kwargs={"units": "v2"})
            http_row = response_data(
                await router.save_version(
                    json_request(
                        "POST",
                        "/api/presets/fp/versions",
                        name="fp",
                        body={"fixed_kwargs": {"units": "v3"}},
                    )
                )
            )
            assert set(facet_row) == set(http_row)

    asyncio.run(run())


def test_save_version_keeps_the_output_schema_until_one_is_provided(versioning_pg) -> None:
    first = {"type": "object", "properties": {"x": {"type": "string"}}}
    second = {"type": "object", "properties": {"y": {"type": "integer"}}}

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            presets = instance.app.presets
            await presets.create("fp", "weather", "d", {"units": "v1"}, output_schema=first)

            async def saved(**given) -> object:
                await presets.save_version("fp", **given)
                return (await presets.store.get_active_body("fp")).output_schema

            assert await saved(output_schema=second) == first
            assert await saved(output_schema=second, output_schema_provided=True) == second
            assert await saved(output_schema=None, output_schema_provided=True) is None

    asyncio.run(run())


def test_save_version_absent_name_raises(versioning_pg) -> None:
    from tai42_contract.ownership import RecordOutOfReachError

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            with pytest.raises(RecordOutOfReachError, match=r"^preset nope is not yours or does not exist$"):
                await instance.app.presets.save_version("nope", fixed_kwargs={"units": "v"})

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_the_conversions_are_created_carried_replaced_and_cleared(versioning_pg) -> None:
    pdf = ConversionLine(from_format="application/pdf", to_format="text/plain")
    csv = ConversionLine(from_format="text/csv", to_format="text/plain")

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            presets = instance.app.presets
            view = await presets.create("fp", "weather", "d", {"units": "v1"}, conversions=[pdf])
            assert view["conversions"] == [pdf.model_dump()]

            async def saved(**given) -> object:
                row = await presets.save_version("fp", **given)
                return row["body"]["conversions"]

            assert await saved(fixed_kwargs={"units": "v2"}) == [pdf.model_dump()]
            assert await saved(conversions=[csv]) == [csv.model_dump()]
            assert await saved(conversions=[]) == []

    asyncio.run(run())
