"""``start()`` is idempotent for the live component surface.

Every module-decorator-registered component — agents, webhook verifiers,
channels, connectors, identity providers, and the tool/prompt/resource/template
surface — is reset inside ``start()`` right before ``_initialize_components``
re-imports the manifest modules and re-fires its registration decorator, so the
re-registration always lands in a clean surface. A module-level
``@tai42_app.tools.tool`` (or a prompt / resource / templated resource registered
through ``app.fastmcp`` in a manifest module) re-fires on every reload; the reset
makes that re-fire's ``add_*`` idempotent under the server-wide
``on_duplicate="error"`` rather than a duplicate crash.

The reload path (``_reload_registries`` -> ``start()``, the rebuild step
``build_and_swap_epoch`` runs) relies on this: it does not clear the surface in
the caller. A reload whose caller-side removal did not fully clear the surface
would otherwise re-fire the decorator against a still-present component and raise
``Component already exists``.
"""

from __future__ import annotations

import asyncio

import pytest
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until, wait_reached

from tai42_skeleton.app.instance import app
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.manifest import Manifest

from ._fixtures.reload import reload_with

# A tool module (``@tai42_app.tools.tool greet``) plus lifecycle modules that
# register a prompt, a static resource, and a templated resource on import — each
# re-fires its decorator on every ``start()`` reimport, covering all four
# component kinds ``_reset_component_surface`` clears.
_MANIFEST = Manifest.model_validate(
    {
        "tools": [{"title": "fxt", "module": "tests.app._fixtures.plain_tools"}],
        "lifecycle_modules": [
            "tests.app._fixtures.prompt_mod",
            "tests.app._fixtures.resource_mod",
        ],
    }
)


@pytest.mark.usefixtures("as_the_platform")
def test_start_is_idempotent_for_the_component_surface():
    """A second ``start()`` while the tool, prompt, resource, and resource template
    are already registered — the re-fire a reload performs, with no caller-side
    removal — must not raise a duplicate and must leave each present exactly once,
    mirroring the agent/webhook/channel/connector/identity reset."""

    async def run() -> None:
        async with app.app_context(_MANIFEST):
            tools = {t.name for t in await app._fast_mcp.list_tools()}
            prompts = {p.name for p in await app._fast_mcp.list_prompts()}
            resources = {str(r.uri) for r in await app._fast_mcp.list_resources()}
            templates = {t.uri_template for t in await app._fast_mcp.list_resource_templates()}
            assert "greet" in tools
            assert "fixture_prompt" in prompts
            assert "fixture://static" in resources
            assert "fixture://item/{item_id}" in templates

            # Re-fire every module-level decorator with all four still present,
            # WITHOUT any caller-side removal — start() itself clears first.
            await app.start(_MANIFEST)

            after_tools = [t.name for t in await app._fast_mcp.list_tools()]
            after_prompts = [p.name for p in await app._fast_mcp.list_prompts()]
            after_resources = [str(r.uri) for r in await app._fast_mcp.list_resources()]
            after_templates = [t.uri_template for t in await app._fast_mcp.list_resource_templates()]
            assert after_tools.count("greet") == 1, after_tools
            assert after_prompts.count("fixture_prompt") == 1, after_prompts
            assert after_resources.count("fixture://static") == 1, after_resources
            assert after_templates.count("fixture://item/{item_id}") == 1, after_templates

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
@pytest.mark.parametrize("reimports", [True, False], ids=["a-full-reload", "a-body-that-swaps-nothing"])
def test_a_reloads_own_work_asking_for_a_missing_tool_is_answered_at_once(reimports: bool):
    """The reload waits for its handler, so the handler's lookup never waits for the reload."""
    answers: list[bool] = []

    async def asks() -> None:
        answers.append(await app.tools.pauses("no_such_tool"))

    async def body() -> None:
        if reimports:
            await reload_with(app, _MANIFEST)
        else:
            await asks()

    async def run() -> None:
        async with app.app_context(_MANIFEST):
            app.lifecycle.on_reload(asks)
            try:
                await asyncio.wait_for(reload_gate.run(body, reimports=reimports), WAIT_TIMEOUT_S)
            finally:
                app._reload_handlers.pop(f"{asks.__module__}.{asks.__qualname__}")
            assert answers == [False]
            assert not reload_gate.reloading

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_work_a_reload_started_waits_for_the_next_reload():
    async def run() -> None:
        started: list[asyncio.Task[bool]] = []
        second_holds, release = asyncio.Event(), asyncio.Event()

        async def outlives() -> bool:
            await park_until(second_holds)
            return await reload_gate.wait_out()

        async def first() -> None:
            started.append(asyncio.create_task(outlives()))

        async def second() -> None:
            second_holds.set()
            await park_until(release)

        async with app.app_context(_MANIFEST):
            await reload_gate.run(first, reimports=False)
            holding = asyncio.create_task(reload_gate.run(second, reimports=False))
            await wait_reached(second_holds, "the second reload's hold")
            await poll_until(lambda: started[0].done() or bool(reload_gate._lock._queue))
            assert not started[0].done()
            release.set()
            await asyncio.wait_for(holding, WAIT_TIMEOUT_S)
            assert await asyncio.wait_for(started[0], WAIT_TIMEOUT_S)

    asyncio.run(run())
