"""Validate-before-commit gates and the agent-authoring checks every mutating door runs.

A bad edit is a loud 400 that never persists a version that cannot bind.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from tai42_contract.manifest import ExtensionElement
from tai42_contract.media_formats import ConversionLine
from tai42_contract.ownership import RecordDisabledError, RecordOutOfReachError
from tai42_contract.presets import PresetBody
from tai42_contract.states.errors import StatesError
from tai42_contract.template import TemplatedText
from tai42_kit.utils.data.jq_library import bound_view
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.app import instance
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.operations import BadRequestError
from tai42_skeleton.operations._authority import require_admin
from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.definition_door import definition_door
from tai42_skeleton.operations.reference_graph import (
    RegistryReference,
    assert_blob_references_resolve,
    base_reference,
)
from tai42_skeleton.presets.definition import (
    PresetDefinitionError,
    check_preset_body,
    output_schema_body_error,
    preset_body_save,
    preset_maps_body_error,
)
from tai42_skeleton.presets.manager import branch_input_schema_error, output_schema_extension_clash
from tai42_skeleton.presets.owner_view import texts_owner
from tai42_skeleton.presets.secret_refs import keep_masked_values
from tai42_skeleton.tools.binding.branch import refuse_ambiguous_branches
from tai42_skeleton.tools.binding.errors import ExtensionComboRefusedError
from tai42_skeleton.tools.binding_save import is_binding_refusal

# This submodule's own package generation, captured at import time (a reload builds a
# fresh package + submodules together, so each generation's submodule reads its OWN
# package). ``resolve_caller`` is read through it at call time, so a test's
# ``monkeypatch.setattr`` on the package attribute is honored.
_pkg = sys.modules["tai42_skeleton.operations.presets"]


def _combo_error(name: str, extensions: Sequence[Sequence[ExtensionElement]]) -> str | None:
    """The first refusal of the extension combos of the preset ``name``, as a 400 message, or ``None``.

    A combo fails the LIVE registry on an unknown name or a non-stackable-kind clash; two combos are
    refused where they make different branches of one name.
    """
    try:
        for combo in extensions:
            instance.app.extensions.validate_combo(combo)
        refuse_ambiguous_branches(name, extensions)
    except TaiValidationError as exc:
        return str(exc)
    return None


def sent_preset_body(fields: dict[str, Any], *, stored_fixed_kwargs: Mapping[str, Any]) -> PresetBody:
    """The body a write door stores of the ``fields`` sent.

    A mask among its ``fixed_kwargs`` is read as the value ``stored_fixed_kwargs`` holds at its place.

    The one reading of sent fields every write that takes a body runs — the create's and the new
    version's, and their dry runs — so no door takes the mask as a value: a mask standing for no stored
    value is the 400 "send the value itself"; a body the model refuses is the mapped 400.
    """
    try:
        fixed_kwargs = keep_masked_values(fields["fixed_kwargs"], stored_fixed_kwargs)
    except ValueError as exc:
        raise BadRequestError(f"invalid fixed_kwargs: {exc}") from exc
    return validate_body(PresetBody, {**fields, "fixed_kwargs": fixed_kwargs}, "preset body")


async def _output_schema_error(
    output_schema: TemplatedText | dict[str, Any] | None,
    extensions: Sequence[Sequence[ExtensionElement]],
) -> str | None:
    """The first author-time violation of an ``output_schema``, as a 400 message, or ``None`` if unset or valid.

    Shared by create/save-version/rollback so a bad schema is a 400 that never persists nor
    reaches the bind kernel.

    The body rules first (:func:`~tai42_skeleton.presets.definition.output_schema_body_error`:
    the schema resolves to a JSON object, passes the draft-2020-12 meta-schema and has an object
    root), then the live-registry rule: an extension entry that declares the wrapped tool's output
    shape (registered with ``declares_output_schema=True``) clashes with the field. Runs after the
    combo check, so every extension entry names a registered extension.
    """
    body_error = await output_schema_body_error(output_schema)
    if body_error is not None or output_schema is None:
        return body_error
    return output_schema_extension_clash(extensions, instance.app.extensions.declares_output_schema)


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
    conversions: list[ConversionLine] | None = None,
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
            conversions=conversions,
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

    In order: the extension combos are registered and make no two branches of one name, the output
    schema fits the base and the extensions, the map rules pass and the extensions can present the
    input schema, and the dry-run bake succeeds.
    """
    combo_error = _combo_error(name, body.extensions)
    if combo_error is not None:
        raise BadRequestError(combo_error)
    schema_error = await _output_schema_error(body.output_schema, body.extensions)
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
        conversions=body.conversions,
        extensions=body.extensions,
    )
    if bind_error is not None:
        raise BadRequestError(bind_error)


async def _write_validator_error(name: str, body: PresetBody) -> str | None:
    """The base tool's write-validator verdict for the FULL body about to persist under ``name``.

    A 400 message joining its blocking issues (one per line), or ``None`` when the base tool
    has no registered validator or it passes. Any exception the validator raises propagates
    loudly — never swallowed, never treated as a pass. The body's programs are the preset's owner's:
    it judges them in that principal's view of the jq library.
    """
    validator = instance.app.presets.write_validator(body.base_tool)
    if validator is None:
        return None
    async with bound_view(await texts_owner(name)()):
        issues = await validator(name, body)
    if issues:
        return "\n".join(issues)
    return None


async def _assert_body_accepted(
    body: PresetBody, *, name: str, judge_input_schema: bool = True, enforce_tier: bool = True
) -> list[RegistryReference]:
    """Raise unless ``body`` may be stored under ``name``: the live registry's rules, once its names resolve.

    In order: the body binds, its base tool takes an ``input_schema`` (``judge_input_schema``), its base
    tool's write validator passes it, every name its ``fixed_kwargs`` compose resolves, and the caller
    clears its base tool's authoring tier (``enforce_tier``). A refusal is the mapped 400, the tier's a 403.
    Answers the references of ``fixed_kwargs``.
    """
    await _assert_body_binds(body, name=name)
    if judge_input_schema:
        input_schema_error = _input_schema_authoring_error(body)
        if input_schema_error is not None:
            raise BadRequestError(input_schema_error)
    write_validator_error = await _write_validator_error(name, body)
    if write_validator_error is not None:
        raise BadRequestError(write_validator_error)
    composed = await assert_blob_references_resolve(
        base_reference(body.base_tool), body.base_tool, body.fixed_kwargs, "fixed_kwargs", body_root=True
    )
    if enforce_tier:
        await _enforce_registration_tier(body.base_tool)
    return composed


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
    except (RecordOutOfReachError, RecordDisabledError) as exc:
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
