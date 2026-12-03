"""Op-level oracles for the scheduling operations.

The route oracles (``tests/routers/test_schedules.py``) pin the enveloped surface;
these pin the ops directly, including the paths the tool-dispatching doors share.
``list_schedules`` / ``create_schedule`` / ``delete_schedule`` each dispatch a NAMED
tool, so each discriminates an ``UnknownToolError`` by name: one naming a DIFFERENT tool
than the door asked for is the inner dispatch's own failure, so it becomes a structured
``OperationFailedError`` (500) like any other raise during execution, never a verdict
about the tool the door asked for — including when the name is the door's SIBLING marker
tool, which is still not the tool that door asked for. One naming the door's OWN tool is
that tool's absence, and each door answers it honestly: ``NotSupportedError`` (501) for
``list_schedules`` / ``delete_schedule`` (their marker tool passed the presence pre-check
and vanished before the dispatch) and ``BadRequestError`` (400) for ``create_schedule``,
whose named tool is the caller's and is checked by the write doors' reference check.
``server_datetime`` dispatches no tool at all — it reads the platform's own clock, so it
needs no backend and answers unconditionally. A typed ``OperationError`` from the
dispatch seam passes through untouched — a ``PermissionDeniedError`` 403, or the retriable
``OperationSurfaceUnsettledError`` (503) the seam's execution authorization raises while
the operation surface is being rebuilt.

These doors are authed but not admin-fenced, so the 500s pin a BOUNDED message: the
door's own sentence plus the failure's exception class (or the inner tool's name),
never the caught exception's text. The compensating control is pinned alongside it —
the detail the caller is denied lands SERVER-side, as one ERROR record from the ops
logger carrying the original exception, so the traceback still names what the bounded
message drops (a backend's host and port). List's and delete's 501 leaves its own server
record — a WARNING naming the door and the marker tool that passed the pre-check and did
not resolve at the dispatch. Server-datetime's 501, create's 400 and every typed
passthrough pin the opposite: no record at all — neither absence is an anomaly, and a
passthrough is the tool's own answer rather than a failure of the door.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from tai42_contract.app import tai42_app
from tai42_contract.backend import (
    SCHEDULE_CADENCE_KEY,
    SCHEDULE_DELETE_TOOL,
    SCHEDULE_LIST_TOOL,
    SCHEDULE_NAME_KEY,
    CrontabCadence,
    ScheduleCreate,
)
from tai42_contract.errors import UnavailableError
from tai42_kit.utils.schedule_export import assert_platform_schedule_export

from tai42_skeleton.authz.resolver import OperationSurfaceUnsettledError
from tai42_skeleton.operations import BadRequestError, NotFoundError, NotSupportedError, OperationFailedError
from tai42_skeleton.operations import schedules as schedules_ops
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.tools.binding import UnknownToolError

from .._fakes.access_control_gate import set_access_control
from .._fakes.caller_identity import bound_caller_identity


class _FakeTools:
    def __init__(self, registered: set[str], *, run_exc: Exception | None = None, run_result: object = None) -> None:
        self._registered = registered
        self._run_exc = run_exc
        self._run_result = run_result

    async def get_tools(self) -> dict:
        return {name: SimpleNamespace(name=name) for name in self._registered}

    async def has_tool(self, key: str) -> bool:
        return key in self._registered

    async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras: object = None) -> object:
        if self._run_exc is not None:
            raise self._run_exc
        if key not in self._registered:
            raise UnknownToolError(key)
        return self._run_result


class _FakeScheduleInteractions:
    """The interactions facade the run-once schedule door drives through: a ``visit`` that deposits
    the door binding around ``start`` alone and an empty ``$parked`` source."""

    async def list_parked_for(self, context: object) -> list:
        return []

    async def visit(self, *, target_name, cancel, resume, start, extras, state_binding=None, receives_outcome=True):
        from tai42_contract.interactions import VisitOutcome
        from tai42_contract.tools import ToolInvocation, reset_current_tool_invocation, set_current_tool_invocation

        result = None
        if start is not None:
            token = (
                set_current_tool_invocation(ToolInvocation(tool_name=target_name, state_binding=state_binding))
                if state_binding is not None
                else None
            )
            try:
                result = await start(extras)
            finally:
                if token is not None:
                    reset_current_tool_invocation(token)
        return VisitOutcome(
            action="started" if start is not None else "none",
            kind="result" if start is not None else "none",
            result=result,
        )


@pytest.fixture(autouse=True)
def _access_control_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Access control OFF unless a case turns it on: a recurring create then names no key."""
    set_access_control(monkeypatch, enable=False)


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch, serve_tools):
    def _install(fake: _FakeTools) -> _FakeTools:
        serve_tools(*fake._registered)
        monkeypatch.setattr(
            tai42_app,
            "_impl",
            SimpleNamespace(
                tools=fake,
                interactions=_FakeScheduleInteractions(),
                storage=SimpleNamespace(resource_manager=None),
            ),
        )
        return fake

    return _install


_MARKERS = {"backend_list_schedules", "backend_delete_schedule"}
_EVERY_MINUTE = CrontabCadence()


def _assert_logged_server_side(caplog: pytest.LogCaptureFixture, detail: str) -> None:
    """Exactly one ERROR record from the schedules ops logger, carrying the caught
    exception, with ``detail`` present in the formatted log. ``detail`` is asserted
    against the FULL server-side record — the caught exception's own text, reaching the
    log through the attached traceback — which covers both what the bounded client
    message withholds (a backend's host and port) and what it does show (the inner tool's
    name on a mismatched unknown-tool error)."""
    errors = [r for r in caplog.records if r.levelno == logging.ERROR and r.name == schedules_ops.logger.name]
    assert len(errors) == 1
    assert errors[0].exc_info is not None
    # Formatting the record renders its own message and appends the attached traceback,
    # so ``detail`` is pinned to THAT record rather than to anything else the capture
    # happens to hold.
    assert detail in logging.Formatter().format(errors[0])


def _assert_warned_server_side(caplog: pytest.LogCaptureFixture, door: str, tool_name: str) -> None:
    """Exactly one WARNING record from the schedules ops logger, naming the door and the
    tool that did not resolve at the dispatch."""
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and r.name == schedules_ops.logger.name]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert door in message
    assert tool_name in message


def _assert_nothing_logged_server_side(caplog: pytest.LogCaptureFixture) -> None:
    """No record at all from the schedules ops logger, at any level. Silence is the
    contract wherever the outcome is not an anomaly: a caller naming a tool that is not
    registered is an ordinary caller error the 404 already answers in full; and a typed
    ``OperationError`` from the dispatch seam is the tool's own answer delivered to the
    caller intact, a routine refusal such as a 403 rather than a server-side failure.
    Pinning the absence keeps a later log line from turning any of them into per-request
    noise."""
    assert [r for r in caplog.records if r.name == schedules_ops.logger.name] == []


async def test_list_501_without_backend(install) -> None:
    install(_FakeTools(set()))
    with pytest.raises(NotSupportedError, match="no installed backend"):
        await schedules_ops.list_schedules()


async def test_list_raise_during_execution_is_500(install, caplog) -> None:
    # The backend is installed and its list tool ran; a raise from that body is a
    # structured OperationFailedError (500) naming the door and the exception class, never an
    # opaque 500 and never the caught exception's own text — which lands in the log.
    install(_FakeTools(_MARKERS, run_exc=RuntimeError("boom listing at 10.0.0.7:6379")))
    with (
        caplog.at_level(logging.ERROR, logger=schedules_ops.logger.name),
        pytest.raises(OperationFailedError) as caught,
    ):
        await schedules_ops.list_schedules()
    assert caught.value.message == "schedule listing failed (RuntimeError)"
    _assert_logged_server_side(caplog, "10.0.0.7:6379")


async def test_list_vanished_marker_is_501(install, caplog) -> None:
    # The marker tool passed the presence pre-check and did not resolve at the dispatch.
    # It never ran, so the door answers the 501 the next request would answer — never a
    # 500 blaming the tool for "raising during execution". The caller sees a plain 501,
    # so the anomaly is recorded server-side as a WARNING naming the door and the tool.
    install(_FakeTools(_MARKERS, run_exc=UnknownToolError(SCHEDULE_LIST_TOOL)))
    with (
        caplog.at_level(logging.WARNING, logger=schedules_ops.logger.name),
        pytest.raises(NotSupportedError, match="no installed backend"),
    ):
        await schedules_ops.list_schedules()
    _assert_warned_server_side(caplog, "list-schedules", SCHEDULE_LIST_TOOL)


async def test_list_maps_unknown_tool_raised_for_another_name_to_structured_500(install, caplog) -> None:
    # The marker tool ran and an ``UnknownToolError`` naming a DIFFERENT tool escaped its
    # body — that inner dispatch's failure, so a structured 500, never a 501. The caught
    # error itself stays server-side on an ERROR record.
    install(_FakeTools(_MARKERS, run_exc=UnknownToolError("some_inner_tool")))
    with (
        caplog.at_level(logging.ERROR, logger=schedules_ops.logger.name),
        pytest.raises(OperationFailedError) as caught,
    ):
        await schedules_ops.list_schedules()
    assert caught.value.message == "schedule listing failed (unknown tool some_inner_tool)"
    _assert_logged_server_side(caplog, "No such tool: some_inner_tool.")


async def test_list_sibling_marker_unknown_tool_is_structured_500(install) -> None:
    # The DELETE marker is not the tool the LIST door asked for, so an ``UnknownToolError``
    # naming it is the inner dispatch's failure like any other foreign name — a structured
    # 500, never the 501 reserved for this door's own marker vanishing.
    install(_FakeTools(_MARKERS, run_exc=UnknownToolError(SCHEDULE_DELETE_TOOL)))
    with pytest.raises(OperationFailedError) as caught:
        await schedules_ops.list_schedules()
    assert caught.value.message == "schedule listing failed (unknown tool backend_delete_schedule)"


async def test_list_permission_denied_passes_through(install, caplog) -> None:
    # A ``PermissionDeniedError`` taken by the tool-dispatch seam is already the caller's
    # answer (403); it passes through typed rather than being flattened into a 500, and
    # records nothing — it is the tool's own answer, not a failure of this door.
    install(_FakeTools(_MARKERS, run_exc=PermissionDeniedError("access denied: listing refused")))
    with (
        caplog.at_level(logging.DEBUG, logger=schedules_ops.logger.name),
        pytest.raises(PermissionDeniedError, match="listing refused"),
    ):
        await schedules_ops.list_schedules()
    _assert_nothing_logged_server_side(caplog)


async def test_list_unsettled_operation_surface_is_503(install, caplog) -> None:
    # Mid-rebuild the dispatch seam's execution authorization cannot decide either way, so
    # it refuses with the retriable ``OperationSurfaceUnsettledError`` — an
    # ``UnavailableError`` (503) and a typed ``OperationError``, so it reaches the caller
    # retriable rather than flattened into a 500, and records nothing.
    unsettled = OperationSurfaceUnsettledError("the operation surface is being rebuilt — retry shortly")
    install(_FakeTools(_MARKERS, run_exc=unsettled))
    with (
        caplog.at_level(logging.DEBUG, logger=schedules_ops.logger.name),
        pytest.raises(UnavailableError, match="retry shortly") as caught,
    ):
        await schedules_ops.list_schedules()
    assert caught.value.status == 503
    _assert_nothing_logged_server_side(caplog)


async def test_server_datetime_reads_the_platform_clock_without_any_tool(install, caplog) -> None:
    # The door dispatches no tool: it reads the platform's own clock and answers the typed
    # server-time structure, needing no backend and no toolbox extra. Nothing is logged —
    # there is no failure path to record.
    install(_FakeTools(set()))
    with caplog.at_level(logging.DEBUG, logger=schedules_ops.logger.name):
        result = await schedules_ops.server_datetime()
    assert set(result) == {"utc", "local", "system"}
    assert result["utc"]["iso"].endswith("+00:00")
    assert isinstance(result["system"]["epoch_nanoseconds"], int)
    _assert_nothing_logged_server_side(caplog)


async def test_create_maps_unknown_tool_raised_for_another_name_to_structured_500(install, caplog) -> None:
    # Same discrimination on the create door: an ``UnknownToolError`` for another name
    # becomes a structured 500 naming that inner tool, not a 404 for the caller-named
    # tool. The caught error itself stays server-side on an ERROR record.
    install(_FakeTools(_MARKERS | {"send"}, run_exc=UnknownToolError("some_inner_tool")))
    with (
        caplog.at_level(logging.ERROR, logger=schedules_ops.logger.name),
        pytest.raises(OperationFailedError) as caught,
    ):
        await schedules_ops.create_schedule("send", {})
    assert caught.value.message == "schedule creation failed (unknown tool some_inner_tool)"
    _assert_logged_server_side(caplog, "No such tool: some_inner_tool.")


async def test_a_create_whose_dispatch_its_door_may_not_start_propagates_the_seams_refusal(install) -> None:
    from tai42_contract.doors import DoorMayNotStartError

    install(_FakeTools(_MARKERS | {"send"}, run_exc=DoorMayNotStartError("model-call", "api:schedules")))
    with pytest.raises(DoorMayNotStartError) as caught:
        await schedules_ops.create_schedule("send", {})
    assert caught.value.message == "a model-call started through door api:schedules, which is not declared to start it"


async def test_create_raise_during_execution_is_500(install, caplog) -> None:
    # The caller-named tool resolved and was scheduled; a raise from that dispatch is a
    # structured OperationFailedError (500) naming the door and the exception class, never a
    # 404 for the caller-named tool and never the caught exception's own text — which
    # lands in the log.
    install(_FakeTools(_MARKERS | {"send"}, run_exc=RuntimeError("boom scheduling at 10.0.0.7:6379")))
    with (
        caplog.at_level(logging.ERROR, logger=schedules_ops.logger.name),
        pytest.raises(OperationFailedError) as caught,
    ):
        await schedules_ops.create_schedule("send", {})
    assert caught.value.message == "schedule creation failed (RuntimeError)"
    _assert_logged_server_side(caplog, "10.0.0.7:6379")


async def test_create_permission_denied_from_the_dispatch_passes_through(install, caplog) -> None:
    # Distinct from the pre-dispatch authorization denial below: this ``PermissionDeniedError``
    # comes from the tool-dispatch seam itself and is already the caller's answer (403),
    # so it passes through typed rather than being flattened into a 500, and records
    # nothing — it is the tool's own answer, not a failure of this door.
    install(_FakeTools(_MARKERS | {"send"}, run_exc=PermissionDeniedError("access denied: dispatch refused")))
    with (
        caplog.at_level(logging.DEBUG, logger=schedules_ops.logger.name),
        pytest.raises(PermissionDeniedError, match="dispatch refused"),
    ):
        await schedules_ops.create_schedule("send", {})
    _assert_nothing_logged_server_side(caplog)


async def test_create_authorizes_the_submitted_tool_with_the_translated_dispatch(install, monkeypatch) -> None:
    # A cadence on a base tool dispatches its ``<tool>_schedule_task`` vehicle: the submitted
    # tool authorized against the live caller is that vehicle, on the exact arguments the
    # dispatch fires — the tool kwargs plus the schedule keys, with a deterministically
    # derived name.
    install(_FakeTools(_MARKERS | {"send", "send_schedule_task"}, run_result="ok"))
    seen: list[tuple] = []

    async def _spy(tool_name, arguments):
        seen.append((tool_name, dict(arguments)))

    monkeypatch.setattr(schedules_ops, "authorize_submitted_tool", _spy)
    out = await schedules_ops.create_schedule("send", {"to": "x"}, cadence=_EVERY_MINUTE)
    assert out == "ok"
    assert len(seen) == 1
    name, arguments = seen[0]
    assert name == "send_schedule_task"
    assert arguments == {
        "to": "x",
        SCHEDULE_NAME_KEY: arguments[SCHEDULE_NAME_KEY],
        SCHEDULE_CADENCE_KEY: _EVERY_MINUTE.model_dump(mode="json"),
    }
    assert arguments[SCHEDULE_NAME_KEY].startswith("send_")


async def test_create_binds_the_platform_s_schedule_write_around_the_recurring_dispatch(install, monkeypatch) -> None:
    # The recurring branch dispatch runs INSIDE the platform's own schedule write, so the branch
    # preparer trusts the reserved keys stamped just before it. A caller who names the branch directly
    # reaches that preparer with the marker off (proven at the kit chokepoint) and is refused; here the
    # create door's own dispatch is proven to carry the marker, and to reset it once the dispatch ends.
    from tai42_kit.utils.schedule_subject import in_platform_schedule_write

    seen: dict[str, bool] = {}

    class _RecordingTools(_FakeTools):
        async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras: object = None):
            seen["in_write"] = in_platform_schedule_write()
            return await super().run_tool(key, arguments, offload_sync=offload_sync, extras=extras)

    install(_RecordingTools(_MARKERS | {"send", "send_schedule_task"}, run_result="ok"))

    async def _ok(tool_name, arguments):
        return None

    monkeypatch.setattr(schedules_ops, "authorize_submitted_tool", _ok)
    assert in_platform_schedule_write() is False
    out = await schedules_ops.create_schedule("send", {"to": "x"}, cadence=_EVERY_MINUTE)
    assert out == "ok"
    assert seen["in_write"] is True
    assert in_platform_schedule_write() is False


async def test_create_denied_tool_is_refused_before_scheduling(install, monkeypatch) -> None:
    # A denial from the submitted-tool authorization is the caller's 403, raised before the
    # tool is ever dispatched to the scheduling backend.
    install(
        _FakeTools(_MARKERS | {"write_env", "write_env_schedule_task"}, run_exc=RuntimeError("must not be scheduled"))
    )

    async def _deny(tool_name, arguments):
        raise PermissionDeniedError("access denied: POST /api/config/env is not permitted")

    monkeypatch.setattr(schedules_ops, "authorize_submitted_tool", _deny)
    with pytest.raises(PermissionDeniedError, match="not permitted"):
        await schedules_ops.create_schedule("write_env", {"k": "v"}, cadence=_EVERY_MINUTE)


async def test_create_unsettled_operation_surface_is_503(install, monkeypatch) -> None:
    # Mid-rebuild the submitted-tool authorization cannot decide either way, so it refuses
    # with the retriable ``OperationSurfaceUnsettledError`` — an ``UnavailableError``
    # (503), the second source of the status this door declares. It fires before the
    # dispatch, so nothing is scheduled, and it reaches the caller retriable rather than
    # flattened into a 500.
    install(_FakeTools(_MARKERS | {"send", "send_schedule_task"}, run_exc=RuntimeError("must not be scheduled")))

    async def _unsettled(tool_name, arguments):
        raise OperationSurfaceUnsettledError("the operation surface is being rebuilt — retry shortly")

    monkeypatch.setattr(schedules_ops, "authorize_submitted_tool", _unsettled)
    with pytest.raises(UnavailableError, match="retry shortly") as caught:
        await schedules_ops.create_schedule("send", {"to": "x"}, cadence=_EVERY_MINUTE)
    assert caught.value.status == 503


async def test_create_unknown_tool_is_400(install, caplog) -> None:
    # The reference check refuses an unregistered caller-named tool before any dispatch, and
    # nothing is logged: naming a tool that is not registered is an ordinary caller error the
    # response answers in full.
    install(_FakeTools(_MARKERS))  # markers present, target tool absent
    with (
        caplog.at_level(logging.DEBUG, logger=schedules_ops.logger.name),
        pytest.raises(BadRequestError, match=r"^scheduled tool 'typo' is not a registered tool$"),
    ):
        await schedules_ops.create_schedule("typo", {})
    _assert_nothing_logged_server_side(caplog)


async def test_delete_501_without_backend(install) -> None:
    install(_FakeTools(set()))
    with pytest.raises(NotSupportedError, match="no installed backend"):
        await schedules_ops.delete_schedule("nightly")


async def test_delete_raise_during_execution_is_500(install, caplog) -> None:
    # The backend is installed and its delete tool ran; a raise from that body is a
    # structured OperationFailedError (500) naming the door and the exception class, never an
    # opaque 500 and never the caught exception's own text — which lands in the log.
    install(_FakeTools(_MARKERS, run_exc=RuntimeError("boom deleting at 10.0.0.7:6379")))
    with (
        caplog.at_level(logging.ERROR, logger=schedules_ops.logger.name),
        pytest.raises(OperationFailedError) as caught,
    ):
        await schedules_ops.delete_schedule("nightly")
    assert caught.value.message == "schedule deletion failed (RuntimeError)"
    _assert_logged_server_side(caplog, "10.0.0.7:6379")


async def test_delete_vanished_marker_is_501(install, caplog) -> None:
    # The marker tool passed the presence pre-check and did not resolve at the dispatch.
    # It never ran, so the door answers the 501 the next request would answer — never a
    # 500 blaming the tool for "raising during execution". The caller sees a plain 501,
    # so the anomaly is recorded server-side as a WARNING naming the door and the tool.
    install(_FakeTools(_MARKERS, run_exc=UnknownToolError(SCHEDULE_DELETE_TOOL)))
    with (
        caplog.at_level(logging.WARNING, logger=schedules_ops.logger.name),
        pytest.raises(NotSupportedError, match="no installed backend"),
    ):
        await schedules_ops.delete_schedule("nightly")
    _assert_warned_server_side(caplog, "delete-schedule", SCHEDULE_DELETE_TOOL)


async def test_delete_maps_unknown_tool_raised_for_another_name_to_structured_500(install, caplog) -> None:
    # The marker tool ran and an ``UnknownToolError`` naming a DIFFERENT tool escaped its
    # body — that inner dispatch's failure, so a structured 500, never a 501. The caught
    # error itself stays server-side on an ERROR record.
    install(_FakeTools(_MARKERS, run_exc=UnknownToolError("some_inner_tool")))
    with (
        caplog.at_level(logging.ERROR, logger=schedules_ops.logger.name),
        pytest.raises(OperationFailedError) as caught,
    ):
        await schedules_ops.delete_schedule("nightly")
    assert caught.value.message == "schedule deletion failed (unknown tool some_inner_tool)"
    _assert_logged_server_side(caplog, "No such tool: some_inner_tool.")


async def test_delete_sibling_marker_unknown_tool_is_structured_500(install) -> None:
    # The LIST marker is not the tool the DELETE door asked for, so an ``UnknownToolError``
    # naming it is the inner dispatch's failure like any other foreign name — a structured
    # 500, never the 501 reserved for this door's own marker vanishing.
    install(_FakeTools(_MARKERS, run_exc=UnknownToolError(SCHEDULE_LIST_TOOL)))
    with pytest.raises(OperationFailedError) as caught:
        await schedules_ops.delete_schedule("nightly")
    assert caught.value.message == "schedule deletion failed (unknown tool backend_list_schedules)"


async def test_delete_permission_denied_passes_through(install, caplog) -> None:
    # A ``PermissionDeniedError`` taken by the tool-dispatch seam is already the caller's
    # answer (403); it passes through typed rather than being flattened into a 500, and
    # records nothing — it is the tool's own answer, not a failure of this door.
    install(_FakeTools(_MARKERS, run_exc=PermissionDeniedError("access denied: deletion refused")))
    with (
        caplog.at_level(logging.DEBUG, logger=schedules_ops.logger.name),
        pytest.raises(PermissionDeniedError, match="deletion refused"),
    ):
        await schedules_ops.delete_schedule("nightly")
    _assert_nothing_logged_server_side(caplog)


async def test_delete_unsettled_operation_surface_is_503(install, caplog) -> None:
    # Mid-rebuild the dispatch seam's execution authorization cannot decide either way, so
    # it refuses with the retriable ``OperationSurfaceUnsettledError`` — an
    # ``UnavailableError`` (503) and a typed ``OperationError``, so it reaches the caller
    # retriable rather than flattened into a 500, and records nothing.
    unsettled = OperationSurfaceUnsettledError("the operation surface is being rebuilt — retry shortly")
    install(_FakeTools(_MARKERS, run_exc=unsettled))
    with (
        caplog.at_level(logging.DEBUG, logger=schedules_ops.logger.name),
        pytest.raises(UnavailableError, match="retry shortly") as caught,
    ):
        await schedules_ops.delete_schedule("nightly")
    assert caught.value.status == 503
    _assert_nothing_logged_server_side(caplog)


# -- schedule subject validation --------------------------------------

_VALID_SUBJECT = {"target_kind": "tool", "target_name": "assistant", "kind": "person", "key": "p-1"}


async def test_create_stamps_the_top_level_subject_as_the_reserved_door_arg(install) -> None:
    # ``subject`` is the schedule's top-level door field: the create door stamps it onto the recurring
    # dispatch as the reserved ``backend_schedule_subject`` arg (like the firing identity / contract),
    # and ``tool_kwargs`` ride through untouched.
    from tai42_contract.states import StateSubject
    from tai42_kit.utils.schedule_subject import SCHEDULE_SUBJECT_ARG

    dispatched: list[dict] = []

    class _RecordingTools(_FakeTools):
        async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras: object = None):
            dispatched.append(dict(arguments))
            return await super().run_tool(key, arguments, offload_sync=offload_sync, extras=extras)

    install(_RecordingTools(_MARKERS | {"send", "send_schedule_task"}, run_result="ok"))
    out = await schedules_ops.create_schedule(
        "send", {"to": "x"}, cadence=_EVERY_MINUTE, subject=StateSubject.model_validate(_VALID_SUBJECT)
    )
    assert out == "ok"
    (arguments,) = dispatched
    assert arguments[SCHEDULE_SUBJECT_ARG] == _VALID_SUBJECT
    assert arguments["to"] == "x"
    assert "subject" not in arguments


async def test_malformed_subject_is_refused_by_the_model() -> None:
    # A malformed top-level ``subject`` fails the model's ``StateSubject`` validation; the router surfaces it as a 400.
    with pytest.raises(ValidationError):
        ScheduleCreate.model_validate({"tool_name": "send", "subject": {"kind": "person"}})


async def test_run_once_schedule_applies_binding_around_start_without_injecting_it(install, monkeypatch) -> None:
    # The run-once shape dispatches the BASE tool immediately through the schedule door, so the door
    # binding must NOT be injected into its arguments (nothing pops it) — ``visit`` deposits it on the
    # ambient invocation around the started tool alone, like every other door.
    from tai42_contract.states import StateAttach, StateBinding
    from tai42_contract.template import TemplatedText
    from tai42_contract.tools import current_tool_invocation

    binding = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(content=".x"))])
    seen: dict = {}

    class _Tools(_FakeTools):
        async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras: object = None):
            inv = current_tool_invocation()
            seen["binding"] = inv.state_binding if inv is not None else None
            seen["args"] = dict(arguments)
            return "ok"

    install(_Tools(set(_MARKERS) | {"mytool"}))

    async def _noop_check(b, contract) -> None:
        return None

    monkeypatch.setattr(schedules_ops, "check_schedule_definition", _noop_check)

    async def _noop_authz(name, args) -> None:
        return None

    monkeypatch.setattr(schedules_ops, "authorize_submitted_tool", _noop_authz)

    await schedules_ops.create_schedule("mytool", {}, state_binding=binding)
    assert "state_binding" not in seen["args"]  # NOT leaked into the base tool's arguments
    assert seen["binding"] == binding  # deposited on the ambient invocation for the chokepoint


class _OutcomeInteractions(_FakeScheduleInteractions):
    """A run-once door facade whose ``visit`` returns a fixed ``VisitOutcome`` (never starting a tool).

    Lets a test drive ``create_schedule``'s run-once response mapping (``_run_once_response``) for each
    ``VisitOutcome.kind`` a fired door can produce.
    """

    def __init__(self, outcome: object) -> None:
        self._outcome = outcome

    async def visit(self, *, target_name, cancel, resume, start, extras, state_binding=None, receives_outcome=True):
        return self._outcome


def _install_with_interactions(
    monkeypatch: pytest.MonkeyPatch, serve_tools, tools: _FakeTools, interactions: object
) -> None:
    serve_tools(*tools._registered)
    monkeypatch.setattr(
        tai42_app,
        "_impl",
        SimpleNamespace(
            tools=tools,
            interactions=interactions,
            storage=SimpleNamespace(resource_manager=None),
        ),
    )

    async def _noop_authz(name, args) -> None:
        return None

    monkeypatch.setattr(schedules_ops, "authorize_submitted_tool", _noop_authz)


async def test_a_create_without_runs_as_with_access_control_on_is_refused(install, monkeypatch) -> None:
    from tai42_contract.access_control.models import AccessPolicy

    from tai42_skeleton.operations import _authority as authority

    async def _caller() -> authority.Caller:
        return authority.Caller(caller_id="root", policy=AccessPolicy(scopes=["*"]), is_admin=True, owner_claim=None)

    set_access_control(monkeypatch, enable=True)
    monkeypatch.setattr(schedules_ops, "resolve_caller", _caller)
    tools = install(_RecordingTools(set(_MARKERS) | {"mytool", "mytool_schedule_task"}))
    with bound_caller_identity("root"), pytest.raises(BadRequestError) as caught:
        await schedules_ops.create_schedule("mytool", {}, cadence=_EVERY_MINUTE)
    assert caught.value.message == "a schedule needs a key to run as: set runs_as"
    assert tools.ran == []


async def test_a_create_naming_runs_as_with_access_control_off_is_refused(install) -> None:
    tools = install(_RecordingTools(set(_MARKERS) | {"mytool", "mytool_schedule_task"}))
    with pytest.raises(BadRequestError) as caught:
        await schedules_ops.create_schedule("mytool", {}, cadence=_EVERY_MINUTE, runs_as="k-fire")
    assert caught.value.message == "runs_as names a key the owner does not hold"
    assert tools.ran == []


async def test_a_keyless_create_with_access_control_off_stamps_no_identity(install) -> None:
    # The schedule runs as the deployment: no key, no fingerprint on the job — a contract jq included.
    from tai42_contract.template import TemplatedText
    from tai42_kit.utils.schedule_subject import SCHEDULE_RUNS_AS_ARG, SCHEDULE_RUNS_AS_FINGERPRINT_ARG

    dispatched: list[dict] = []

    class _Recording(_FakeTools):
        async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras: object = None):
            dispatched.append(dict(arguments))
            return await super().run_tool(key, arguments, offload_sync=offload_sync, extras=extras)

    install(_Recording(_MARKERS | {"send", "send_schedule_task"}, run_result="ok"))
    out = await schedules_ops.create_schedule(
        "send", {"to": "x"}, cadence=_EVERY_MINUTE, start_expr=TemplatedText(content="{k: .m}")
    )
    assert out == "ok"
    (arguments,) = dispatched
    assert SCHEDULE_RUNS_AS_ARG not in arguments
    assert SCHEDULE_RUNS_AS_FINGERPRINT_ARG not in arguments


async def test_a_run_once_create_without_runs_as_with_access_control_off_fires_now(install) -> None:
    install(_FakeTools(set(_MARKERS) | {"mytool"}, run_result="ran"))
    assert await schedules_ops.create_schedule("mytool", {}) == "ran"


async def test_a_run_once_create_with_access_control_on_fires_now_as_the_caller(install, monkeypatch) -> None:
    from tai42_kit.utils.schedule_subject import SCHEDULE_RUNS_AS_ARG

    from tai42_skeleton.authz.execution_identity import get_execution_identity

    set_access_control(monkeypatch, enable=True)
    dispatched: list[tuple[dict, str | None]] = []

    class _Recording(_FakeTools):
        async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras: object = None):
            bound = get_execution_identity()
            dispatched.append((dict(arguments), bound.principal if bound is not None else None))
            return await super().run_tool(key, arguments, offload_sync=offload_sync, extras=extras)

    install(_Recording(set(_MARKERS) | {"mytool"}, run_result="ran"))
    with bound_caller_identity("root"):
        assert await schedules_ops.create_schedule("mytool", {}) == "ran"
    ((arguments, principal),) = dispatched
    assert SCHEDULE_RUNS_AS_ARG not in arguments
    assert principal == "root"


async def test_a_forged_reserved_schedule_door_key_is_refused(install) -> None:
    # The reserved door kwargs (``backend_schedule_subject`` / ``backend_schedule_contract`` / …) are
    # STAMPED by the platform from validated fields. A create carrying one in its tool arguments could
    # forge the fire's subject, identity, binding or contract, so any ``backend_schedule_``-prefixed
    # key (other than the caller's own ``backend_schedule_name``) is a loud 400 before dispatch.
    install(_FakeTools(set(_MARKERS) | {"mytool"}, run_result="ran"))
    for forged in ("backend_schedule_subject", "backend_schedule_contract"):
        with pytest.raises(BadRequestError, match="reserved schedule door key"):
            await schedules_ops.create_schedule("mytool", {forged: {"x": 1}})


async def test_run_once_returns_the_caller_ask_entries_for_an_asks_outcome(monkeypatch, serve_tools) -> None:
    # A run-once fire whose door asks the caller maps to the parked caller ask entries verbatim.
    from tai42_contract.interactions import ParkedEntry, VisitOutcome

    ask = ParkedEntry(id="c1", status="asking", to="caller", question="proceed?", answer_format="free")
    _install_with_interactions(
        monkeypatch,
        serve_tools,
        _FakeTools(set(_MARKERS) | {"mytool"}),
        _OutcomeInteractions(VisitOutcome(action="started", kind="asks", asks=[ask])),
    )
    result = await schedules_ops.create_schedule("mytool", {})
    assert result == [{"id": "c1", "status": "asking", "to": "caller", "question": "proceed?", "answer_format": "free"}]


async def test_run_once_returns_the_park_notice_for_a_parked_outcome(monkeypatch, serve_tools) -> None:
    # A run-once fire whose door parks a user ask maps to the park notice: the parked interaction ids.
    from tai42_contract.interactions import SuspendedInteraction, VisitOutcome

    _install_with_interactions(
        monkeypatch,
        serve_tools,
        _FakeTools(set(_MARKERS) | {"mytool"}),
        _OutcomeInteractions(
            VisitOutcome(action="started", kind="parked", suspended=SuspendedInteraction(interaction_id="u1"))
        ),
    )
    result = await schedules_ops.create_schedule("mytool", {})
    assert result == {"parked": ["u1"]}


# -- the schedule definition check at the create door ----------------------------------------


class _RecordingTools(_FakeTools):
    def __init__(self, registered: set[str]) -> None:
        super().__init__(registered, run_result="ran")
        self.ran: list[str] = []

    async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras: object = None) -> object:
        self.ran.append(key)
        return await super().run_tool(key, arguments, offload_sync=offload_sync, extras=extras)


@pytest.mark.parametrize("field", ["start_expr", "cancel_expr", "resume_expr", "extras_expr"])
async def test_create_refuses_a_contract_naming_an_id_the_store_lacks(install, monkeypatch, field: str) -> None:
    from tai42_contract.template import TemplatedText
    from tests._fakes.recording_storage import MappedStorage

    from tai42_skeleton.app import instance

    monkeypatch.setattr(instance.app._storage_registry, "_provider", MappedStorage({}))
    tools = install(_RecordingTools(set(_MARKERS) | {"mytool", "mytool_schedule_task"}))
    exprs: dict[str, Any] = {field: TemplatedText(id="jq/start")}
    with pytest.raises(BadRequestError) as caught:
        await schedules_ops.create_schedule("mytool", {}, cadence=_EVERY_MINUTE, **exprs)
    assert caught.value.message == f"invalid schedule: stored id 'jq/start' at {field} is not a stored template"
    assert tools.ran == []


async def test_create_binding_an_account_is_a_400_and_fires_nothing(install, monkeypatch) -> None:
    from tai42_contract.access_control.models import AccessPolicy

    from tai42_skeleton.access_control import management
    from tai42_skeleton.access_control.settings import AccessControlSettings
    from tai42_skeleton.operations import _authority as authority

    account = AccessPolicy(scopes=["schedules"])

    class _Enforcer:
        def __init__(self, _settings: AccessControlSettings) -> None:
            pass

        async def get_policy(self, user_id: str) -> AccessPolicy:
            return account if user_id == "alice" else AccessPolicy(scopes=[])

    async def _get_principal(user_id: str) -> dict | None:
        return {"user_id": user_id, "kind": "human"} if user_id == "alice" else None

    async def _caller() -> authority.Caller:
        return authority.Caller(caller_id="alice", policy=account, is_admin=False, owner_claim=None)

    set_access_control(monkeypatch, enable=True)
    monkeypatch.setattr(authority, "policy_enforcer", _Enforcer)
    monkeypatch.setattr(management, "get_principal", _get_principal)
    monkeypatch.setattr(schedules_ops, "resolve_caller", _caller)
    tools = install(_RecordingTools(set(_MARKERS) | {"mytool", "mytool_schedule_task"}))

    with bound_caller_identity("alice"), pytest.raises(BadRequestError) as caught:
        await schedules_ops.create_schedule("mytool", {}, cadence=_EVERY_MINUTE, runs_as="alice")
    assert caught.value.message == (
        "runs_as key 'alice' is an account, not an api key; a route, hook, trigger link or schedule runs as an "
        "api key, so set runs_as to an api key instead"
    )
    assert tools.ran == []


def _ghost_binding():
    from tai42_contract.states import StateAttach, StateBinding
    from tai42_contract.template import TemplatedText

    return StateBinding(states=[StateAttach(state="ghost", subject_expr=TemplatedText(content=".x"))])


def _patch_schedule_binding_check(monkeypatch: pytest.MonkeyPatch, error: Exception | None) -> list:
    import tai42_skeleton.tools.state_binding as sb_mod

    calls: list = []

    async def _validate_and_attach(app, binding) -> None:
        calls.append(binding)
        if error is not None:
            raise error

    monkeypatch.setattr(sb_mod, "validate_and_attach_binding", _validate_and_attach)
    return calls


async def test_create_with_a_binding_naming_an_undeclared_state_is_not_found(install, monkeypatch) -> None:
    from tai42_contract.states.errors import StateNotFoundError

    install(_FakeTools(set(_MARKERS) | {"mytool"}, run_result="ran"))
    _patch_schedule_binding_check(monkeypatch, StateNotFoundError("state 'ghost' is not declared"))
    with pytest.raises(NotFoundError, match=r"^invalid schedule: state 'ghost' is not declared$"):
        await schedules_ops.create_schedule("mytool", {}, state_binding=_ghost_binding())


@pytest.mark.parametrize("fault_class", ["StatesError", "StatesNotConfiguredError"])
async def test_create_with_a_store_fault_during_the_binding_check_propagates(install, monkeypatch, fault_class) -> None:
    from tai42_contract.states import errors as states_errors

    install(_FakeTools(set(_MARKERS) | {"mytool"}, run_result="ran"))
    fault = getattr(states_errors, fault_class)("store down")
    _patch_schedule_binding_check(monkeypatch, fault)
    with pytest.raises(type(fault)) as caught:
        await schedules_ops.create_schedule("mytool", {}, state_binding=_ghost_binding())
    assert caught.value is fault


async def test_create_with_an_uncompilable_binding_jq_is_a_bad_request(install, monkeypatch) -> None:
    install(_FakeTools(set(_MARKERS) | {"mytool"}, run_result="ran"))
    _patch_schedule_binding_check(monkeypatch, ValueError("jq does not compile"))
    with pytest.raises(BadRequestError, match=r"^invalid schedule: jq does not compile$"):
        await schedules_ops.create_schedule("mytool", {}, state_binding=_ghost_binding())


async def test_list_answers_the_backend_rows_typed(install) -> None:
    row = {"name": "n", "tool": "send", "cadence": {"kind": "interval", "every": 5}, "paused": False, **_OWNED_ROW}
    install(_FakeTools(_MARKERS, run_result=[row]))
    (listed,) = await schedules_ops.list_schedules()
    assert listed == {
        **row,
        "cadence": {**row["cadence"], "every": 5.0, "relative": False},
        "transferred_by": None,
        "transferred_at": None,
        "next_run_at_ts": None,
        "next_run_at_iso": None,
        "error": None,
    }


_OWNED_ROW = {"enabled": True, "owner": "deployment", "visibility": "private", "shared_with": None}


async def test_list_rows_carrying_kwargs_are_a_structured_500(install) -> None:
    row = {
        "name": "n",
        "tool": "send",
        "cadence": {"kind": "interval", "every": 5},
        "paused": False,
        **_OWNED_ROW,
        "kwargs": {},
    }
    install(_FakeTools(_MARKERS, run_result=[row]))
    with pytest.raises(OperationFailedError) as caught:
        await schedules_ops.list_schedules()
    assert caught.value.message == (
        "the scheduling backend's backend_list_schedules returned rows that are not ScheduleListRow: "
        "0.kwargs: Extra inputs are not permitted"
    )


async def test_the_raw_export_is_dispatched_as_the_platform_s_own_export(install) -> None:
    class _ExportTools(_FakeTools):
        async def run_tool(self, key: str, arguments: dict, **_: object) -> object:
            assert_platform_schedule_export()
            return []

    install(_ExportTools(_MARKERS | {"backend_export_schedules"}))
    assert await schedules_ops.export_schedules_raw() == []


async def test_an_export_that_is_not_schedule_records_is_a_structured_500(install) -> None:
    legacy = {"name": "n", "kwargs": {}, "schedule": {"__type__": "interval", "every": 5}, "paused": False}
    install(_FakeTools(_MARKERS | {"backend_export_schedules"}, run_result=[legacy]))
    with pytest.raises(OperationFailedError) as caught:
        await schedules_ops.export_schedules_raw()
    assert caught.value.message.startswith(
        "the scheduling backend's backend_export_schedules returned records that are not ScheduleRecord: "
    )
