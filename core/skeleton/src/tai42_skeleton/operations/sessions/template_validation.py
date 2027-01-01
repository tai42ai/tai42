"""The refusals a template's create, new version and validate share, and the body a save stores.

A rollback shares the environment's refusal with them.

The kind is one registry fact (a plugin not installed and a kind no manifest row names read the
same); a ``tools`` entry is a tool name or a pattern ending in ``*``, a literal name must name a
tool in the saver's own reach and a pattern may match nothing; a ``sandbox_profile`` is one the
template's owner may use; an environment naming an image the kind takes none of is refused, then one
naming an image or a package beyond the acting person's environment reach, and an image outside the
deployment's images; a stored folder's name is one path segment, one per template member; a stored
folder carries none of the members a save resolves, a skill names exactly one of its ``source`` or
an installed skill's ``item``, and a kind folder names its ``source`` and no ``item``;
``kind_settings`` is validated by the kind's schema and stored as given; the ``conversions`` pass
the one check of a place's lines; then every stored folder is resolved and pinned.
"""

from __future__ import annotations

from pydantic import ValidationError
from tai42_contract.access_control import acting_principal
from tai42_contract.sessions import (
    AGENT_TEMPLATE_KIND,
    AgentTemplateBody,
    TemplateEnvironment,
    is_tool_pattern,
    tools_entry_refusal,
)
from tai42_contract.storage import is_name_segment
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.media_formats.lines import ConversionLinesRefusedError, check_lines
from tai42_skeleton.operations.errors import BadRequestError, OperationFailedError
from tai42_skeleton.operations.limits.effective import effective_limits
from tai42_skeleton.operations.limits.person import NO_PRINCIPAL_ACTS
from tai42_skeleton.operations.reference_check import tools_a_write_may_name
from tai42_skeleton.operations.sessions.template_folder_pins import pinned_template
from tai42_skeleton.ownership.standing import creating_owner
from tai42_skeleton.sandbox_profiles.pointer import refuse_sandbox_profile
from tai42_skeleton.sessions.environment_reach import environment_refusal, environment_sets_anything
from tai42_skeleton.sessions.kind_registry import InstalledKind, installed_kind
from tai42_skeleton.sessions.template_folders import TemplateFolder, template_folders
from tai42_skeleton.sessions.template_reach import named_tools


async def _refuse_tools(tools: list[str]) -> None:
    storable = await tools_a_write_may_name(named_tools(tools))
    for entry in tools:
        refusal = tools_entry_refusal(entry)
        if refusal is not None:
            raise BadRequestError(refusal, extra={"field": "tools"})
        if not is_tool_pattern(entry) and entry not in storable:
            raise BadRequestError(f"unknown tool {entry}", extra={"field": "tools"})


def _refuse_folder_names(body: AgentTemplateBody) -> None:
    named: set[tuple[str, str]] = set()
    for each in template_folders(body):
        name = each.folder.name
        if "/" in name or not is_name_segment(name):
            raise BadRequestError(
                f"invalid {each.noun} name '{name}': must be one path segment", extra={"field": each.field}
            )
        if (each.field, name) in named:
            raise BadRequestError(f"{each.label} is named twice", extra={"field": each.field})
        named.add((each.field, name))


def _folder_member_refusal(each: TemplateFolder) -> str | None:
    given = each.folder.model_fields_set
    if "files" in given:
        return "files is the platform's; a save resolves them"
    if not each.takes_item:
        carried = next((member for member in ("item", "version") if member in given), None)
        if carried is not None:
            return f"{carried} is not taken: a kind folder is a stored folder"
        if each.folder.source is None:
            return "source is not given: a kind folder is a stored folder"
        return None
    if "version" in given:
        return "version is the platform's; a save resolves it"
    if each.folder.item is None and each.folder.source is None:
        return "give exactly one of source or item"
    if each.folder.item is not None and each.folder.source is not None:
        return "source is the platform's for an installed skill; a save resolves it"
    return None


def _refuse_folder_members(body: AgentTemplateBody) -> None:
    for each in template_folders(body):
        refusal = _folder_member_refusal(each)
        if refusal is not None:
            raise BadRequestError(f"{each.label}: {refusal}", extra={"field": each.field})


def _refuse_kind_settings(installed: InstalledKind, body: AgentTemplateBody) -> None:
    schema = installed.kind.kind_settings_schema
    try:
        schema.model_validate(body.kind_settings)
    except ValidationError as exc:
        raise BadRequestError(
            f"kind_settings is not valid for kind {body.kind}: {refusals_text(schema, exc)}",
            extra={"field": "kind_settings"},
        ) from exc


def _refuse_conversions(body: AgentTemplateBody) -> None:
    try:
        check_lines(body.conversions)
    except ConversionLinesRefusedError as exc:
        raise BadRequestError(str(exc), extra={"field": "conversions"}) from exc


async def refuse_environment_beyond_acting_reach(kind: str, environment: TemplateEnvironment) -> None:
    """Refuse an ``environment`` the acting person may not set on a template of ``kind`` now, naming ``environment``.

    One that sets nothing passes with no principal acting; one that sets anything raises
    :class:`OperationFailedError` there.
    """
    if not environment_sets_anything(environment):
        return
    principal_id = acting_principal()
    if principal_id is None:
        raise OperationFailedError(NO_PRINCIPAL_ACTS)
    refusal = environment_refusal(kind, environment, (await effective_limits(principal_id)).values.environment_reach)
    if refusal is not None:
        raise BadRequestError(refusal, extra={"field": "environment"})


async def checked_template(body: AgentTemplateBody, *, owner: str | None = None) -> AgentTemplateBody:
    """``body`` as a save stores it, its stored folders resolved and pinned, once every refusal above passes.

    ``owner`` is the owner of the template the save adds a version to; without one the save is a
    create, the template the acting principal's.

    Raises :class:`BadRequestError` with the first refusal, in the order named above, each naming
    the body member it is about as ``field``; an environment set with no principal acting raises
    :class:`OperationFailedError`, and a create's ``sandbox_profile`` there
    :class:`~tai42_contract.ownership.OwnerUnboundError`.
    """
    installed = installed_kind(body.kind)
    if installed is None:
        raise BadRequestError(f"kind {body.kind} is not registered", extra={"field": "kind"})
    if isinstance(body.tools, list):
        await _refuse_tools(body.tools)
    if body.sandbox_profile is not None:
        await refuse_sandbox_profile(
            body.sandbox_profile, creating_owner(AGENT_TEMPLATE_KIND) if owner is None else owner
        )
    await refuse_environment_beyond_acting_reach(body.kind, body.environment)
    _refuse_folder_names(body)
    _refuse_folder_members(body)
    _refuse_kind_settings(installed, body)
    _refuse_conversions(body)
    return await pinned_template(body)


__all__ = ["checked_template", "refuse_environment_beyond_acting_reach"]
