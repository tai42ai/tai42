"""The refusals a template's create, new version and validate share.

The kind is one registry fact (a plugin not installed and a kind no manifest row names read the
same); a literal tool name must name a tool, a pattern may match nothing; a template's ``network``
is refused here only above the deployment ceiling; ``kind_settings`` is the kind's to validate.
"""

from __future__ import annotations

from tai42_contract.sessions import AgentTemplateBody, is_tool_pattern

from tai42_skeleton.app import instance
from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.sessions.kind_registry import installed_kind
from tai42_skeleton.sessions.network_tier import ceiling_refusal


async def refuse_template(body: AgentTemplateBody) -> None:
    """Raise :class:`BadRequestError` with the first refusal of ``body``, in the order the checks are named above.

    Each refusal names the body member it is about as ``field``.
    """
    installed = installed_kind(body.kind)
    if installed is None:
        raise BadRequestError(f"kind {body.kind} is not registered", extra={"field": "kind"})
    if isinstance(body.tools, list):
        for entry in body.tools:
            if not is_tool_pattern(entry) and not await instance.app.tools.has_tool(entry):
                raise BadRequestError(f"unknown tool {entry}", extra={"field": "tools"})
    refusal = None if body.network is None else ceiling_refusal(body.network)
    if refusal is not None:
        raise BadRequestError(refusal, extra={"field": "network"})
    validate_body(
        installed.kind.kind_settings_schema,
        body.kind_settings,
        f"kind_settings for kind {body.kind}",
        extra={"field": "kind_settings"},
    )


__all__ = ["refuse_template"]
