"""The state binding an input's turn runs under: its injections before the turn, its updates at the turn's end.

The binding is settled and its injections run, before the turn starts, through the door's outermost run over the shaped
input, under the state context the input's door gives; the settled attaches and that context are stored with the input,
so whichever holder ends the turn applies the updates to the same records, under the same context, over the input as the
injections left it. They are recorded as one set under the input, so an apply made again writes none of them. An update
held ``on: outcome`` waits for the turn's reply; a turn that answers no reply has none to wait for, and drops it
unapplied.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError
from tai42_contract.states import SettledAttach, StateBinding, StateContext
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.states.context import state_context
from tai42_skeleton.tools.door_run import door_run
from tai42_skeleton.tools.run_value import serialize_tool_result
from tai42_skeleton.tools.state_binding import apply_binding_updates, run_attaches

if TYPE_CHECKING:
    from tai42_skeleton.app.server import TaiMCP


class InputBindingError(Exception):
    """The input's state binding failed on its turn: its injections, the input they left, or its updates."""


class InputBinding(BaseModel):
    """The state binding an input's turn runs under, as it was settled for the input, and the context it runs under."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    attaches: list[SettledAttach]
    state_context: StateContext


def _binding_door(context: StateContext) -> str:
    """The door id a binding run under ``context`` writes as: the target its context scopes."""
    if context.candidates is None:
        raise InputBindingError(f"the state context of door {context.door!r} names no target the binding writes as")
    return context.candidates.target_name


async def bind_input(
    app: TaiMCP,
    binding: StateBinding,
    context: StateContext,
    written: ShapedInput,
    *,
    owner: str | None,
) -> BoundInput:
    """Settle ``binding`` over ``written`` under ``context`` and run its injections: the input bound to it.

    ``owner`` is the owner of the hook, schedule or conversation route the input came by, ``None`` where the caller
    gave the binding. An injection that fails, or leaves an input of another shape, raises :class:`InputBindingError`.
    """
    run_input: dict[str, Any] = written.model_dump(mode="json")
    try:
        with state_context(context):
            async with door_run(
                app, run_attaches(binding, owner=owner), run_input, _binding_door(context), run_delivery_id=None
            ) as run:
                run.observe_park()
    except InputBindingError:
        raise
    except Exception as exc:
        raise InputBindingError(f"state binding injection failed: {error_text(exc)}") from exc
    try:
        shaped = ShapedInput.model_validate(run_input)
    except ValidationError as exc:
        raise InputBindingError(f"state binding left an input of another shape: {exc}") from exc
    return BoundInput(InputBinding(attaches=run.attaches, state_context=context), shaped)


def _without_outcome_updates(attaches: list[SettledAttach]) -> list[SettledAttach]:
    """``attaches`` less every update they hold ``on: outcome``."""
    return [
        attach.model_copy(update={"updates": [settled for settled in attach.updates if settled.update.on != "outcome"]})
        for attach in attaches
    ]


@dataclass(frozen=True, slots=True)
class BoundInput:
    """An input bound to its state binding: the binding and the input its injections left, the updates' ``$input``."""

    binding: InputBinding
    shaped: ShapedInput

    async def apply_updates(self, app: TaiMCP, value: JsonValue, *, input_id: str, answers_reply: bool) -> None:
        """Apply the binding's updates over the turn's ``value`` under the stored context, once per input ``input_id``.

        ``answers_reply`` is whether the turn answers a reply; where it answers none, an ``on: outcome`` update is
        dropped unapplied. A failed update raises :class:`InputBindingError`.
        """
        context = self.binding.state_context
        attaches = self.binding.attaches if answers_reply else _without_outcome_updates(self.binding.attaches)
        try:
            with state_context(context):
                await apply_binding_updates(
                    app,
                    attaches,
                    self.shaped.model_dump(mode="json"),
                    serialize_tool_result(value),
                    _binding_door(context),
                    idempotency_scope=f"session-input:{input_id}",
                )
        except InputBindingError:
            raise
        except Exception as exc:
            raise InputBindingError(f"state binding update failed: {error_text(exc)}") from exc


__all__ = ["BoundInput", "InputBinding", "InputBindingError", "bind_input"]
