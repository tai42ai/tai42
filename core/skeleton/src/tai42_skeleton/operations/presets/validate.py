"""The dry-run doors, one per write that makes a preset's active version: the create's and the new version's.

Each reports whether its write would accept the draft, running the checks the write runs and writing nothing.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.manifest import ExtensionElement
from tai42_contract.media_formats import ConversionLine
from tai42_contract.ownership import OwnershipAct
from tai42_contract.presets import PresetInputMap, PresetOutputMap
from tai42_contract.states.binding import StateBinding
from tai42_contract.template import TemplatedText

from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    NotSupportedError,
    OperationFailedError,
)
from tai42_skeleton.operations.ownership_acts import OWNER_ACT_ERRORS
from tai42_skeleton.operations.presets.authoring import _dry_run_body_error
from tai42_skeleton.operations.presets.conflicted import refuse_conflicted
from tai42_skeleton.operations.presets.create import checked_create_body
from tai42_skeleton.operations.presets.models import PresetValidate, PresetVersionSave
from tai42_skeleton.operations.presets.versions import (
    LEFT_OUT,
    active_version,
    checked_version_body,
    sent_version_draft,
)
from tai42_skeleton.operations.presets.views import _verdict
from tai42_skeleton.operations.response_models.presets import PresetValidateVerdict
from tai42_skeleton.operations.versioning_gate import require_versioned_store
from tai42_skeleton.presets.ownership import reached_preset

#: The write's refusals of a draft, each a verdict here. Any other failure is not one and propagates.
_REFUSALS = (BadRequestError, ConflictError, ForbiddenError)


@operation(
    summary="Validate a preset draft (dry-run)",
    tags=["presets"],
    errors=[BadRequestError, NotSupportedError, OperationFailedError],
    request_model=PresetValidate,
    response_model=PresetValidateVerdict,
)
async def validate_preset(
    name: str,
    base_tool: str,
    description: str | None = None,
    fixed_kwargs: dict[str, Any] | None = None,
    extensions: list[list[ExtensionElement]] | None = None,
    output_schema: TemplatedText | dict[str, Any] | None = None,
    input_schema: TemplatedText | dict[str, Any] | None = None,
    input_map: PresetInputMap = None,
    output_map: PresetOutputMap = None,
    state_binding: StateBinding | None = None,
    conversions: list[ConversionLine] | None = None,
) -> dict[str, Any]:
    """Report whether a create would accept the draft, a taken name refused as the create refuses it.

    Both verdicts return 200; only a malformed request is a 400. A draft may leave ``description`` out,
    which the create needs: every other rule is then judged. A mask sent as a value is an invalid
    draft, as the create refuses it. Nothing is written.
    """
    require_versioned_store()
    try:
        body, _composed = await checked_create_body(
            name,
            {
                "base_tool": base_tool,
                "description": description or "",
                "fixed_kwargs": fixed_kwargs or {},
                "extensions": extensions or [],
                "output_schema": output_schema,
                "input_schema": input_schema,
                "input_map": input_map,
                "output_map": output_map,
                "state_binding": state_binding,
                "conversions": [] if conversions is None else conversions,
            },
        )
    except _REFUSALS as exc:
        return _verdict(exc.message)
    return _verdict(await _dry_run_body_error(body, name=name, description_given=description is not None))


@operation(
    summary="Validate a new preset version (dry-run)",
    tags=["presets"],
    errors=[BadRequestError, NotFoundError, NotSupportedError, OperationFailedError, *OWNER_ACT_ERRORS],
    request_model=PresetVersionSave,
    response_model=PresetValidateVerdict,
)
async def validate_version(
    name: str,
    fixed_kwargs: dict[str, Any] | None = None,
    extensions: list[list[ExtensionElement]] | None = None,
    output_schema: TemplatedText | dict[str, Any] | None = LEFT_OUT,
    description: str | None = None,
    input_schema: TemplatedText | dict[str, Any] | None = LEFT_OUT,
    input_map: PresetInputMap = LEFT_OUT,
    output_map: PresetOutputMap = LEFT_OUT,
    state_binding: StateBinding | None = LEFT_OUT,
    conversions: list[ConversionLine] | None = None,
) -> dict[str, Any]:
    """Report whether a save would accept the draft as a new version of the preset ``name``.

    The draft is read as the save reads it: a field left out keeps the active version's value, ``null``
    clears a schema, a map or the state binding, ``[]`` the extensions or the conversions. Both verdicts return 200. The
    owner's act: a name no preset holds, or one out of the caller's reach, is a 404. Nothing is written.
    """
    require_versioned_store()
    await reached_preset(name, OwnershipAct.NEW_VERSION)
    try:
        refuse_conflicted(name)
        active = await active_version(name)
        draft = sent_version_draft(
            fixed_kwargs=fixed_kwargs,
            extensions=extensions,
            description=description,
            conversions=conversions,
            output_schema=output_schema,
            input_schema=input_schema,
            input_map=input_map,
            output_map=output_map,
            state_binding=state_binding,
        )
        body = await checked_version_body(name, active.body, draft)
    except _REFUSALS as exc:
        return _verdict(exc.message)
    return _verdict(await _dry_run_body_error(draft.admitted(body), name=name, description_given=True))
