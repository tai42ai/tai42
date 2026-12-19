"""Authored-agent skeleton surface — the authoring validation layered on ``POST /api/presets``.

Every case drives the real engine + store inside a live ``app.app_context`` (the
``test_presets`` harness) with FAKE agents registered through the manifest
``agents:`` section: a spec-runnable ``authorable_agent`` (its ``from_tool_input``
renames ``system_prompt`` -> ``system_message``), a non-authorable ``role_agent``,
an ``aliased_agent`` whose ``tool_name`` differs from its registration name, and a
``locked_agent`` (not spec-runnable, declaring ``secret_config`` in
``preset_bakeable_fields``). No concrete agent implementation is referenced — the
surface binds to the contract only.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any, cast

import pytest
from starlette.requests import Request
from starlette.responses import Response
from tai42_contract.states import StateContext

from tai42_skeleton.app import instance
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import presets as preset_ops
from tai42_skeleton.routers import presets as presets_router
from tai42_skeleton.states.context import state_context
from tai42_skeleton.tools.binding.errors import ToolArgumentsRefusedError

from .._fakes.mcp_surface import presets_and_tools_removed_after
from .._http_requests import json_request
from .._http_responses import response_data, response_error
from ._boot_seed_documents import non_boot_documents

pytestmark = [
    pytest.mark.usefixtures(presets_and_tools_removed_after.__name__),
    pytest.mark.usefixtures("ownership_gate_off"),
]


_MANIFEST = {
    "extensions_modules": ["tests.presets._ext_fixtures"],
    "tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["weather", "echo"]}],
    "agents": [
        {
            "title": "ag",
            "module": "tests.routers._authoring_fixtures",
            "include": ["authorable_agent", "role_agent", "aliased_agent", "locked_agent", "config_agent"],
        }
    ],
}


def _manifest() -> Manifest:
    return Manifest.model_validate(_MANIFEST)


# -- fixtures (mirror the presets-router harness) ----------------------------


@pytest.fixture(autouse=True)
def _entered_through_the_presets_door(as_the_platform: None) -> Iterator[None]:
    """The presets door's context, as its route's entry deposits it: the authoring and its runs start there."""
    with state_context(StateContext(door=presets_router.API_PRESETS_DOOR.name, candidates=None, thread=None)):
        yield


# -- authoring helpers -------------------------------------------------------


async def _author(name: str, *, base_tool: str = "authorable_agent", **over: Any) -> Response:
    # ``description`` is required non-empty on the create/author door; supply a
    # default so the authoring cases need not repeat it (an explicit ``description=``
    # in ``over`` still wins).
    body = {"name": name, "base_tool": base_tool, "description": "an authored agent"}
    body.update(over)
    return await presets_router.create_preset(json_request("POST", "/api/presets", body=body))


# -- authoring validation (over POST /api/presets) ---------------------------


def test_author_over_non_spec_runnable_agent_baking_undeclared_field_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # ``role_agent`` is not spec_runnable and declares no preset_bakeable_fields,
            # so baking any existing field (``text``) is rejected as not preset-bakeable —
            # the per-field honored gate, naming the field and the declaration.
            resp = await _author("authored", base_tool="role_agent", fixed_kwargs={"text": "x"})
            assert resp.status_code == 400
            err = response_error(resp)
            assert "text" in err
            assert "preset_bakeable_fields" in err

    asyncio.run(run())


def test_author_empty_fixed_kwargs_over_non_spec_runnable_succeeds(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # A rename/description wrapper over a non-spec_runnable agent bakes nothing,
            # so there is nothing to gate — it now creates successfully.
            resp = await _author("wrapper", base_tool="role_agent", fixed_kwargs={})
            assert resp.status_code == 200, response_error(resp)

    asyncio.run(run())


def test_author_over_locked_agent_bakes_declared_field(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await _author("locked", base_tool="locked_agent", fixed_kwargs={"secret_config": {"key": "v"}})
            assert resp.status_code == 200, response_error(resp)

            # The baked field is HIDDEN in the exposed tool schema.
            tools = await instance.app.tools.get_tools()
            schema = tools["locked"].to_mcp_tool().model_dump()["inputSchema"]
            assert "secret_config" not in schema.get("properties", {})

            # Running forwards the baked value into the agent's recorded kwargs.
            await instance.app.tools.run_tool("locked", {"user_message": "hi"})
            agent = instance.app.agents.get_agent("locked_agent")
            assert cast(Any, agent).received_kwargs["secret_config"] == {"key": "v"}

            # A caller that passes the baked field at run is refused by name: the baked constant is
            # hidden from the schema and not overridable.
            with pytest.raises(ToolArgumentsRefusedError, match="unknown field secret_config"):
                await instance.app.tools.run_tool("locked", {"user_message": "hi", "secret_config": {"x": 1}})

    asyncio.run(run())


def test_author_over_locked_agent_baking_undeclared_field_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # ``user_message`` is an existing ToolInput field but NOT declared bakeable.
            resp = await _author("locked", base_tool="locked_agent", fixed_kwargs={"user_message": "x"})
            assert resp.status_code == 400
            err = response_error(resp)
            assert "user_message" in err
            assert "preset_bakeable_fields" in err

    asyncio.run(run())


def test_author_unknown_fixed_kwargs_field_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await _author("authored", fixed_kwargs={"bogus": 1})
            assert resp.status_code == 400
            assert "bogus" in response_error(resp)

    asyncio.run(run())


def test_author_type_invalid_fixed_kwargs_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await _author("authored", fixed_kwargs={"count": "not-an-int"})
            assert resp.status_code == 400
            assert "count" in response_error(resp)

    asyncio.run(run())


def test_author_constraint_violated_fixed_kwargs_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # ``bounded`` is typed ``int`` with a ``ge=0`` constraint that lives in the
            # field metadata; a negative value is the right TYPE but violates the
            # constraint, so authoring must reject it (not just type-check the value).
            resp = await _author("authored", fixed_kwargs={"bounded": -1})
            assert resp.status_code == 400
            assert "bounded" in response_error(resp)

    asyncio.run(run())


def test_author_unknown_tool_name_reference_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await _author("authored", fixed_kwargs={"tool_names": ["echo", "ghost"]})
            assert resp.status_code == 400
            assert "ghost" in response_error(resp)

    asyncio.run(run())


def test_author_unknown_preset_base_reference_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await _author(
                "authored",
                fixed_kwargs={"presets": [{"name": "p", "base_tool": "nope", "fixed_kwargs": {}, "description": "p"}]},
            )
            assert resp.status_code == 400
            assert "nope" in response_error(resp)

    asyncio.run(run())


def test_author_preset_typed_base_reference_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # A stored preset over ``weather`` — an inline presets entry may NOT point
            # its base_tool at another preset (the flat-preset rule).
            resp0 = await presets_router.create_preset(
                json_request(
                    "POST",
                    "/api/presets",
                    body={
                        "name": "basep",
                        "base_tool": "weather",
                        "fixed_kwargs": {"units": "v"},
                        "description": "base preset",
                    },
                )
            )
            assert resp0.status_code == 200, response_error(resp0)
            resp = await _author(
                "authored",
                fixed_kwargs={"presets": [{"name": "p", "base_tool": "basep", "fixed_kwargs": {}, "description": "p"}]},
            )
            assert resp.status_code == 400
            assert "itself a preset" in response_error(resp)

    asyncio.run(run())


def test_author_preset_branch_base_reference_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # A stored preset with an extension combo binds the ``basep_exta`` branch. An inline
            # presets entry may NOT point its base_tool at a tool derived from a preset either.
            resp0 = await presets_router.create_preset(
                json_request(
                    "POST",
                    "/api/presets",
                    body={
                        "name": "basep",
                        "base_tool": "weather",
                        "fixed_kwargs": {"units": "v"},
                        "description": "base preset",
                        "extensions": [["exta"]],
                    },
                )
            )
            assert resp0.status_code == 200, response_error(resp0)
            resp = await _author(
                "authored",
                fixed_kwargs={
                    "presets": [{"name": "p", "base_tool": "basep_exta", "fixed_kwargs": {}, "description": "p"}]
                },
            )
            assert resp.status_code == 400
            assert (
                response_error(resp) == "fixed_kwargs.presets[0] base tool 'basep_exta' is derived from preset 'basep'"
            )

    asyncio.run(run())


def test_author_nested_subagent_unknown_reference_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # A bad reference nested two levels deep must still be caught.
            resp = await _author(
                "authored",
                fixed_kwargs={
                    "subagents": [
                        {
                            "name": "outer",
                            "tool_names": ["echo"],
                            "subagents": [{"name": "inner", "tool_names": ["ghost"]}],
                        }
                    ]
                },
            )
            assert resp.status_code == 400
            assert "ghost" in response_error(resp)

    asyncio.run(run())


def test_author_valid_spec_registers_and_runs_as_tool(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            resp = await _author(
                "authored",
                fixed_kwargs={
                    "system_prompt": "you are helpful",
                    "tool_names": ["echo", "weather"],
                    "presets": [{"name": "p", "base_tool": "echo", "fixed_kwargs": {}, "description": "p"}],
                    "subagents": [{"name": "sub", "tool_names": ["echo"]}],
                },
            )
            assert resp.status_code == 200, response_error(resp)
            # The authored agent is a registered tool — runnable via the tool face,
            # with the baked system_prompt mapped to system_message through run.
            result = await instance.app.tools.run_tool("authored", {"user_message": "hi"})
            assert result == "system=you are helpful"

    asyncio.run(run())


# -- name-collision guard union ----------------------------------------------


def test_author_name_collides_with_registration_name_409(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # ``role_agent`` is a registered agent whose run tool binds under that
            # name — a bound tool, so the existing tool-collision guard fires.
            resp = await _author("role_agent")
            assert resp.status_code == 409

    asyncio.run(run())


def test_author_name_collides_with_differing_tool_name_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # ``aliased_tool_name`` is NOT a bound tool (the run tool binds under the
            # registration name ``aliased_agent``), so only the agent-tool-name guard
            # catches it.
            assert "aliased_tool_name" not in await instance.app.tools.get_tools()
            resp = await _author("aliased_tool_name")
            assert resp.status_code == 400
            assert "agent tool name" in response_error(resp)

    asyncio.run(run())


# -- emit reuse (the shared preset create/delete routes, no second emit) -----


def test_author_create_and_delete_emit_exactly_once_each(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _author("authored", fixed_kwargs={"system_prompt": "s"})
            assert emit == ["tool"]  # create fires exactly one
            emit.clear()
            resp = await presets_router.delete_preset(json_request("DELETE", "/api/presets/authored", name="authored"))
            assert resp.status_code == 200
            assert emit == ["tool"]  # delete fires exactly one — no second emit anywhere

    asyncio.run(run())


def test_author_bad_extension_rejected_before_write_emits_nothing(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # A valid spec but an unknown extension combo is rejected BEFORE any
            # store write (validate-then-commit): a 400, nothing persisted, no emit.
            resp = await _author("authored", fixed_kwargs={"system_prompt": "s"}, extensions=[["ghost_ext"]])
            assert resp.status_code == 400
            assert "ghost_ext" in response_error(resp)
            assert non_boot_documents(versioning_pg) == []
            assert "authored" not in await instance.app.tools.get_tools()
            assert emit == []

    asyncio.run(run())


def test_author_save_version_runs_authoring_validation_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _author("authored", fixed_kwargs={"system_prompt": "v1"})
            emit.clear()
            # A save-version edit on an authored agent runs the SAME authoring
            # validation create runs (over the carried-forward base tool): an unknown
            # ``fixed_kwargs`` field is a 400 that commits no new version.
            resp = await presets_router.save_version(
                json_request(
                    "POST", "/api/presets/authored/versions", name="authored", body={"fixed_kwargs": {"bogus": 1}}
                )
            )
            assert resp.status_code == 400
            assert "bogus" in response_error(resp)
            versions = response_data(
                await presets_router.list_versions(
                    json_request("GET", "/api/presets/authored/versions", name="authored")
                )
            )
            assert [v["version"] for v in versions] == [1]  # nothing committed
            assert emit == []

    asyncio.run(run())


def _save_locked_version(body: dict[str, Any]) -> Request:
    return json_request("POST", "/api/presets/locked/versions", name="locked", body=body)


def test_locked_agent_save_version_gate_rejects_bad_edits(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _author("locked", base_tool="locked_agent", fixed_kwargs={"secret_config": {"a": 1}})

            # Undeclared existing field -> the per-field honored gate rejects it.
            resp = await presets_router.save_version(_save_locked_version({"fixed_kwargs": {"user_message": "x"}}))
            assert resp.status_code == 400
            assert "user_message" in response_error(resp)
            assert "preset_bakeable_fields" in response_error(resp)

            # Unknown field.
            resp = await presets_router.save_version(_save_locked_version({"fixed_kwargs": {"bogus": 1}}))
            assert resp.status_code == 400
            assert "bogus" in response_error(resp)

            # Type-invalid declared field (``secret_config`` is a dict).
            resp = await presets_router.save_version(_save_locked_version({"fixed_kwargs": {"secret_config": "nope"}}))
            assert resp.status_code == 400
            assert "secret_config" in response_error(resp)

            # Nothing committed — still only version 1.
            versions = response_data(
                await presets_router.list_versions(json_request("GET", "/api/presets/locked/versions", name="locked"))
            )
            assert [v["version"] for v in versions] == [1]

    asyncio.run(run())


def test_locked_agent_save_version_valid_edit_reaches_agent(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _author("locked", base_tool="locked_agent", fixed_kwargs={"secret_config": {"v": 1}})
            resp = await presets_router.save_version(
                _save_locked_version({"fixed_kwargs": {"secret_config": {"v": 2}}})
            )
            assert resp.status_code == 200, response_error(resp)
            await instance.app.preset_manager.reload("locked")
            # The new baked value reaches the agent on the next run.
            await instance.app.tools.run_tool("locked", {"user_message": "hi"})
            agent = instance.app.agents.get_agent("locked_agent")
            assert cast(Any, agent).received_kwargs["secret_config"] == {"v": 2}

    asyncio.run(run())


def test_locked_agent_save_version_description_only_skips_gate(versioning_pg, emit, monkeypatch):
    async def run():
        async with instance.app.app_context(_manifest()):
            await _author("locked", base_tool="locked_agent", fixed_kwargs={"secret_config": {"a": 1}})

            # A description-only edit (no ``fixed_kwargs`` in the body) must never invoke
            # the authoring gate — pin it with a spy over ``_agent_authoring_error``. The
            # gate lives on the operation, so the seam is spied there.
            calls: list[str] = []
            real = preset_ops._agent_authoring_error

            async def spy(base_tool: str, fixed_kwargs: dict[str, Any]) -> str | None:
                calls.append(base_tool)
                return await real(base_tool, fixed_kwargs)

            monkeypatch.setattr(preset_ops, "_agent_authoring_error", spy)
            resp = await presets_router.save_version(_save_locked_version({"description": "blue"}))
            assert resp.status_code == 200, response_error(resp)
            assert calls == []

    asyncio.run(run())


# -- authoring spec-reference validation -------------------------------------


def test_author_invalid_preset_spec_reference_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # An inline ``presets`` entry that is not a valid ``PresetSpec`` (missing the
            # required ``base_tool``) is a loud author-time 400, never a silent drop.
            resp = await _author("authored", fixed_kwargs={"presets": [{"name": "p"}]})
            assert resp.status_code == 400
            assert "not a valid preset spec" in response_error(resp)

    asyncio.run(run())


def test_author_inline_preset_empty_description_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # An inline ``presets`` entry becomes a bound tool whose docstring IS its
            # description, fed verbatim to the LLM — an empty one is a behavioral defect
            # refused loudly at authoring, exactly as the create door refuses it.
            resp = await _author(
                "authored",
                fixed_kwargs={"presets": [{"name": "p", "base_tool": "echo", "fixed_kwargs": {}, "description": ""}]},
            )
            assert resp.status_code == 400
            assert "description must not be empty" in response_error(resp)

    asyncio.run(run())


def test_author_nested_malformed_references_400(versioning_pg, emit):
    async def run():
        async with instance.app.app_context(_manifest()):
            # These malformed shapes are nested INSIDE a subagent spec, so they pass the
            # agent ToolInput's typed top-level fields (subagents is list[dict]) and are
            # caught by the recursive reference check — a loud 400 at any depth, never a
            # silent drop.
            resp = await _author("authored", fixed_kwargs={"subagents": [{"name": "s", "tool_names": "notalist"}]})
            assert resp.status_code == 400
            assert "tool_names must be a list" in response_error(resp)

            resp = await _author("a2", fixed_kwargs={"subagents": [{"name": "s", "tool_names": [123]}]})
            assert resp.status_code == 400
            assert "entries must be strings" in response_error(resp)

            resp = await _author("a3", fixed_kwargs={"subagents": [{"name": "s", "presets": "notalist"}]})
            assert resp.status_code == 400
            assert "presets must be a list" in response_error(resp)

            resp = await _author("a4", fixed_kwargs={"subagents": [{"name": "s", "subagents": "notalist"}]})
            assert resp.status_code == 400
            assert "subagents must be a list" in response_error(resp)

            resp = await _author("a5", fixed_kwargs={"subagents": [{"name": "s", "subagents": [123]}]})
            assert resp.status_code == 400
            assert "must be an object" in response_error(resp)

    asyncio.run(run())
