"""A hook whose target is a session or an agent: its register checks the target and the stored input.

The target must be the hook's owner's to fire at and the stored input one the input act takes, its media claimed for
the hook and settled once it is stored; an edit releases the media the previous input held that the new one does not
name, and the unregister every media the hook held. A tool target takes no input; a session or agent target no tool
arguments. Each refusal stores nothing, a refusal after the claim dropping the claims it made.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.conversation_target import ConversationTargetKind
from tai42_contract.sessions import SessionInput

from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.interactions.record_media_claims import RecordClaims, claim_record_media
from tai42_skeleton.operations import hooks as hooks_ops
from tai42_skeleton.operations import record_target
from tai42_skeleton.operations.errors import BadRequestError

from ..conversations.fetched_media import media_door, stored_ask_image, uploads_of

pytestmark = pytest.mark.usefixtures("access_control_off")


@pytest.fixture
def media(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(checked=[], claimed=[], dropped=[], settled=[], marked=[], kept=[], released=[])

    async def checked(target_kind: str, target_name: str, *, owner: str) -> str:
        state.checked.append((target_kind, target_name, owner))
        return "scripted"

    async def images_checked(session_kind: str, media_ids: list[str]) -> None:
        return None

    async def claimed(kind: str, record_id: str, media_ids: list[str], *, principal: str) -> RecordClaims:
        state.claimed.append((kind, record_id, list(media_ids)))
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

    monkeypatch.setattr(record_target, "checked_record_target", checked)
    monkeypatch.setattr(record_target, "refuse_unread_attachments", images_checked)
    monkeypatch.setattr(record_target, "claim_record_media", claimed)
    monkeypatch.setattr(record_target, "drop_record_claims", dropped)
    monkeypatch.setattr(record_target, "settle_record_claims", settled)
    monkeypatch.setattr(record_target, "let_go_owned_media", marked)
    monkeypatch.setattr(record_target, "keep_named_media", kept)
    monkeypatch.setattr(record_target, "release_owned_media", released)
    return state


async def _register(target_kind: ConversationTargetKind, target_name: str, **fields: Any) -> dict:
    return await hooks_ops.register_hook(
        name="beacon",
        topic="events",
        target_kind=target_kind,
        target_name=target_name,
        runs_as=None,
        **fields,
    )


async def test_a_hook_at_an_agent_claims_its_stored_input_s_media_and_settles_them_once_stored(
    hooks_manager: InMemoryHooksManager, media: SimpleNamespace
) -> None:
    assert await _register("agent", "helper", input=SessionInput(text="hi", attachments=["m1"])) == {
        "registered": True,
        "name": "beacon",
    }

    assert media.checked == [("agent", "helper", "deployment")]
    assert media.claimed == media.settled == [("hook", "beacon", ["m1"])]
    stored = (await hooks_manager.list_hooks())["beacon"]
    assert (stored.target_kind, stored.target_name, stored.input) == (
        "agent",
        "helper",
        SessionInput(text="hi", attachments=["m1"]),
    )


async def test_a_hook_stores_an_ask_s_stored_image_claimed_by_nothing(
    hooks_manager: InMemoryHooksManager,
    media: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    fake_redis,
    fake_client_ctx,
) -> None:
    stored = await stored_ask_image(monkeypatch, fake_redis, fake_client_ctx)
    monkeypatch.setattr(record_target, "claim_record_media", claim_record_media)

    async with uploads_of(monkeypatch, media_door(monkeypatch)):
        await _register("agent", "helper", input=SessionInput(text="hi", attachments=[stored]))

    hook = (await hooks_manager.list_hooks())["beacon"]
    assert hook.input == SessionInput(text="hi", attachments=[stored])
    assert media.settled == [("hook", "beacon", [])]


async def test_an_edit_releases_what_the_previous_input_held_and_the_unregister_the_rest(
    hooks_manager: InMemoryHooksManager, media: SimpleNamespace
) -> None:
    await _register("session", "s-1", input=SessionInput(text="hi", attachments=["m-old", "m-kept"]))
    await _register("session", "s-1", input=SessionInput(text="hi", attachments=["m-kept"]))
    assert media.released == [("hook", "beacon", "m-old")]

    await hooks_ops.unregister_hook(name="beacon")
    assert media.released == [("hook", "beacon", "m-old"), ("hook", "beacon", "m-kept")]


async def test_a_landed_edit_or_unregister_is_answered_as_landed_whatever_the_release_of_its_files_does(
    hooks_manager: InMemoryHooksManager, media: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    async def unreachable(media_id: str, *, kind: str, record_id: str) -> None:
        raise ConnectionError("the media store is gone")

    monkeypatch.setattr(record_target, "release_owned_media", unreachable)
    await _register("session", "s-1", input=SessionInput(text="hi", attachments=["m-old", "m-kept"]))

    edited = await _register("session", "s-1", input=SessionInput(text="hi", attachments=["m-kept"]))
    assert edited == {"registered": True, "name": "beacon"}
    assert await hooks_ops.unregister_hook(name="beacon") == {"removed": True, "name": "beacon"}

    assert await hooks_manager.list_hooks() == {}
    assert media.marked == [("hook", "beacon", "m-old"), ("hook", "beacon", "m-kept")]
    assert media.kept == []
    assert "media: the hook beacon let media m-old go; making it due now failed" in caplog.text


async def test_a_file_whose_mark_fails_leaves_the_hook_as_it_stood(
    hooks_manager: InMemoryHooksManager, media: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreachable(media_id: str, *, kind: str, record_id: str) -> None:
        raise ConnectionError("the media store is gone")

    await _register("session", "s-1", input=SessionInput(text="hi", attachments=["m1"]))
    monkeypatch.setattr(record_target, "let_go_owned_media", unreachable)
    with pytest.raises(ConnectionError, match=r"^the media store is gone$"):
        await hooks_ops.unregister_hook(name="beacon")
    assert set(await hooks_manager.list_hooks()) == {"beacon"}
    assert media.released == []


async def test_a_refused_edit_takes_back_the_marks_it_made(
    hooks_manager: InMemoryHooksManager, media: SimpleNamespace
) -> None:
    await _register("agent", "helper", input=SessionInput(text="hi", attachments=["m1"]))
    with pytest.raises(BadRequestError, match="start_expr is refused"):
        await _register("agent", "helper", input=SessionInput(text="hi"), start_expr={"content": "{text: ((("})
    assert (media.marked, media.kept, media.released) == ([("hook", "beacon", "m1")], ["m1"], [])


async def test_the_registration_removes_its_owner_s_hooks_and_lets_their_files_go(
    hooks_manager: InMemoryHooksManager, media: SimpleNamespace
) -> None:
    await _register("agent", "helper", input=SessionInput(text="hi", attachments=["m1"]))
    await hooks_manager.register(
        (await hooks_manager.list_hooks())["beacon"].model_copy(update={"name": "other", "owner": "bob"})
    )
    remove = hooks_ops.hook_registration().remove_with_owner
    assert remove is not None

    assert await remove("deployment", ["beacon", "other"]) == ["beacon"]

    assert set(await hooks_manager.list_hooks()) == {"other"}
    assert media.marked == media.released == [("hook", "beacon", "m1")]
    assert await remove("deployment", ["beacon", "other"]) == ["beacon"]


async def test_a_register_refused_after_the_claim_drops_the_claims_it_made(
    hooks_manager: InMemoryHooksManager, media: SimpleNamespace
) -> None:
    with pytest.raises(BadRequestError, match="start_expr is refused"):
        await _register(
            "agent",
            "helper",
            input=SessionInput(text="hi", attachments=["m1"]),
            start_expr={"content": "{text: ((("},
        )
    assert await hooks_manager.list_hooks() == {}
    assert media.claimed == media.dropped == [("hook", "beacon", ["m1"])]
    assert (media.settled, media.released) == ([], [])


async def test_an_empty_stored_input_is_refused_on_its_member_and_stores_no_hook(
    hooks_manager: InMemoryHooksManager, media: SimpleNamespace
) -> None:
    with pytest.raises(BadRequestError) as refused:
        await _register("agent", "helper", input=SessionInput())
    assert (refused.value.message, refused.value.extra["field"]) == ("empty input", "input")
    assert await hooks_manager.list_hooks() == {}


async def test_a_session_target_not_the_owner_s_is_refused_and_stores_no_hook(
    hooks_manager: InMemoryHooksManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def foreign(session_id: str) -> object:
        return SimpleNamespace(owner="bob", kind="scripted")

    monkeypatch.setattr("tai42_skeleton.operations.conversations.target_reference.read_record", foreign)
    with pytest.raises(BadRequestError) as refused:
        await _register("session", "s-9")
    assert (refused.value.message, refused.value.extra["field"]) == ("session s-9 is not yours", "target_name")
    assert await hooks_manager.list_hooks() == {}


async def test_a_hook_at_an_agent_with_tool_arguments_is_refused(
    hooks_manager: InMemoryHooksManager, media: SimpleNamespace
) -> None:
    with pytest.raises(BadRequestError, match=r"targets an agent; tool_kwargs can only shape a tool target's run"):
        await _register("agent", "helper", tool_kwargs={"k": "v"})
    assert await hooks_manager.list_hooks() == {}


async def test_the_hook_s_media_reader_answers_what_its_stored_input_names(
    hooks_manager: InMemoryHooksManager, media: SimpleNamespace
) -> None:
    await _register("agent", "helper", input=SessionInput(text="hi", attachments=["m1"]))

    assert await hooks_ops.hook_names_media("beacon", "m1") is True
    assert await hooks_ops.hook_names_media("beacon", "m2") is False
    assert await hooks_ops.hook_names_media("absent", "m1") is False
