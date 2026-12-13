"""The refusals a template's create, new version and validate share, and the body a save stores.

The kind is one registry fact (a plugin not installed and a kind no manifest row names read the
same); a ``tools`` entry is a tool name or a pattern ending in ``*``, a literal name must name a
tool and a pattern may match nothing; a template's ``network`` is refused here only above the
deployment ceiling; a stored folder's name is one path segment, one per template member;
``kind_settings`` is validated by the kind's schema and stored as given; then every stored folder
is pinned.
"""

from __future__ import annotations

from pydantic import ValidationError
from tai42_contract.sessions import AgentTemplateBody, is_tool_pattern, tools_entry_refusal
from tai42_contract.storage import is_name_segment

from tai42_skeleton.app import instance
from tai42_skeleton.model_refusals import refusals_text
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.sessions.template_folder_pins import pinned_template
from tai42_skeleton.sessions.kind_registry import InstalledKind, installed_kind
from tai42_skeleton.sessions.network_tier import ceiling_refusal
from tai42_skeleton.sessions.template_folders import template_folders


async def _refuse_tools(tools: list[str]) -> None:
    for entry in tools:
        refusal = tools_entry_refusal(entry)
        if refusal is not None:
            raise BadRequestError(refusal, extra={"field": "tools"})
        if not is_tool_pattern(entry) and not await instance.app.tools.has_tool(entry):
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


def _refuse_kind_settings(installed: InstalledKind, body: AgentTemplateBody) -> None:
    schema = installed.kind.kind_settings_schema
    try:
        schema.model_validate(body.kind_settings)
    except ValidationError as exc:
        raise BadRequestError(
            f"kind_settings is not valid for kind {body.kind}: {refusals_text(schema, exc)}",
            extra={"field": "kind_settings"},
        ) from exc


async def checked_template(body: AgentTemplateBody) -> AgentTemplateBody:
    """``body`` as a save stores it, its stored folders pinned, once every refusal above passes.

    Raises :class:`BadRequestError` with the first refusal, in the order named above, each naming
    the body member it is about as ``field``.
    """
    installed = installed_kind(body.kind)
    if installed is None:
        raise BadRequestError(f"kind {body.kind} is not registered", extra={"field": "kind"})
    if isinstance(body.tools, list):
        await _refuse_tools(body.tools)
    refusal = None if body.network is None else ceiling_refusal(body.network)
    if refusal is not None:
        raise BadRequestError(refusal, extra={"field": "network"})
    _refuse_folder_names(body)
    _refuse_kind_settings(installed, body)
    return await pinned_template(body)


__all__ = ["checked_template"]
