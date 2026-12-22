"""A record's fire at a session or an agent target: its input shaped, then handed over as one input of a session.

The start program's output, where the record sets one, is the whole input; else the record's default input is. The
record's state binding then runs its injections over it under the fire's state context, and the hand-over writes it.
A program or a binding that leaves an empty input, or adds a media the platform does not hold, fails as that step
before the hand-over: a media the default input names is the input's own, and any other one the step adds is admitted
by the one hold rule, claimed by nothing. The input record stores the shaped input and the binding where a program or
a binding shaped it, its text and attachments being the shaped ones, its media claimed by the input's write.
"""

from __future__ import annotations

from tai42_contract.sessions import HandedInput, RecordInputFire, SessionInput

from tai42_skeleton.app import instance
from tai42_skeleton.interactions.hand_over import AgentTarget, SessionHandOver, SessionTarget, hand_over
from tai42_skeleton.operations.sessions.session_map import RecordKeyClaim
from tai42_skeleton.operations.sessions.session_views import caller
from tai42_skeleton.sessions.input_admission import admit_shaped_input
from tai42_skeleton.sessions.input_binding import InputBinding, bind_input
from tai42_skeleton.sessions.input_shaping import ShapedInput, program_built_input
from tai42_skeleton.sessions.input_step_refusal import refused_as_binding_failure, refused_as_start_program_failure


def _target(fire: RecordInputFire) -> SessionTarget | AgentTarget:
    if fire.target_kind == "session":
        return SessionTarget(fire.target_name)
    origin = fire.origin
    claim = None if origin is None else RecordKeyClaim(kind=origin.record.kind, name=origin.record.name, key=origin.key)
    return AgentTarget(fire.target_name, claim)


def _body(shaped: ShapedInput) -> SessionInput:
    return SessionInput(text=shaped.text, attachments=shaped.attachments)


async def hand_over_record_input(fire: RecordInputFire) -> HandedInput:
    """Shape ``fire``'s input and hand it over as one input of its target's session.

    A built input of another shape, an empty one or one adding a media the platform does not hold raises
    :class:`~tai42_kit.interactions.start_program.StartProgramError`; a failed injection, or an input the binding
    leaves that is empty or adds such a media, :class:`~tai42_skeleton.sessions.input_binding.InputBindingError`;
    the input seam's refusals raise as they are.
    """
    principal = caller()
    own = fire.default_input.attachments
    if fire.built is not None:
        shaped = program_built_input(fire.built)
        with refused_as_start_program_failure():
            await admit_shaped_input(shaped, principal=principal, admitted=own)
    else:
        shaped = ShapedInput(text=fire.default_input.text, attachments=own)
    binding = None
    if fire.state_binding is not None and fire.state_context is not None:
        bound = await bind_input(instance.app, fire.state_binding, fire.state_context, shaped)
        with refused_as_binding_failure():
            await admit_shaped_input(bound, principal=principal, admitted=[*own, *shaped.attachments])
        shaped = bound
        binding = InputBinding(state_binding=fire.state_binding, state_context=fire.state_context)
    stores_shaped = fire.built is not None or binding is not None
    return await hand_over(
        SessionHandOver(
            target=_target(fire),
            input_id=fire.input_id,
            body=_body(shaped),
            shaped=shaped if stores_shaped else None,
            binding=binding,
        )
    )


__all__ = ["hand_over_record_input"]
