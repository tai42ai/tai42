"""``PresetManager.register`` binds a runnable tool, rejects a baked key, serves
secret and non-secret preset dispatch, validates output schemas, and exposes a
versioned preset's typed schema."""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.media_formats import ConversionLine

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.binding.preset_tool import PresetTool
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError

from ._manager_fixtures import FakeVersioningPg, _create_versioned, _manifest

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "door_context", "as_the_platform")


def test_register_binds_runnable_tool_and_rejects_baked_key(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            await mgr.register("paris", "weather", {"units": "imperial"}, [], "Paris weather")

            assert "paris" in await app.tools.get_tools()
            # The baked value is served as a fixed constant...
            assert await app.tools.run_tool("paris", {"city": "paris"}) == {"city": "paris", "units": "imperial"}
            # ...and a caller that passes the baked key is REJECTED, never overriding it.
            with pytest.raises(ToolArgumentsRefusedError, match=r": unknown field units$"):
                await app.tools.run_tool("paris", {"city": "paris", "units": "metric"})
            # ``register`` binds the live tool only — it never writes a preset row
            # (boot seeds the default role documents, a different kind).
            assert [d for d in versioning_pg.documents if d["kind"] == "preset"] == []

    asyncio.run(run())


_SECRET_MANIFEST = {
    "extensions_modules": ["tests.presets._ext_fixtures"],
    "tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["weather", "echo", "vault"]}],
}


def _secret_manifest() -> Manifest:
    return Manifest.model_validate(_SECRET_MANIFEST)


def test_secret_preset_dispatch_returns_wrapper_intact_to_the_seam(versioning_pg: FakeVersioningPg):
    # A PRESET over a secret-returning tool run by name through the in-process seam
    # returns the value with its SecretValue wrapper INTACT. This
    # is the seam every recorder/adapter masks (and the sync door reveals): its mask
    # is a real transform here, not a no-op over already-revealed plaintext.
    from tai42_contract.secrets import SecretValue, contains_secrets

    async def run():
        async with app.app_context(_secret_manifest()):
            await app.preset_manager.register("acme_vault", "vault", {"account": "acme"}, [], "Acme vault")
            result = await app.tools.run_tool("acme_vault", {})
            assert result["account"] == "acme"
            assert isinstance(result["token"], SecretValue)
            assert contains_secrets(result) is True

    asyncio.run(run())


def test_a_preset_over_a_tool_without_secrets_answers_what_the_tool_answers(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_secret_manifest()):
            mgr = app.preset_manager
            await mgr.register("paris", "weather", {"units": "imperial"}, [], "Paris weather")
            await mgr.register("shout", "echo", {}, [], "Echo")

            assert await app.tools.run_tool("paris", {"city": "x"}) == {"city": "x", "units": "imperial"}
            assert await app.tools.run_tool("shout", {"text": "hi"}) == "hi"

    asyncio.run(run())


def test_secret_preset_output_schema_validates_revealed_value(versioning_pg: FakeVersioningPg):
    # A preset over a secret tool whose output_schema constrains the secret field to a
    # pattern the REAL value satisfies (``^tok-``) but the ``[secret]`` placeholder does
    # not: the guard validates the REVEALED value, so dispatch succeeds and the wrapper
    # rides out intact. Validating the masked projection would false-reject the placeholder.
    from tai42_contract.secrets import SecretValue, contains_secrets

    schema = {
        "type": "object",
        "properties": {"account": {"type": "string"}, "token": {"type": "string", "pattern": "^tok-"}},
        "required": ["account", "token"],
    }

    async def run():
        async with app.app_context(_secret_manifest()):
            await app.preset_manager.register(
                "acme_vault", "vault", {"account": "acme"}, [], "Acme vault", output_schema=schema
            )
            result = await app.tools.run_tool("acme_vault", {})
            assert result["account"] == "acme"
            assert isinstance(result["token"], SecretValue)
            assert contains_secrets(result) is True

    asyncio.run(run())


def test_secret_preset_output_schema_rejects_when_real_value_violates(versioning_pg: FakeVersioningPg):
    # The output_schema demands ``minLength: 6`` on the secret field. The REAL token
    # ``tok-x`` (5 chars) VIOLATES it while the ``[secret]`` placeholder (8 chars)
    # SATISFIES it: the guard judges the real value and refuses the call, naming the
    # path and the broken rule only, never the value, and chaining nothing.
    from fastmcp.exceptions import ToolError

    schema = {
        "type": "object",
        "properties": {"account": {"type": "string"}, "token": {"type": "string", "minLength": 6}},
        "required": ["account", "token"],
    }

    async def run():
        async with app.app_context(_secret_manifest()):
            await app.preset_manager.register(
                "x_vault", "vault", {"account": "x"}, [], "Short vault", output_schema=schema
            )
            with pytest.raises(ToolError) as caught:
                await app.tools.run_tool("x_vault", {})

            exc = caught.value
            assert str(exc) == (
                "preset 'x_vault' output does not match its output_schema: value does not match schema at "
                "$.token: breaks the schema's 'minLength' rule: 6 (the value is not shown)"
            )
            assert "tok-x" not in str(exc)
            assert "tok-x" not in repr(exc)
            assert exc.__cause__ is None
            assert exc.__context__ is None

    asyncio.run(run())


def test_non_secret_preset_output_schema_validates_structured_content(versioning_pg: FakeVersioningPg):
    # The output schema judges the answer of a preset over a tool without secrets: a conforming
    # one passes and a violating one is refused loudly, quoting the instance.
    from fastmcp.exceptions import ToolError

    conforming = {
        "type": "object",
        "properties": {"city": {"type": "string"}, "units": {"type": "string"}},
        "required": ["city", "units"],
    }
    violating = {
        "type": "object",
        "properties": {"city": {"type": "string"}, "units": {"type": "string", "maxLength": 2}},
        "required": ["city", "units"],
    }

    async def run():
        async with app.app_context(_secret_manifest()):
            mgr = app.preset_manager
            await mgr.register("p_ok", "weather", {"units": "imperial"}, [], "ok", output_schema=conforming)
            assert await app.tools.run_tool("p_ok", {"city": "x"}) == {"city": "x", "units": "imperial"}

            await mgr.register("p_bad", "weather", {"units": "imperial"}, [], "bad", output_schema=violating)
            with pytest.raises(ToolError) as caught:
                await app.tools.run_tool("p_bad", {"city": "x"})
            assert str(caught.value).startswith("preset 'p_bad' output does not match its output_schema: ")
            assert "imperial" in str(caught.value)

    asyncio.run(run())


def test_versioned_preset_runnable_and_typed_schema(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            await _create_versioned("wv", "weather", {"units": "imperial"}, [])
            assert await app.tools.run_tool("wv", {"city": "x"}) == {"city": "x", "units": "imperial"}

            # The baked key is HIDDEN from the exposed schema; the remaining arg
            # keeps its real typed schema (name + type), not one opaque blob.
            tool = await app.tools.get_tool("wv")
            props = tool.parameters.get("properties", {})
            assert "units" not in props
            assert props["city"]["type"] == "string"

    asyncio.run(run())


def test_the_live_tool_holds_the_conversions_of_the_active_version(versioning_pg: FakeVersioningPg):
    lines = [ConversionLine(from_format="application/pdf", to_format="text/plain")]

    async def held() -> list[ConversionLine]:
        tool = await app.tools.get_tool("paris")
        assert isinstance(tool, PresetTool)
        return tool.conversions

    async def run():
        async with app.app_context(_manifest()):
            await _create_versioned("paris", "weather", {}, [])
            assert await held() == []
            await app.presets.store.save_version("paris", conversions=lines)
            await app.preset_manager.reload("paris")
            assert await held() == lines
            await app.preset_manager.remove("paris")
            await app.preset_manager.register("paris", "weather", {}, [], conversions=lines)
            assert await held() == lines

    asyncio.run(run())
