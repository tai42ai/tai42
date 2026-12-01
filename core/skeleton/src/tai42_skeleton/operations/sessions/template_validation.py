"""The refusals a template's create, new version and validate share.

The kind is one registry fact (a plugin not installed and a kind no manifest row names read the
same); a literal tool name must name a tool, a pattern may match nothing; a template's ``network``
is refused here only above the deployment ceiling; ``kind_settings`` is the kind's to validate.
"""

from __future__ import annotations

from pydantic import ValidationError
from tai42_contract.sandbox.policy import network_openness
from tai42_contract.sessions import AgentTemplateBody, is_tool_pattern

from tai42_skeleton.app import instance
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.sessions.kind_registry import installed_kind


def validation_errors_text(exc: ValidationError) -> str:
    """Each failed field's dotted path and message, never the value it was given."""
    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc']) or '(root)'}: {error['msg']}"
        for error in exc.errors(include_url=False, include_input=False)
    )


async def refuse_template(body: AgentTemplateBody) -> None:
    """Raise :class:`BadRequestError` with the first refusal of ``body``, in the order the checks are named above."""
    installed = installed_kind(body.kind)
    if installed is None:
        raise BadRequestError(f"kind {body.kind} is not registered")
    if isinstance(body.tools, list):
        for entry in body.tools:
            if not is_tool_pattern(entry) and not await instance.app.tools.has_tool(entry):
                raise BadRequestError(f"unknown tool {entry}")
    if body.network is not None:
        ceiling = instance.app.sandboxes.sandbox_policy().egress
        if network_openness(body.network) > network_openness(ceiling):
            raise BadRequestError(f"network {body.network} is above the deployment ceiling {ceiling}")
    try:
        installed.kind.kind_settings_schema.model_validate(body.kind_settings)
    except ValidationError as exc:
        raise BadRequestError(
            f"kind_settings is not valid for kind {body.kind}: {validation_errors_text(exc)}"
        ) from exc


__all__ = ["refuse_template", "validation_errors_text"]
