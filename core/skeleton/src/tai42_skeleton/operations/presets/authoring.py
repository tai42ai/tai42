"""Validate-before-commit gates and the agent-authoring checks every mutating door runs.

A bad edit is a loud 400 that never persists a version that cannot bind.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from pydantic import TypeAdapter, ValidationError
from tai42_contract.manifest import ExtensionElement
from tai42_contract.presets import PresetBody
from tai42_contract.states.errors import StatesError
from tai42_contract.template import TemplatedText
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.app import instance
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.operations import BadRequestError
from tai42_skeleton.operations._authority import require_admin
from tai42_skeleton.operations.definition_door import definition_door
from tai42_skeleton.presets.definition import (
    PresetDefinitionError,
    check_preset_body,
    output_schema_body_error,
    preset_body_save,
    preset_maps_body_error,
)
from tai42_skeleton.presets.manager import branch_input_schema_error, output_schema_extension_clash
from tai42_skeleton.runs.recorded_values import error_text
from tai42_skeleton.tools.binding.errors import ExtensionComboRefusedError
from tai42_skeleton.tools.binding_save import is_binding_refusal
from tai42_skeleton.tools.template_slots import tool_input_annotations

# This submodule's own package generation, captured at import time (a reload builds a
# fresh package + submodules together, so each generation's submodule reads its OWN
# package). ``resolve_caller`` is read through it at call time, so a test's
# ``monkeypatch.setattr`` on the package attribute is honored.
_pkg = sys.modules["tai42_skeleton.operations.presets"]


async def _agent_authoring_error(base_tool: str, fixed_kwargs: dict[str, Any]) -> str | None:
    """When ``base_tool`` names a registered agent, the first authoring violation, else ``None`` if valid.

    Returns ``None`` for a NON-agent base — a plain tool preset is governed by the create
    route's base rules alone. Each baked ``fixed_kwargs`` field must be preset-bakeable for
    the agent: a ``spec_runnable`` agent honors every ``ToolInput`` field, so all of them
    are bakeable; otherwise only the fields the agent declares in
    ``preset_bakeable_fields`` are. A baked field the runtime does not honor is
    rejected here rather than persisted as a silent no-op bake. An EMPTY
    ``fixed_kwargs`` bakes nothing, so there is nothing to gate.
    """
    agent = instance.app.agents.all_agents().get(base_tool)
    if agent is None:
        return None

    # ``fixed_kwargs`` bakes a PARTIAL spec (only the composable fields), so it is
    # validated field-by-field against the agent's ``ToolInput`` annotations — a full-model
    # construction would spuriously fail on the run-time-only required fields the
    # author deliberately leaves unbaked. Each annotation carries its field's pydantic
    # constraints (``Field(gt=..., min_length=..., pattern=...)``), so a baked value that
    # violates a declared constraint is refused. The bakeable set is every ``ToolInput``
    # field for a ``spec_runnable`` agent, else exactly the declared honored fields.
    annotations = await tool_input_annotations(base_tool)
    if annotations is None:
        raise RuntimeError(f"agent {base_tool!r} has no input annotations to read")
    bakeable = set(annotations) if agent.spec_runnable else set(agent.preset_bakeable_fields)
    for key, value in fixed_kwargs.items():
        if key not in annotations:
            return f"fixed_kwargs field {key!r} is not a field of agent {base_tool!r}'s input"
        if key not in bakeable:
            return (
                f"fixed_kwargs field {key!r} is not preset-bakeable for agent {base_tool!r}: "
                "the agent is not spec_runnable and does not declare it in preset_bakeable_fields"
            )
        annotation = annotations[key]
        try:
            TypeAdapter(annotation).validate_python(value)
        except ValidationError as exc:
            return f"fixed_kwargs field {key!r} is invalid for agent {base_tool!r}: {refusals_text(annotation, exc)}"
    return None


def _combo_registry_error(extensions: Sequence[Sequence[ExtensionElement]]) -> str | None:
    """The first extension combo that fails the LIVE registry, as a 400 message, or ``None`` if all are valid.

    A failure is an unknown name or a non-stackable-kind clash. Shared by
    create/save-version/rollback, via the public ``app.extensions.validate_combo`` accessor.
    """
    for combo in extensions:
        try:
            instance.app.extensions.validate_combo(combo)
        except TaiValidationError as exc:
            return str(exc)
    return None


async def _output_schema_error(
    base_tool: str,
    output_schema: TemplatedText | dict[str, Any] | None,
    extensions: Sequence[Sequence[ExtensionElement]],
) -> str | None:
    """The first author-time violation of an ``output_schema``, as a 400 message, or ``None`` if unset or valid.

    Shared by create/save-version/rollback so a bad schema is a 400 that never persists nor
    reaches the bind kernel.

    The body rules first (:func:`~tai42_skeleton.presets.definition.output_schema_body_error`:
    the schema resolves to a JSON object, passes the draft-2020-12 meta-schema and has an object
    root), then the live-registry rules: an extension entry that declares the wrapped tool's output
    shape (registered with ``declares_output_schema=True``) clashes with the field, and an agent base
    whose run tool does not advertise ``response_format`` cannot force structured output, so it is
    rejected at authoring rather than let the bake target a missing parameter at bind time. Runs
    after the combo check, so every extension entry names a registered extension.
    """
    body_error = await output_schema_body_error(output_schema)
    if body_error is not None or output_schema is None:
        return body_error
    clash = output_schema_extension_clash(extensions, instance.app.extensions.declares_output_schema)
    if clash is not None:
        return clash
    agent = instance.app.agents.all_agents().get(base_tool)
    if agent is not None and "response_format" not in agent.ToolInput.model_fields:
        return f"agent base {base_tool!r} does not support forced structured output (its input has no response_format)"
    return None


async def _input_output_rules_error(
    name: str,
    *,
    extensions: Sequence[Sequence[ExtensionElement]],
    input_schema: TemplatedText | dict[str, Any] | None,
    input_map: TemplatedText | str | None,
    output_map: TemplatedText | str | None,
) -> str | None:
    """The first violation of the body's map rules or of its extensions presenting its input schema.

    Shared by create/save-version/rollback/validate, run before the dry-run bake so a refused body
    reads the rule's own text and never reaches the bind kernel.
    """
    maps_error = await preset_maps_body_error(name, input_map, output_map, has_input_schema=input_schema is not None)
    if maps_error is not None:
        return maps_error
    return await branch_input_schema_error(name, extensions, input_schema)


async def _dry_run_bind_error(
    base_tool: str,
    fixed_kwargs: dict[str, Any],
    *,
    name: str,
    description: str,
    output_schema: TemplatedText | dict[str, Any] | None = None,
    input_schema: TemplatedText | dict[str, Any] | None = None,
    input_map: TemplatedText | str | None = None,
    output_map: TemplatedText | str | None = None,
    extensions: Sequence[Sequence[ExtensionElement]],
) -> str | None:
    """Bake the body through the kernel WITHOUT registering, returning a 400 message or ``None`` if it binds.

    Returns a 400 message if the bake raises (unknown base tool, a ``fixed_kwargs`` key
    that is not an argument of the base, an ``output_schema`` the base cannot carry, an
    ``input_schema`` over a base tool with no support). Then dry-run binds each of
    ``extensions`` in order on the baked preset: every element's settings are checked against
    its declared schema and every factory runs once on the baked tool, its branch discarded. A
    refusal is returned as its own text, ``extension '<ext>' on tool '<name>' cannot bind:
    <reason>``. The dry run never touches the live registry, so a rejected edit leaves both the
    store and the bindings untouched.
    """
    try:
        baked = await instance.app.presets.bind(
            base_tool,
            fixed_kwargs,
            name=name,
            description=description,
            output_schema=output_schema,
            input_schema=input_schema,
            input_map=input_map,
            output_map=output_map,
        )
    except Exception as exc:
        return f"preset {name!r} cannot bind: {error_text(exc)}"
    for combo in extensions:
        try:
            instance.app.extensions.check_combo(name, combo, base=baked)
        except ExtensionComboRefusedError as exc:
            return str(exc)
    return None


async def _assert_body_binds(body: PresetBody, *, name: str) -> None:
    """Raise the mapped 400 unless ``body`` stored under ``name`` can bind against the live registry.

    In order: the extension combos are registered, the output schema fits the base and the
    extensions, the map rules pass and the extensions can present the input schema, and the
    dry-run bake succeeds.
    """
    combo_error = _combo_registry_error(body.extensions)
    if combo_error is not None:
        raise BadRequestError(combo_error)
    schema_error = await _output_schema_error(body.base_tool, body.output_schema, body.extensions)
    if schema_error is not None:
        raise BadRequestError(schema_error)
    rules_error = await _input_output_rules_error(
        name,
        extensions=body.extensions,
        input_schema=body.input_schema,
        input_map=body.input_map,
        output_map=body.output_map,
    )
    if rules_error is not None:
        raise BadRequestError(rules_error)
    bind_error = await _dry_run_bind_error(
        body.base_tool,
        body.fixed_kwargs,
        name=name,
        description=body.description,
        output_schema=body.output_schema,
        input_schema=body.input_schema,
        input_map=body.input_map,
        output_map=body.output_map,
        extensions=body.extensions,
    )
    if bind_error is not None:
        raise BadRequestError(bind_error)


async def _write_validator_error(body: PresetBody) -> str | None:
    """The base tool's write-validator verdict for the FULL body about to persist.

    A 400 message joining its blocking issues (one per line), or ``None`` when the base tool
    has no registered validator or it passes. Any exception the validator raises propagates
    loudly — never swallowed, never treated as a pass.
    """
    validator = instance.app.presets.write_validator(body.base_tool)
    if validator is None:
        return None
    issues = await validator(body)
    if issues:
        return "\n".join(issues)
    return None


@asynccontextmanager
async def _body_save_at_door(body: PresetBody, *, name: str) -> AsyncIterator[None]:
    """Open the preset document's save region at a write door, around the write that activates the body.

    The shared seam create, save-version and rollback all enter, so their handling never drifts.
    A document rule's refusal is a 400 with its own text; a refused binding is a 4xx prefixed
    ``invalid state_binding:``; any other admission failure (an unbound or failing states store)
    is not a client error and propagates. A write failure inside the region detaches what the
    region attached and propagates untouched by the door's mapping.
    """
    async with AsyncExitStack() as stack:
        with definition_door("state_binding"):
            try:
                await stack.enter_async_context(preset_body_save(body, name=name))
            except PresetDefinitionError as exc:
                raise BadRequestError(str(exc)) from exc
        yield


async def _dry_run_body_error(body: PresetBody, *, name: str, description_given: bool) -> str | None:
    """The document check's dry-run verdict over ``body``: the same rules, the binding validated but never attached.

    ``description_given`` is whether the draft gave its ``description``. A document rule's refusal
    is its own message; a binding refusal (or any other ``ValueError``) is ``invalid state_binding: …``;
    ``None`` when the body passes. Any other failure (an unbound or failing states store) is not a
    verdict on the draft and propagates.
    """
    try:
        await check_preset_body(body, name=name, description_given=description_given)
    except PresetDefinitionError as exc:
        return str(exc)
    except ValueError as exc:
        return f"invalid state_binding: {exc}"
    except StatesError as exc:
        if not is_binding_refusal(exc):
            raise
        return f"invalid state_binding: {exc}"
    return None


async def _enforce_registration_tier(base_tool: str) -> None:
    """Enforce the base tool's authoring tier BEFORE any store write.

    A base tool declaring ``fenced`` (or ``secret``) requires the caller clears the admin
    fence to author (create/save/rollback/rename) a preset over it: resolve the acting
    principal and ``require_admin`` (a loud ``ForbiddenError`` for a non-admin). A base
    tool with no declaration keeps the presets' own default ``write`` action (no extra
    gate). ``resolve_caller`` returns an admin when access-control is disabled, so the
    fence bites only where the platform fences at all — the same semantics as a static
    ``action="fenced"`` route.
    """
    tier = instance.app.presets.registration_tier(base_tool)
    if tier in ("fenced", "secret"):
        require_admin(await _pkg.resolve_caller())


def _input_schema_authoring_error(body: PresetBody) -> str | None:
    """A 400 message when ``body`` sets an ``input_schema`` over a base tool with no support, else ``None``.

    Loud, never a silently-ignored schema — the ``_write_validator_error`` precedent. A body
    with an ``input_map`` needs no support: the map builds the base tool's whole argument object.
    """
    if body.input_schema is None or body.input_map is not None:
        return None
    if instance.app.presets.input_schema_support(body.base_tool) is None:
        return (
            f"base tool {body.base_tool!r} does not accept a preset input_schema "
            "(no input-schema support is registered for it)"
        )
    return None
