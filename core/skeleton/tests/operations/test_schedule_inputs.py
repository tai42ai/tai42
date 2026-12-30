"""A schedule whose target is a session or an agent: its create writes no tool run, and its fire is one input.

A recurring create checks the target and the stored input, claims the input's media for the schedule and writes the
target and the reserved stamps through the backend's write of such a schedule, as the platform's own schedule write,
then settles its claims; an edit releases the media its previous input held that the new one does not name, and a
write the backend refuses drops the claims the create made. A run-once create stores nothing: its one fire is handed
over at once as the caller's act, with no origin, and answers ``{session_id, input_id, turn}``; a step of its shaping
that adds the caller's pending upload, or an id the platform does not hold, refuses it on that step's member, the
upload left as it was. Each refusal names its member.
"""

from __future__ import annotations

import re
import time
from types import SimpleNamespace
from typing import Any, Literal

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.backend import SCHEDULE_INPUT_WRITE_TOOL, CrontabCadence, ScheduleRecord
from tai42_contract.interactions import MediaKind
from tai42_contract.sessions import HandedInput, RecordInputFire, SessionInput
from tai42_contract.states import StateAttach, StateBinding, StateContext, StateSubject
from tai42_contract.template import TemplatedText
from tai42_kit.backend.testing import StoredTemplates
from tai42_kit.utils.schedule_subject import (
    SCHEDULE_CONTRACT_ARG,
    SCHEDULE_INPUT_ARG,
    assert_platform_schedule_write,
)

from tai42_skeleton.conversations.media_meta import InboundMediaMeta
from tai42_skeleton.interactions import media_claims, record_input
from tai42_skeleton.interactions.record_media_claims import RecordClaims, claim_record_media
from tai42_skeleton.operations import BadRequestError, record_target, schedule_inputs
from tai42_skeleton.operations import schedules as schedules_ops
from tai42_skeleton.sessions.input_binding import BoundInput, InputBinding, InputBindingError
from tai42_skeleton.sessions.input_content import InputContentRefusedError
from tai42_skeleton.sessions.input_shaping import ShapedInput

from .._fakes.binding_save_seam import patch_binding_save
from ..conversations.fetched_media import media_door, stored_ask_image, uploads_of

pytestmark = pytest.mark.usefixtures("access_control_off")

_EVERY_MINUTE = CrontabCadence()


class _ScheduleBackend:
    """The backend's schedule read and its write of a schedule at a session or an agent, recorded."""

    def __init__(self, stored_input: dict[str, Any] | None = None) -> None:
        self.stored_input = stored_input
        self.written: list[dict[str, Any]] = []
        self.refusal: Exception | None = None

    async def run_tool(
        self,
        key: str,
        arguments: dict,
        *,
        offload_sync: bool = False,
        extras: object = None,
        raise_failed_result: bool = False,
    ) -> Any:
        if key == "backend_get_schedule":
            if self.stored_input is None:
                return {"status": "not_found", "name": arguments["name"]}
            return {"name": arguments["name"], "kwargs": {SCHEDULE_INPUT_ARG: self.stored_input}}
        assert key == SCHEDULE_INPUT_WRITE_TOOL
        assert_platform_schedule_write()
        if self.refusal is not None:
            raise self.refusal
        self.written.append(arguments)
        return None


class _HandOver:
    """The app's hand-over of a record's input: each fire recorded, its input queued on the target's session."""

    def __init__(self) -> None:
        self.fires: list[RecordInputFire] = []

    async def list_parked_for(self, context: object) -> list:
        return []

    async def hand_over_record_input(self, fire: RecordInputFire) -> HandedInput:
        self.fires.append(fire)
        return HandedInput(session_id="s-1", input_id=fire.input_id, turn=1)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(
        backend=_ScheduleBackend(),
        hand_over=_HandOver(),
        checked=[],
        images_checked=[],
        claimed=[],
        dropped=[],
        settled=[],
        marked=[],
        kept=[],
        released=[],
        principal="alice",
    )

    async def checked(target_kind: str, target_name: str, *, owner: str) -> str:
        state.checked.append((target_kind, target_name, owner))
        return "scripted"

    async def images_checked(session_kind: str, media_ids: list[str]) -> None:
        state.images_checked.append((session_kind, list(media_ids)))

    async def claimed(kind: str, record_id: str, media_ids: list[str], *, principal: str) -> RecordClaims:
        state.claimed.append((kind, record_id, list(media_ids), principal))
        return RecordClaims(made=tuple(media_ids), settles=tuple(media_ids))

    async def dropped(kind: str, record_id: str, claims: RecordClaims) -> None:
        state.dropped.append((kind, record_id, list(claims.made)))

    async def settled(kind: str, record_id: str, claims: RecordClaims) -> None:
        state.settled.append((kind, record_id, list(claims.settles)))

    async def marked(media_id: str, *, kind: str, record_id: str) -> None:
        state.marked.append((kind, record_id, media_id))

    async def kept(media_id: str) -> None:
        state.kept.append(media_id)

    async def released(media_id: str, *, kind: str, record_id: str) -> None:
        state.released.append((kind, record_id, media_id))

    async def present() -> bool:
        return True

    monkeypatch.setattr(schedules_ops, "_scheduling_backend_present", present)
    monkeypatch.setattr(schedule_inputs, "checked_record_target", checked)
    monkeypatch.setattr(record_target, "checked_record_target", checked)
    monkeypatch.setattr(record_target, "refuse_unread_attachments", images_checked)
    monkeypatch.setattr(record_target, "claim_record_media", claimed)
    monkeypatch.setattr(record_target, "drop_record_claims", dropped)
    monkeypatch.setattr(record_target, "settle_record_claims", settled)
    monkeypatch.setattr(record_target, "let_go_owned_media", marked)
    monkeypatch.setattr(record_target, "keep_named_media", kept)
    monkeypatch.setattr(record_target, "release_owned_media", released)
    monkeypatch.setattr(schedule_inputs, "acting_principal", lambda: state.principal)
    monkeypatch.setattr(
        tai42_app,
        "_impl",
        SimpleNamespace(
            tools=SimpleNamespace(run_tool=lambda *a, **k: state.backend.run_tool(*a, **k)),
            interactions=state.hand_over,
            storage=SimpleNamespace(resource_manager=StoredTemplates()),
        ),
    )
    return state


async def test_a_recurring_schedule_at_an_agent_writes_its_target_and_stored_input_and_runs_no_tool(world) -> None:
    out = await schedules_ops.create_schedule(
        "agent",
        "helper",
        {},
        input=SessionInput(text="the morning digest", attachments=["m1"]),
        cadence=_EVERY_MINUTE,
        schedule_name="morning",
        start_expr=TemplatedText(content="{text: .text}"),
    )

    assert out is None
    assert world.checked == [("agent", "helper", "deployment")]
    assert world.images_checked == [("scripted", ["m1"])]
    assert world.claimed == [("schedule", "morning", ["m1"], "deployment")]
    assert world.settled == [("schedule", "morning", ["m1"])]
    (written,) = world.backend.written
    assert (written["name"], written["target_kind"], written["target_name"]) == ("morning", "agent", "helper")
    assert written["kwargs"][SCHEDULE_INPUT_ARG] == {"text": "the morning digest", "attachments": ["m1"]}
    assert written["kwargs"][SCHEDULE_CONTRACT_ARG]["start_expr"]["content"] == "{text: .text}"
    assert world.hand_over.fires == []


@pytest.mark.parametrize("target_kind", ["session", "agent"])
async def test_a_recurring_schedule_whose_start_program_does_not_compile_is_refused_with_nothing_written(
    world, target_kind: Literal["session", "agent"]
) -> None:
    with pytest.raises(BadRequestError, match=r"^invalid schedule: start_expr is refused: "):
        await schedules_ops.create_schedule(
            target_kind,
            "helper",
            {},
            input=SessionInput(text="the digest", attachments=["m1"]),
            cadence=_EVERY_MINUTE,
            start_expr=TemplatedText(content="{"),
        )

    assert world.claimed == []
    assert world.backend.written == []


async def test_unnamed_schedules_at_one_agent_that_fire_differently_all_stay(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_binding_save(monkeypatch, schedule_inputs)
    different: list[dict[str, Any]] = [
        {},
        {"subject": StateSubject(target_kind="agent", target_name="helper", kind="thread", key="a")},
        {"subject": StateSubject(target_kind="agent", target_name="helper", kind="thread", key="b")},
        {"state_binding": StateBinding(states=[StateAttach(state="status")])},
        {"start_expr": TemplatedText(content="{text: .text}")},
    ]
    for fires in different:
        await schedules_ops.create_schedule(
            "agent", "helper", {}, input=SessionInput(text="the digest"), cadence=_EVERY_MINUTE, **fires
        )

    assert len({written["name"] for written in world.backend.written}) == 5


async def test_an_edit_releases_the_media_its_previous_input_held_that_the_new_one_does_not_name(world) -> None:
    world.backend.stored_input = {"text": "old", "attachments": ["m-old", "m-kept"]}

    await schedules_ops.create_schedule(
        "session",
        "s-1",
        {},
        input=SessionInput(text="new", attachments=["m-kept"]),
        cadence=_EVERY_MINUTE,
        schedule_name="morning",
    )

    assert world.released == [("schedule", "morning", "m-old")]


async def test_a_landed_edit_is_answered_as_landed_whatever_the_release_of_its_files_does(
    world, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    async def unreachable(media_id: str, *, kind: str, record_id: str) -> None:
        raise ConnectionError("the media store is gone")

    monkeypatch.setattr(record_target, "release_owned_media", unreachable)
    world.backend.stored_input = {"text": "old", "attachments": ["m-old"]}
    await schedules_ops.create_schedule(
        "agent", "helper", {}, input=SessionInput(text="new"), cadence=_EVERY_MINUTE, schedule_name="morning"
    )

    assert len(world.backend.written) == 1
    assert world.marked == [("schedule", "morning", "m-old")]
    assert world.kept == []
    assert "media: the schedule morning let media m-old go; making it due now failed" in caplog.text


async def test_a_refused_edit_takes_back_the_marks_it_made(world) -> None:
    world.backend.stored_input = {"text": "old", "attachments": ["m-old"]}
    world.backend.refusal = BadRequestError("unsupported schedule")
    with pytest.raises(BadRequestError, match=r"^unsupported schedule$"):
        await schedules_ops.create_schedule(
            "agent", "helper", {}, input=SessionInput(text="new"), cadence=_EVERY_MINUTE, schedule_name="morning"
        )
    assert world.marked == [("schedule", "morning", "m-old")]
    assert (world.kept, world.released) == (["m-old"], [])


async def test_a_write_the_backend_refuses_drops_the_claims_the_create_made(world) -> None:
    world.backend.refusal = BadRequestError("unsupported schedule")

    with pytest.raises(BadRequestError, match=r"^unsupported schedule$"):
        await schedules_ops.create_schedule(
            "agent",
            "helper",
            {},
            input=SessionInput(text="the morning digest", attachments=["m1"]),
            cadence=_EVERY_MINUTE,
            schedule_name="morning",
        )

    assert world.images_checked == [("scripted", ["m1"])]
    assert world.claimed == [("schedule", "morning", ["m1"], "deployment")]
    assert world.dropped == [("schedule", "morning", ["m1"])]
    assert (world.settled, world.released) == ([], [])


async def test_an_empty_stored_input_is_refused_on_its_member_and_writes_nothing(world) -> None:
    with pytest.raises(BadRequestError) as refused:
        await schedules_ops.create_schedule("agent", "helper", {}, input=SessionInput(), cadence=_EVERY_MINUTE)
    assert (refused.value.message, refused.value.extra["field"]) == ("empty input", "input")
    assert world.backend.written == []


async def test_an_image_the_target_s_kind_reads_not_is_refused_on_its_member_before_any_claim(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unread(session_kind: str, media_ids: list[str]) -> None:
        raise InputContentRefusedError(f"kind {session_kind} accepts no images")

    monkeypatch.setattr(record_target, "refuse_unread_attachments", unread)
    with pytest.raises(BadRequestError) as refused:
        await schedules_ops.create_schedule(
            "agent",
            "helper",
            {},
            input=SessionInput(text="the morning digest", attachments=["m1"]),
            cadence=_EVERY_MINUTE,
            schedule_name="morning",
        )

    assert (refused.value.message, refused.value.extra["field"]) == ("kind scripted accepts no images", "input")
    assert (world.claimed, world.dropped, world.backend.written) == ([], [], [])


async def test_a_run_once_schedule_at_an_agent_hands_its_one_fire_over_as_the_caller_s_with_no_origin(world) -> None:
    out = await schedules_ops.create_schedule("agent", "helper", {}, input=SessionInput(text="once"))

    (fire,) = world.hand_over.fires
    assert out == {"session_id": "s-1", "input_id": fire.input_id, "turn": 1}
    assert world.checked == [("agent", "helper", "alice")]
    assert (fire.target_kind, fire.target_name, fire.origin) == ("agent", "helper", None)
    assert fire.default_input == SessionInput(text="once")
    assert world.backend.written == []


async def test_a_run_once_schedule_whose_start_program_builds_null_delivers_nothing(world) -> None:
    out = await schedules_ops.create_schedule(
        "session", "s-1", {}, input=SessionInput(text="once"), start_expr=TemplatedText(content="null")
    )

    assert out is None
    assert world.hand_over.fires == []


async def test_a_run_once_schedule_with_no_caller_bound_is_refused(world) -> None:
    world.principal = None
    with pytest.raises(BadRequestError, match=r"fires as its caller, and none is bound$"):
        await schedules_ops.create_schedule("agent", "helper", {}, input=SessionInput(text="once"))
    assert world.hand_over.fires == []


async def test_a_session_target_not_the_owner_s_is_refused_on_target_name(monkeypatch: pytest.MonkeyPatch) -> None:
    async def foreign(session_id: str) -> Any:
        return SimpleNamespace(owner="bob", kind="scripted")

    monkeypatch.setattr("tai42_skeleton.operations.conversations.target_reference.read_record", foreign)
    with pytest.raises(BadRequestError) as refused:
        await record_target.checked_record_target("session", "s-9", owner="alice")
    assert (refused.value.message, refused.value.extra["field"]) == ("session s-9 is not yours", "target_name")


async def test_a_session_target_of_the_owner_answers_its_kind_from_one_read_of_its_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[str] = []

    async def owned(session_id: str) -> Any:
        reads.append(session_id)
        return SimpleNamespace(owner="alice", kind="scripted")

    monkeypatch.setattr("tai42_skeleton.operations.conversations.target_reference.read_record", owned)
    assert await record_target.checked_record_target("session", "s-1", owner="alice") == "scripted"
    assert reads == ["s-1"]


async def test_a_template_the_owner_may_not_use_is_refused_on_target_name(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unreachable(principal: str, name: str, act: object) -> None:
        raise BadRequestError(f"agent template {name} is not yours")

    monkeypatch.setattr(record_target, "template_reached_by", unreachable)
    with pytest.raises(BadRequestError) as refused:
        await record_target.checked_record_target("agent", "helper", owner="alice")
    assert refused.value.extra["field"] == "target_name"


async def test_a_recurring_schedule_stores_an_ask_s_stored_image_claimed_by_nothing(
    world, monkeypatch: pytest.MonkeyPatch, fake_redis, fake_client_ctx
) -> None:
    stored = await stored_ask_image(monkeypatch, fake_redis, fake_client_ctx)
    monkeypatch.setattr(record_target, "claim_record_media", claim_record_media)

    async with uploads_of(monkeypatch, media_door(monkeypatch)):
        await schedules_ops.create_schedule(
            "agent",
            "helper",
            {},
            cadence=_EVERY_MINUTE,
            schedule_name="morning",
            input=SessionInput(text="hi", attachments=[stored]),
        )

    (written,) = world.backend.written
    assert written["kwargs"][SCHEDULE_INPUT_ARG]["attachments"] == [stored]
    assert world.settled == [("schedule", "morning", [])]


@pytest.fixture
def shaping(world, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The app's hand-over shaping each fire's input as it does, its injections and its input's write scripted.

    ``uploads`` are the media door's pending uploads, each id to its owner; no record holds any of them.
    """
    steps = SimpleNamespace(bound=None, injection_failure=None, written=[], uploads={})

    async def media_get(media_id: str) -> InboundMediaMeta | None:
        owner = steps.uploads.get(media_id)
        return None if owner is None else _upload(media_id, owner)

    async def horizon(media_id: str) -> float:
        return time.time() + 3600

    store = SimpleNamespace(get=media_get, score=horizon)
    monkeypatch.setattr(media_claims, "get_conversations_manager", lambda: SimpleNamespace(media_meta=store))
    monkeypatch.setattr(record_input, "caller", lambda: world.principal)

    async def bind(
        app: object, binding: object, context: StateContext, shaped: ShapedInput, *, owner: object
    ) -> BoundInput:
        # A run-once fire is stored under no name: its binding is the caller's.
        assert owner is None
        if steps.injection_failure is not None:
            raise steps.injection_failure
        bound = shaped if steps.bound is None else steps.bound
        return BoundInput(InputBinding(attaches=[], state_context=context), bound)

    async def written(handing: Any) -> HandedInput:
        steps.written.append(handing)
        return HandedInput(session_id="s-1", input_id=handing.input_id, turn=1)

    patch_binding_save(monkeypatch, schedule_inputs)
    monkeypatch.setattr(record_input, "bind_input", bind)
    monkeypatch.setattr(record_input, "hand_over", written)
    monkeypatch.setattr(world.hand_over, "hand_over_record_input", record_input.hand_over_record_input)
    return steps


_BINDING = StateBinding(states=[StateAttach(state="status")])
_PENDING_UPLOAD = (
    r"media up-1 is a pending upload no record holds: a start program and a state binding add only a media a record "
    r"holds or an image an ask or a notification stored$"
)


def _upload(media_id: str, owner: str) -> InboundMediaMeta:
    return InboundMediaMeta(
        media_id=media_id,
        mime="application/pdf",
        size=3,
        sha256="0" * 64,
        filename="f.pdf",
        kind=MediaKind.DOCUMENT,
        storage_path=f"inbound-media/{media_id}",
        pending=True,
        owner_channel_id="",
        owner_participant_identity="",
        owner_principal=owner,
    )


async def _refused_run_once(created: SessionInput | None = None, **fields: Any) -> BadRequestError:
    with pytest.raises(BadRequestError) as refused:
        await schedules_ops.create_schedule("session", "s-1", {}, input=created or SessionInput(text="once"), **fields)
    return refused.value


@pytest.mark.parametrize(
    ("program", "text"),
    [
        pytest.param('error("boom")', r"^start_expr error: .*boom", id="error"),
        pytest.param("{bogus: 1}", r"^start_expr built an input of another shape: ", id="another shape"),
        pytest.param("{}", r"^start_expr built an input the session does not take: empty input$", id="empty"),
    ],
)
async def test_a_run_once_schedule_whose_start_program_fails_is_refused_on_start_expr_with_no_input_written(
    world, shaping, program: str, text: str
) -> None:
    refused = await _refused_run_once(start_expr=TemplatedText(content=program))

    assert re.search(text, refused.message)
    assert refused.extra["field"] == "start_expr"
    assert shaping.written == []


async def test_a_store_failure_while_a_run_once_schedule_s_start_program_renders_raises_as_itself(
    world, shaping, monkeypatch: pytest.MonkeyPatch
) -> None:
    outage = ConnectionError("the store is unreachable")

    async def unreachable(text: TemplatedText, locales: tuple[str, ...] = ()) -> str:
        raise outage

    monkeypatch.setattr(tai42_app.storage.resource_manager, "render_templated_text", unreachable)

    with pytest.raises(ConnectionError) as raised:
        await schedules_ops.create_schedule(
            "session", "s-1", {}, input=SessionInput(text="once"), start_expr=TemplatedText(content="{text: .text}")
        )
    assert raised.value is outage
    assert shaping.written == []


async def test_a_run_once_schedule_whose_binding_does_not_compile_is_refused_at_its_create(
    world, shaping, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = patch_binding_save(monkeypatch, schedule_inputs, ValueError("jq does not compile")).calls

    with pytest.raises(BadRequestError, match=r"^invalid schedule: jq does not compile$"):
        await schedules_ops.create_schedule(
            "session", "s-1", {}, input=SessionInput(text="once"), state_binding=_BINDING
        )

    # A run-once fire is stored under no name, so its binding has no holder.
    assert calls == [(_BINDING, None)]
    assert shaping.written == []


async def test_a_run_once_schedule_whose_binding_injection_fails_is_refused_on_state_binding(world, shaping) -> None:
    shaping.injection_failure = InputBindingError("state binding injection failed: boom")

    refused = await _refused_run_once(state_binding=_BINDING)

    assert (refused.message, refused.extra["field"]) == ("state binding injection failed: boom", "state_binding")
    assert shaping.written == []


async def test_a_run_once_schedule_whose_binding_leaves_an_empty_input_is_refused_on_state_binding(
    world, shaping
) -> None:
    shaping.bound = ShapedInput()

    refused = await _refused_run_once(state_binding=_BINDING)

    assert (refused.message, refused.extra["field"]) == (
        "state binding left an input the session does not take: empty input",
        "state_binding",
    )
    assert shaping.written == []


@pytest.mark.parametrize(
    ("program", "text"),
    [
        pytest.param('{text: "see", attachments: ["up-1"]}', _PENDING_UPLOAD, id="the caller's upload"),
        pytest.param(
            '{text: "see", unseen: [{role: "user", content: "a file", attachments: ["up-1"]}]}',
            _PENDING_UPLOAD,
            id="a line's upload",
        ),
        pytest.param(
            '{text: "see", attachments: ["gone-1"]}', r"media gone-1 is unknown, expired or not yours$", id="unknown"
        ),
    ],
)
async def test_a_run_once_schedule_whose_start_program_adds_a_media_no_record_holds_is_refused_on_start_expr(
    world, shaping, program: str, text: str
) -> None:
    shaping.uploads["up-1"] = "alice"

    refused = await _refused_run_once(start_expr=TemplatedText(content=program))

    assert re.search(rf"^{text}", refused.message)
    assert refused.extra["field"] == "start_expr"
    assert shaping.written == []


async def test_a_run_once_schedule_whose_injection_adds_the_caller_s_upload_is_refused_on_state_binding(
    world, shaping
) -> None:
    shaping.uploads["up-1"] = "alice"
    shaping.bound = ShapedInput(text="once", attachments=["up-1"])

    refused = await _refused_run_once(state_binding=_BINDING)

    assert re.search(rf"^{_PENDING_UPLOAD}", refused.message)
    assert refused.extra["field"] == "state_binding"
    assert shaping.written == []


async def test_a_run_once_schedule_s_program_keeps_the_upload_its_create_s_input_names(world, shaping) -> None:
    shaping.uploads["up-1"] = "alice"

    out = await schedules_ops.create_schedule(
        "session",
        "s-1",
        {},
        input=SessionInput(text="once", attachments=["up-1"]),
        start_expr=TemplatedText(content="{text: .text, attachments: .attachments}"),
    )

    (handing,) = shaping.written
    assert out == {"session_id": "s-1", "input_id": handing.input_id, "turn": 1}
    assert handing.body == SessionInput(text="once", attachments=["up-1"])


async def test_the_schedule_s_media_reader_answers_what_its_stored_input_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exported() -> list[ScheduleRecord]:
        return [
            ScheduleRecord.model_validate(
                {
                    "name": name,
                    "target_kind": "agent",
                    "target_name": "helper",
                    "kwargs": kwargs,
                    "cadence": {"kind": "interval", "every": 60.0, "relative": False},
                    "paused": False,
                    "ownership": {"owner": "alice", "visibility": "private", "enabled": True, "shared_with": None},
                }
            )
            for name, kwargs in (
                ("morning", {SCHEDULE_INPUT_ARG: {"text": "hi", "attachments": ["m1"]}}),
                ("plain", {}),
            )
        ]

    monkeypatch.setattr(schedules_ops, "export_schedules_raw", exported)

    assert await schedules_ops.schedule_names_media("morning", "m1") is True
    assert await schedules_ops.schedule_names_media("morning", "m2") is False
    assert await schedules_ops.schedule_names_media("plain", "m1") is False
    assert await schedules_ops.schedule_names_media("absent", "m1") is False
