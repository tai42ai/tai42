"""The state binding an input's turn runs under: its injections before the turn, its updates at the turn's end.

The injections run, before the turn starts, through the door's outermost run over the shaped input, under the state
context the input's door gives; the binding and that context are stored with the input, so whichever holder ends the
turn applies the updates under the same context over the input as the injections left it. An update whose author gives
it no ``op_id`` is keyed by the input and its place in the binding, so an apply made again changes nothing. An update
held ``on: outcome`` waits for the turn's reply; a turn that answers no reply has none to wait for, and drops it
unapplied.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError
from tai42_contract.states import StateBinding, StateContext

from tai42_skeleton.runs.recorded_values import error_text
from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.states.context import state_context
from tai42_skeleton.tools.door_run import door_run
from tai42_skeleton.tools.run_value import serialize_tool_result
from tai42_skeleton.tools.state_binding import apply_binding_updates

if TYPE_CHECKING:
    from tai42_skeleton.app.server import TaiMCP


class InputBindingError(Exception):
    """The input's state binding failed on its turn: its injections, the input they left, or its updates."""


class InputBinding(BaseModel):
    """The state binding an input's turn runs under, as it was read for the input, and the context it runs under."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    state_binding: StateBinding
    state_context: StateContext


def _binding_door(context: StateContext) -> str:
    """The door id a binding run under ``context`` writes as: the target its context scopes."""
    if context.candidates is None:
        raise InputBindingError(f"the state context of door {context.door!r} names no target the binding writes as")
    return context.candidates.target_name


async def bind_input(app: TaiMCP, binding: StateBinding, context: StateContext, written: ShapedInput) -> ShapedInput:
    """Run ``binding``'s injections over ``written`` under ``context``: the input they leave.

    An injection that fails, or leaves an input of another shape, raises :class:`InputBindingError`.
    """
    run_input: dict[str, Any] = written.model_dump(mode="json")
    try:
        with state_context(context):
            async with door_run(app, binding, run_input, _binding_door(context)) as run:
                run.observe_park()
    except InputBindingError:
        raise
    except Exception as exc:
        raise InputBindingError(f"state binding injection failed: {error_text(exc)}") from exc
    try:
        return ShapedInput.model_validate(run_input)
    except ValidationError as exc:
        raise InputBindingError(f"state binding left an input of another shape: {exc}") from exc


def _without_outcome_updates(binding: StateBinding) -> StateBinding:
    """``binding`` less every update it holds ``on: outcome``."""
    return binding.model_copy(
        update={
            "states": [
                attach.model_copy(update={"updates": [update for update in attach.updates if update.on != "outcome"]})
                for attach in binding.states
            ]
        }
    )


@dataclass(frozen=True, slots=True)
class BoundInput:
    """An input bound to its state binding: the binding and the input its injections left, the updates' ``$input``."""

    binding: InputBinding
    shaped: ShapedInput

    @property
    def holds_outcome_updates(self) -> bool:
        """Whether an update of the binding is held for the turn's reply (``on: outcome``)."""
        return any(update.on == "outcome" for attach in self.binding.state_binding.states for update in attach.updates)

    async def apply_updates(self, app: TaiMCP, value: JsonValue, *, input_id: str, answers_reply: bool) -> None:
        """Apply the binding's updates over the turn's ``value`` under the stored context, once per input ``input_id``.

        ``answers_reply`` is whether the turn answers a reply; where it answers none, an ``on: outcome`` update is
        dropped unapplied. A failed update raises :class:`InputBindingError`.
        """
        context = self.binding.state_context
        binding = self.binding.state_binding if answers_reply else _without_outcome_updates(self.binding.state_binding)
        try:
            with state_context(context):
                await apply_binding_updates(
                    app,
                    binding,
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
