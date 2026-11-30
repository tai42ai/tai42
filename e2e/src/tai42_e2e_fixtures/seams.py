"""SUT-side registrations for the platform seams the harness observes:

* a declared **preset seed** (``register_seed``) so a boot makes it a live callable
  preset tool — with an env-selected UPGRADED body so a reload drives the
  content-change upgrade of the tagged version;
* a **rename referee** (``register_rename_referee``) that reports a holder for a
  marked target (proving a plugin-declared reference blocks a rename and joins the
  ``/referees`` rename preview) plus a RAISING variant (proving a referee exception fails the
  rename loudly);
* a **rename cascade** (``register_rename_cascade``) that raises for a marker name, so a cascade
  failure can be driven through the public seam;
* a **composing tool** (``e2e_composer``) whose declared ``tool_refs`` extractor names each
  ``steps`` entry as a composed tool, so a write naming an unserved step is refused;
* an **invocation-seam probe** tool that reports the in-flight tool name
  ``current_tool_invocation()`` deposits for its own call, and the ``None`` a reader
  sees where no deposit is in scope;
* a shipped **state-template seed** (``register_template_seed``) a boot stores when the
  states component is bound.

Each registration runs at IMPORT, so the manifest tool loader re-runs it on every
boot/reload (the registries are reset each ``start()``). Generic vocab only."""

from __future__ import annotations

import os
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.monitoring import TokenUsage
from tai42_contract.presets import PresetSeed, PresetSeedToolMeta
from tai42_contract.states import StateTemplateDocument
from tai42_contract.tools import (
    TOOL_META_RUN_KIND,
    ComposedToolRef,
    ReferenceHolder,
    current_tool_invocation,
    report_dispatch_usage,
)

# -- preset seed -------------------------------------------------------------

# The seed's declared name; a boot binds it as a live callable preset over ``e2e_echo``.
_SEED_NAME = "e2e_seed_probe"
# The env toggle a stack flips (through the env-write door) to re-declare a CHANGED body:
# a reload re-imports this module and re-declares the seed with different content, which
# the create-when-absent applier leaves untouched on the already-present preset.
_SEED_VARIANT_ENV = "E2E_SEED_VARIANT"
_SEED_UPGRADED = "upgraded"


def _seed() -> PresetSeed:
    """The declared seed for the CURRENT env variant: a distinct description +
    baked ``payload`` so a reload declares different content than the present preset."""
    upgraded = os.environ.get(_SEED_VARIANT_ENV) == _SEED_UPGRADED
    payload = "seeded-upgraded" if upgraded else "seeded-base"
    description = "the shipped seed probe (upgraded)" if upgraded else "the shipped seed probe"
    return PresetSeed(
        name=_SEED_NAME,
        description=description,
        base_tool="e2e_echo",
        fixed_kwargs={"payload": payload},
        tool_meta=PresetSeedToolMeta(display_name="Seed Probe", tags=["seeded"], folder_path="e2e/seeds"),
    )


tai42_app.presets.register_seed(_seed())


# -- rename referee ----------------------------------------------------------

# A rename of a tool whose name carries this marker draws the fixture holder; a name
# carrying the RAISE marker makes the referee raise, failing the rename loudly. Both
# markers are name substrings so a test names its preset to drive either arm.
_REFEREE_HOLD_MARKER = "e2e_ref_hold"
_REFEREE_RAISE_MARKER = "e2e_ref_raise"


def _fixture_holder_text(old_name: str) -> str:
    """The generic holder summary the fixture referee returns for a marked
    target — asserted verbatim on the blocked rename and in the rename preview."""
    return f"e2e fixture reference to {old_name!r}"


async def _fixture_rename_referee(old_names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    """Report a holder for each HOLD-marked target and RAISE when any target is RAISE-marked;
    any other name draws no objection. A raising referee must fail the rename loudly, never
    a silent bypass."""
    raising = sorted(name for name in old_names if _REFEREE_RAISE_MARKER in name)
    if raising:
        raise RuntimeError(f"e2e fixture referee cannot read holders for {raising[0]!r}")
    return {
        name: [ReferenceHolder(kind="e2e fixture", tag="tools", name=name, summary=_fixture_holder_text(name))]
        for name in sorted(old_names)
        if _REFEREE_HOLD_MARKER in name
    }


tai42_app.tools.register_rename_referee(_fixture_rename_referee)


# -- rename cascade ----------------------------------------------------------

# A rename of a tool whose name carries this marker makes the fixture cascade raise, failing
# the rename loudly and driving its undo; any other name re-keys nothing.
_CASCADE_RAISE_MARKER = "e2e_cas_raise"


async def _fixture_rename_cascade(old_name: str, new_name: str) -> None:
    """Raise for a RAISE-marked old name; any other rename passes through untouched."""
    if _CASCADE_RAISE_MARKER in old_name:
        raise RuntimeError(f"e2e fixture cannot re-key {old_name!r}")


tai42_app.tools.register_rename_cascade(_fixture_rename_cascade)


# -- composing tool ----------------------------------------------------------


def _composer_steps(fixed_kwargs: dict[str, Any]) -> list[ComposedToolRef]:
    """One composed tool per ``steps`` entry, sited by its position; absent ``steps`` names none."""
    steps = fixed_kwargs.get("steps")
    if steps is None:
        return []
    if not isinstance(steps, list) or not all(isinstance(step, str) and step for step in steps):
        raise ValueError("steps must be a list of tool names")
    return [ComposedToolRef(name=step, site=f"step {index}") for index, step in enumerate(steps)]


@tai42_app.tools.tool(tags={"e2e"}, tool_refs=_composer_steps)
async def e2e_composer(steps: list[str] | None = None) -> list[str]:
    """Answer the tool names its ``steps`` compose, in order."""
    return list(steps or [])


# -- invocation-seam probe ---------------------------------------------------


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_invocation_probe() -> dict:
    """Report the invocation seam INSIDE this call and where no deposit is in scope.

    ``inside`` is the in-flight tool name ``current_tool_invocation()`` deposits for
    this call — the invoked tool's own name, populated over the ``run_tool`` seam AND
    the MCP call edge. ``outside`` reads the seam on a bare thread that inherits no
    ContextVar deposit, so it observes the ``None`` a reader sees when no tool is
    executing."""
    import os as _os
    import threading

    inside = current_tool_invocation()
    inside_name = inside.tool_name if inside is not None else None

    # A bare OS thread starts every ContextVar at its default, so the seam there is the
    # out-of-call ``None`` — never the deposit this call's context carries.
    outside: dict[str, str | None] = {}

    def _read_outside() -> None:
        seen = current_tool_invocation()
        outside["value"] = seen.tool_name if seen is not None else None

    reader = threading.Thread(target=_read_outside)
    reader.start()
    reader.join()

    return {"inside": inside_name, "outside": outside["value"], "pid": _os.getpid()}


# -- state-template seed -----------------------------------------------------

tai42_app.states.register_template_seed(
    StateTemplateDocument.model_validate(
        {
            "name": "e2e-seed-template",
            "description": "the shipped template seed probe",
            "parameters": {"cap": {"schema": {"type": "integer"}, "default": 3}},
            "schema": {"type": "object", "properties": {"items": {"type": "array"}}},
            "template_jq": {"count": {"purpose": "input", "jq": {"content": "(.items // []) | length"}}},
        }
    )
)


# -- the runs-index row a dispatch runs in -----------------------------------


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_run_probe() -> dict:
    """Report the runs-index row this dispatch runs in, as the door's context names it."""
    from tai42_kit.utils.state_context import current_state_context

    context = current_state_context()
    return {"run": context.run if context is not None else None}


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_client_tool_call(target: str, arguments: dict[str, Any] | None = None) -> dict:
    """Call ``target`` with ``arguments`` (none by default) through its client-tool handle, as an in-process agent
    engine does."""
    (handle,) = await tai42_app.tools.get_client_tools([target])
    return await handle.invoke(arguments or {})


@tai42_app.tools.tool(tags={"e2e"}, meta={TOOL_META_RUN_KIND: "model-call"})
async def e2e_model_call_probe() -> dict:
    """Declare the ``model-call`` run kind and report the runs-index row this dispatch runs in."""
    from tai42_kit.utils.state_context import current_state_context

    context = current_state_context()
    return {"run": context.run if context is not None else None}


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_usage_probe(input_tokens: int, output_tokens: int, cost_usd: float | None = None) -> dict:
    """Report one model call's usage to the dispatch, and the runs-index row this dispatch runs in."""
    from tai42_kit.utils.state_context import current_state_context

    report_dispatch_usage(TokenUsage(input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=cost_usd))
    context = current_state_context()
    return {"run": context.run if context is not None else None}
