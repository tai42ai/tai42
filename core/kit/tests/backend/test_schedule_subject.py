"""The schedule-subject carrier: stamped at creation (where "this is a schedule" is
known), popped and re-established as the ``schedule`` state context at the fire."""

from __future__ import annotations

import pytest
from tai42_contract.backend import SCHEDULE_NAME_KEY
from tai42_contract.states import StateBinding, StateSubject

from tai42_kit.backend.callback import prepare_backend_kwargs
from tai42_kit.utils.schedule_subject import (
    SCHEDULE_CONTRACT_ARG,
    SCHEDULE_DOOR_ARG,
    SCHEDULE_EXECUTION_FINGERPRINT_ARG,
    SCHEDULE_EXECUTION_KEY_ARG,
    SCHEDULE_STAMPED_DOOR_OPTS,
    SCHEDULE_STATE_BINDING_ARG,
    SCHEDULE_STATE_BINDING_REQUEST_KEY,
    SCHEDULE_SUBJECT_ARG,
    ReservedScheduleKeyError,
    assert_no_reserved_schedule_keys,
    pop_schedule_door,
    pop_schedule_state_binding,
    pop_schedule_subject,
    schedule_create_fire,
    schedule_subject_context,
)
from tai42_kit.utils.state_context import current_state_context

_BINDING = {"states": [{"state": "status", "subject_expr": {"content": ".subject.key"}, "templates": ["summary"]}]}


def _func(subject=None, backend_tool_name=None, **_: object) -> None:
    """A stand-in dispatch target whose signature carries the kwargs the wrapper strips."""


_SUBJECT = {"target_kind": "tool", "target_name": "assistant", "kind": "person", "key": "p-1"}


async def test_scheduled_prepare_forwards_a_plain_subject_kwarg_untouched() -> None:
    # ``subject`` is never a door signal the kit reads out of a tool's kwargs: a tool whose OWN
    # argument is named ``subject`` carries it like any argument and the scheduled preparer forwards
    # it untouched. The door's subject rides the reserved :data:`SCHEDULE_SUBJECT_ARG`, stamped by the
    # create door, not derived here.
    with schedule_create_fire():
        kwargs = await prepare_backend_kwargs(
            _func, "backend_tool_name", "greet", {"subject": "a plain string", "message": "hi"}, scheduled=True
        )
    assert kwargs["subject"] == "a plain string"
    assert kwargs["message"] == "hi"


async def test_scheduled_prepare_outside_the_create_fire_is_refused() -> None:
    # A ``<tool>_schedule_task`` branch named directly at the run-tool/MCP edge reaches the scheduled
    # preparer with no create fire on the stack — refused loudly so its reserved keys never reach a fire.
    with pytest.raises(ReservedScheduleKeyError, match="schedule-create door"):
        await prepare_backend_kwargs(_func, "backend_tool_name", "greet", {"message": "hi"}, scheduled=True)


async def test_scheduled_prepare_stamps_the_schedule_door_signal_on_a_plain_job() -> None:
    # A plain schedule carries no subject, identity or contract; the schedule door's signal rides it
    # anyway, so its fire deposits the ``schedule`` door.
    with schedule_create_fire():
        kwargs = await prepare_backend_kwargs(_func, "backend_tool_name", "greet", {"message": "hi"}, scheduled=True)
    assert kwargs[SCHEDULE_DOOR_ARG] is True
    assert not set(SCHEDULE_STAMPED_DOOR_OPTS) & set(kwargs)


def test_pop_schedule_door_strips_the_signal() -> None:
    kwargs = {SCHEDULE_DOOR_ARG: True, "message": "hi"}
    assert pop_schedule_door(kwargs) is True
    assert kwargs == {"message": "hi"}
    assert pop_schedule_door(kwargs) is False
    with pytest.raises(TypeError, match=SCHEDULE_DOOR_ARG):
        pop_schedule_door({SCHEDULE_DOOR_ARG: "yes"})


async def test_unscheduled_prepare_refuses_a_forged_schedule_door_signal() -> None:
    with pytest.raises(ReservedScheduleKeyError, match=SCHEDULE_DOOR_ARG):
        await prepare_backend_kwargs(_func, "backend_tool_name", "greet", {SCHEDULE_DOOR_ARG: True})


def test_schedule_subject_context_with_no_subject_deposits_the_door_with_none() -> None:
    with schedule_subject_context(None):
        context = current_state_context()
    assert context is not None
    assert (context.door, context.candidates, context.thread, context.actor) == ("schedule", None, None, None)


async def test_unscheduled_prepare_stamps_nothing() -> None:
    kwargs = await prepare_backend_kwargs(_func, "backend_tool_name", "greet", {"subject": _SUBJECT})
    assert SCHEDULE_SUBJECT_ARG not in kwargs
    assert SCHEDULE_DOOR_ARG not in kwargs
    # A plain ``subject`` tool kwarg is the tool's own argument, forwarded untouched.
    assert kwargs["subject"] == _SUBJECT


def test_pop_schedule_subject_strips_and_parses() -> None:
    kwargs = {SCHEDULE_SUBJECT_ARG: _SUBJECT, "other": 1}
    subject = pop_schedule_subject(kwargs)
    assert subject == StateSubject.model_validate(_SUBJECT)
    assert SCHEDULE_SUBJECT_ARG not in kwargs
    assert kwargs == {"other": 1}


def test_pop_schedule_subject_none_when_absent() -> None:
    assert pop_schedule_subject({"other": 1}) is None


def test_pop_schedule_subject_raises_on_a_malformed_value() -> None:
    with pytest.raises(ValueError, match="StateSubject"):
        pop_schedule_subject({SCHEDULE_SUBJECT_ARG: {"kind": "person"}})


# -- the door-layer state binding rides the SAME kit seam --------------------
async def test_scheduled_prepare_stamps_the_binding_and_pops_the_raw_key() -> None:
    with schedule_create_fire():
        kwargs = await prepare_backend_kwargs(
            _func, "backend_tool_name", "greet", {"state_binding": _BINDING, "message": "hi"}, scheduled=True
        )
    # The binding is stamped under the reserved arg and its plain request key is POPPED so the base
    # tool never sees it (tools stay pure).
    assert kwargs[SCHEDULE_STATE_BINDING_ARG] == _BINDING
    assert "state_binding" not in kwargs
    assert kwargs["message"] == "hi"


async def test_unscheduled_prepare_refuses_a_reserved_state_binding_key() -> None:
    # A background task tool's caller never supplies the reserved request-field binding; the platform
    # stamps it only on the create door's recurring (scheduled) path, so one on a task job is a forgery
    # refused loudly — never a silently forwarded key.
    with pytest.raises(ReservedScheduleKeyError, match="state_binding"):
        await prepare_backend_kwargs(_func, "backend_tool_name", "greet", {"state_binding": _BINDING}, scheduled=False)


@pytest.mark.parametrize(
    "reserved_key",
    [
        SCHEDULE_SUBJECT_ARG,
        SCHEDULE_STATE_BINDING_ARG,
        SCHEDULE_EXECUTION_KEY_ARG,
        SCHEDULE_EXECUTION_FINGERPRINT_ARG,
        SCHEDULE_CONTRACT_ARG,
        SCHEDULE_STATE_BINDING_REQUEST_KEY,
    ],
)
async def test_unscheduled_prepare_refuses_each_forged_reserved_key(reserved_key: str) -> None:
    # Every reserved door key a caller could forge on a background task job is refused at the shared
    # kit chokepoint BEFORE the ambient fire is stamped, so it can never survive to ``backend_fire``.
    with pytest.raises(ReservedScheduleKeyError, match="reserved schedule"):
        await prepare_backend_kwargs(
            _func, "backend_tool_name", "greet", {reserved_key: {"x": 1}, "message": "hi"}, scheduled=False
        )


async def test_unscheduled_prepare_allows_the_exempt_cadence_name() -> None:
    # The cadence name is the caller's own key (its revocation handle), the single exemption; a task job
    # carrying it is not refused.
    kwargs = await prepare_backend_kwargs(
        _func, "backend_tool_name", "greet", {SCHEDULE_NAME_KEY: "nightly", "message": "hi"}, scheduled=False
    )
    assert kwargs[SCHEDULE_NAME_KEY] == "nightly"


def test_assert_no_reserved_schedule_keys_names_the_offending_key() -> None:
    with pytest.raises(ReservedScheduleKeyError, match=SCHEDULE_EXECUTION_KEY_ARG):
        assert_no_reserved_schedule_keys({SCHEDULE_EXECUTION_KEY_ARG: "victim", "message": "hi"})
    # A clean mapping and the exempt cadence name both pass without raising.
    assert_no_reserved_schedule_keys({"message": "hi", SCHEDULE_NAME_KEY: "nightly"})


def test_stamped_door_opts_are_the_create_stamped_reserved_keys() -> None:
    # The opts a schedule branch widens its signature with are exactly the reserved keys the create
    # door stamps (the subject, the firing identity pair + the door contract) and the worker's
    # ``backend_fire`` pop reads back — never the binding, which the branch re-stamps after validation.
    assert set(SCHEDULE_STAMPED_DOOR_OPTS) == {
        SCHEDULE_SUBJECT_ARG,
        SCHEDULE_EXECUTION_KEY_ARG,
        SCHEDULE_EXECUTION_FINGERPRINT_ARG,
        SCHEDULE_CONTRACT_ARG,
    }


async def test_scheduled_prepare_preserves_the_create_stamped_keys() -> None:
    # The create door stamps these onto the recurring arguments before dispatch; the scheduled preparer
    # leaves them untouched (unlike the binding it re-stamps) so they ride the stored job to the worker
    # fire, where ``backend_fire`` pops them into the subject, firing identity and door contract.
    contract = {"resume_expr": {"content": "."}}
    with schedule_create_fire():
        kwargs = await prepare_backend_kwargs(
            _func,
            "backend_tool_name",
            "greet",
            {
                SCHEDULE_SUBJECT_ARG: _SUBJECT,
                SCHEDULE_EXECUTION_KEY_ARG: "svc-key",
                SCHEDULE_EXECUTION_FINGERPRINT_ARG: "fp-1",
                SCHEDULE_CONTRACT_ARG: contract,
                "message": "hi",
            },
            scheduled=True,
        )
    assert kwargs[SCHEDULE_SUBJECT_ARG] == _SUBJECT
    assert kwargs[SCHEDULE_EXECUTION_KEY_ARG] == "svc-key"
    assert kwargs[SCHEDULE_EXECUTION_FINGERPRINT_ARG] == "fp-1"
    assert kwargs[SCHEDULE_CONTRACT_ARG] == contract


def test_pop_schedule_state_binding_strips_and_parses() -> None:
    kwargs = {SCHEDULE_STATE_BINDING_ARG: _BINDING, "other": 1}
    binding = pop_schedule_state_binding(kwargs)
    assert binding == StateBinding.model_validate(_BINDING)
    assert kwargs == {"other": 1}


def test_pop_schedule_state_binding_raises_on_a_malformed_value() -> None:
    with pytest.raises(ValueError, match=r"[Ss]tate"):
        pop_schedule_state_binding({SCHEDULE_STATE_BINDING_ARG: {"states": [{"no_subject": True}]}})
