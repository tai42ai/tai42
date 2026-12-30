"""A hook's fire at a session or an agent target: one input of a session, its key the hook's subject's.

Under the fire's bind and its state context the hook's start program runs over the event payload: what it builds is
the whole input, null builds none and the fire delivers nothing. Without a program the hook's stored input is the
input, else the payload as JSON text. A trigger link's tool arguments shape a tool target's run alone. An agent
target's session is the one the map gives the hook and the value its subject's ``key_expr`` read over the payload,
else the hook's name.
"""

from __future__ import annotations

import json
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.hooks.models import HookParams
from tai42_contract.sessions import HandedInput, SessionInput, SessionOrigin, SessionOriginRecord
from tai42_contract.states import StateContext
from tai42_kit.interactions import door_contract_view
from tai42_kit.interactions.record_fire import record_input_fire


def _fire_key(hook: HookParams, context: StateContext) -> str:
    """The key an agent target's session is mapped under: the subject's key read for the fire, else the hook's name."""
    if hook.subject is None or context.candidates is None:
        return hook.name
    return context.candidates.by_kind[hook.subject.kind]


async def fire_hook_input(
    hook: HookParams, payload: dict[str, Any], context: StateContext, *, input_id: str
) -> HandedInput | None:
    """Hand one fire of ``hook`` at its session or agent target over as the input ``input_id``.

    ``None`` where its start program built none. Runs under the fire's bind and ``context``, the fire's state context;
    the start program alone composes in the hook owner's view of the jq library.
    """
    if hook.target_kind == "tool":
        raise ValueError(f"hook {hook.name!r} targets a tool; its fire is a visit")
    async with door_contract_view(hook, hook.owner):
        fire = await record_input_fire(
            hook.target_kind,
            hook.target_name,
            origin=SessionOrigin(record=SessionOriginRecord(kind="hook", name=hook.name), key=_fire_key(hook, context)),
            input_id=input_id,
            default_input=hook.input if hook.input is not None else SessionInput(text=json.dumps(payload, default=str)),
            document=payload,
            contract=hook,
            state_binding=hook.state_binding,
            binding_owner=hook.owner,
            context=context,
        )
    return None if fire is None else await tai42_app.interactions.hand_over_record_input(fire)


__all__ = ["fire_hook_input"]
