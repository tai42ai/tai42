"""Per-target conversation-config doors keyed ``(target_kind, target_name)``.

The multichannel opt-in + first-contact greeting, with their key validator.
"""

from __future__ import annotations

from typing import Any, get_args

from tai42_contract.conversations import ConversationTargetKind, TargetConversationConfig
from tai42_contract.states.binding import StateBinding

from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.definition_door import definition_door
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError, NotSupportedError
from tai42_skeleton.operations.reference_check import assert_references_resolve
from tai42_skeleton.operations.response_models.conversations import (
    ConversationConfigDeleteResult,
    ConversationConfigListEnvelope,
    ConversationConfigSetResult,
)
from tai42_skeleton.operations.sessions.session_views import caller

from .backend import _require_backend
from .target_reference import assert_session_target_owned, conversation_target_reference

_TARGET_KINDS = get_args(ConversationTargetKind)


def _validate_target_key(target_kind: str, target_name: str) -> None:
    """Validate a config key: a known ``target_kind`` and a non-blank ``target_name``.

    A malformed key is the caller's own 400, told apart from a well-formed key that names no stored config
    (a 404).
    """
    if target_kind not in _TARGET_KINDS:
        raise BadRequestError(f"target_kind must be one of {list(_TARGET_KINDS)}: {target_kind!r}")
    if not target_name.strip():
        raise BadRequestError("target_name must be a non-blank target identifier")


@operation(
    summary="List conversation target configs",
    tags=["conversations"],
    errors=[NotSupportedError],
    response_model=ConversationConfigListEnvelope,
)
async def list_conversation_configs() -> dict[str, Any]:
    """Every stored per-target conversation config.

    Returns ``{"items", "total", "unreadable"}``, where ``unreadable`` counts the indexed configs
    whose row was gone or unparseable.
    """
    configs, unreadable = await _require_backend().target_configs.list()
    items = [config.model_dump(mode="json") for config in configs.values()]
    return {"items": items, "total": len(items), "unreadable": unreadable}


@operation(
    summary="Get a conversation target config",
    tags=["conversations"],
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    response_model=TargetConversationConfig,
)
async def get_conversation_config(target_kind: str, target_name: str) -> dict[str, Any]:
    """One per-target config by ``(target_kind, target_name)``.

    An unknown key is a loud 404; a key whose ``target_kind`` is not a known kind, or whose ``target_name``
    is blank, is a 400.
    """
    _validate_target_key(target_kind, target_name)
    config = await _require_backend().target_configs.get(target_kind, target_name)
    if config is None:
        raise NotFoundError(f"conversation config not found: {target_kind}/{target_name}")
    return config.model_dump(mode="json")


@operation(
    summary="Create or replace a conversation target config",
    tags=["conversations"],
    destructive=True,
    errors=[BadRequestError, ConflictError, NotFoundError, NotSupportedError],
    request_model=TargetConversationConfig,
    response_model=ConversationConfigSetResult,
)
async def set_conversation_config(
    target_kind: str,
    target_name: str,
    multichannel: bool = False,
    greeting_template: str | None = None,
    state_binding: StateBinding | None = None,
) -> dict[str, Any]:
    """Create or replace the per-target config for ``(target_kind, target_name)`` — an UPSERT.

    This is the create path AND the edit path for a config of that key.

    The target must merely EXIST — the agent template (``target_kind=agent``) or tool
    (``target_kind=tool``) — or, for a ``session`` target, be a session of the caller's, exactly as
    the route create checks it. ``greeting_template``
    may reference at most the ``{pairing_code}`` placeholder and a blank template is refused
    (``null`` = no greeting), both enforced by the model. No key is bound and no authority
    delegated: this is inert operator config. Returns
    ``{"created", "target_kind", "target_name", "config"}``.
    """
    # Validate the whole body at the operation, not the edge: the MCP tool and a direct
    # call take these flat parameters and bypass the HTTP extractor.
    config = validate_body(
        TargetConversationConfig,
        {
            "target_kind": target_kind,
            "target_name": target_name,
            "multichannel": multichannel,
            "greeting_template": greeting_template,
            "state_binding": state_binding,
        },
        "conversation config",
    )
    manager = _require_backend()
    await assert_references_resolve(
        conversation_target_reference("conversation config target", config.target_kind, config.target_name)
    )
    if config.target_kind == "session":
        await assert_session_target_owned(config.target_kind, config.target_name, caller())
    from tai42_skeleton.conversations.target_config import write_target_config

    # The write service attaches the binding's templates and stores the row; a refused binding is
    # a 4xx that persists no config, a store fault a 500.
    with definition_door("conversation config"):
        created = await write_target_config(config, store=manager.target_configs)
    return {
        "created": created,
        "target_kind": config.target_kind,
        "target_name": config.target_name,
        "config": config.model_dump(mode="json"),
    }


@operation(
    summary="Delete a conversation target config",
    tags=["conversations"],
    destructive=True,
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    response_model=ConversationConfigDeleteResult,
)
async def delete_conversation_config(target_kind: str, target_name: str) -> dict[str, Any]:
    """Delete the per-target config for ``(target_kind, target_name)``.

    An unknown key is a loud 404; a malformed key is a 400. Returns ``{"removed", "target_kind", "target_name"}``.
    """
    _validate_target_key(target_kind, target_name)
    removed = await _require_backend().target_configs.delete(target_kind, target_name)
    if not removed:
        raise NotFoundError(f"conversation config not found: {target_kind}/{target_name}")
    return {"removed": True, "target_kind": target_kind, "target_name": target_name}
