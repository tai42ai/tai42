"""The files a route's turn hands its model-call target, each read as the model is sent it.

A message's media the platform serves is read by its id and an image elsewhere is handed on by its URL, in the order
the message carries them; any other file or a link the platform does not hold fails the turn. A pending upload the
start program adds is bound to the call's run and read. A message whose file is refused fails alone: the messages after
it are answered.

The api door, the model call and the media store run as they do live, every store in process.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from langchain_core.messages import HumanMessage
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX, MediaItem, MediaKind
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.conversations import delivery_api as delivery_api_module
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.turn import api_door as api_door_module
from tai42_skeleton.conversations.turn import route_identity as route_identity_module
from tai42_skeleton.routers.conversations.submissions import API_CONVERSATIONS_MESSAGES_DOOR

from .._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store
from .._fakes.scripted_chat import ScriptedChatModel, answer
from .._held_door import held_door
from ..operations.model_call._asking_platform import AskingPlatform, asking_platform, bound_as_alice
from .conftest import (
    FakeManager,
    _accepting_callback,
    _connected,
    _settle,
    _store,
    _tool_api_route,
    _wire,
    serve_tool,
)
from .fetched_media import PICTURE, Uploads, image, media_id, served, uploads_of

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")

_OUTSIDE = "https://cdn.example/p.png"
_INLINE = "data:image/png;base64,iVBORw0KGgo="
_ELSEWHERE = f"https://other.example{MEDIA_ROUTE_PREFIX}{media_id('o')}"


@dataclass
class _Line:
    """The api route ``line`` over the model call, the uploads of the principal it runs as and the run rows."""

    platform: AskingPlatform
    uploads: Uploads
    runs: RecordingRunIndexStore
    manager: FakeManager

    async def program(self, start_expr: str) -> None:
        """Give the route the start program ``start_expr``."""
        await self.manager.put_route(_route(start_expr))

    async def turn(
        self, attachments: list[MediaItem] | None = None, *, text: str = "what is it?"
    ) -> tuple[ConversationRecord, ScriptedChatModel]:
        """One message through the api door, its turn run to its end: its record, and the model it was served."""
        model = self.platform.stores.script(answer("seen"))
        with held_door(API_CONVERSATIONS_MESSAGES_DOOR):
            sent = await api_door_module.submit_api_message(
                "line",
                "user-7",
                text,
                "alice",
                WAIT_TIMEOUT_S,
                attachments=attachments,
                client_connected=_connected,
            )
            await _settle()
        record = await _store().get_record(sent.message_id)
        assert record is not None
        return record, model


def _route(start_expr: str | None = None) -> Any:
    return _tool_api_route("line", target_name="model_call", start_expr=start_expr)


@pytest.fixture
async def line(conversations_env: Any, fake_redis: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Line]:
    conversations_env.seed_route("line")
    manager = FakeManager(_route())
    runs = install_run_index_store(monkeypatch, RecordingRunIndexStore())
    async with asking_platform(monkeypatch, fake_redis) as platform, uploads_of(monkeypatch, manager) as uploads:
        _wire(monkeypatch, manager)
        serve_tool(monkeypatch, platform.app.tools)
        monkeypatch.setattr(route_identity_module, "bind_execution_identity", bound_as_alice)
        monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())
        yield _Line(platform, uploads, runs, manager)


def _images(model: ScriptedChatModel) -> list[str]:
    """The images of the message the model was sent, in order: each one's URL, or its bytes in base64."""
    [message] = [sent for sent in model.sent[0] if isinstance(sent, HumanMessage)]
    blocks = [block for block in message.content if isinstance(block, dict)]
    return [block.get("url") or block["base64"] for block in blocks if block["type"] == "image"]


async def test_an_image_elsewhere_reaches_the_model_by_its_url_beside_an_upload_in_the_message_s_order(
    line: _Line,
) -> None:
    uploaded = media_id("a")
    await line.uploads.upload(uploaded, "alice")

    record, model = await line.turn([image(_OUTSIDE), served(uploaded), image(_INLINE), image(_ELSEWHERE)])

    assert record.error is None
    assert _images(model) == [_OUTSIDE, base64.b64encode(PICTURE).decode("ascii"), _INLINE, _ELSEWHERE]


@pytest.mark.parametrize(
    "kind", [MediaKind.DOCUMENT, MediaKind.VIDEO, MediaKind.AUDIO, MediaKind.LINK], ids=lambda kind: kind.value
)
async def test_a_file_elsewhere_that_is_no_image_fails_the_turn_before_any_model_request(
    line: _Line, kind: MediaKind
) -> None:
    url = "https://cdn.example/notes"

    record, model = await line.turn([image(_OUTSIDE), MediaItem(kind=kind, url=url)])

    assert record.error == (
        f"attachment '{url}' (kind {kind.value}) is not held by the platform: a model call takes an uploaded file, or "
        "an image by its URL; a start_expr can leave it out"
    )
    assert (record.answer_status, record.target_action) == ("error", "none")
    assert model.sent == []


@pytest.mark.parametrize("case", ["a file that is not UTF-8", "an image link that holds no picture"])
async def test_the_messages_after_one_whose_file_is_refused_are_answered(line: _Line, case: str) -> None:
    if case == "a file that is not UTF-8":
        named = media_id("c")
        await line.uploads.upload_document(named, "alice", "Ada;Köln".encode("latin-1"))
        refused = MediaItem(kind=MediaKind.DOCUMENT, url=f"{MEDIA_ROUTE_PREFIX}{named}")
        refusal = f"a text/csv attachment {named} is not UTF-8 text"
        kept = f"the rows\nAttached file: {named} ({refusal})"
    else:
        refused, refusal, kept = image("data:image/png;base64,"), "a data: URI attachment holds no picture", "the rows"

    record, model = await line.turn([refused], text="the rows")
    assert (record.answer_status, len(model.sent)) == ("error", 0)
    assert refusal in (record.error or "")
    line.platform.stores.models.clear()

    record, model = await line.turn(text="hello?")
    assert (record.answer_status, len(model.sent)) == ("answered", 1)
    said = [message.text for message in model.sent[0] if isinstance(message, HumanMessage)]
    assert said == [kept, "hello?"]

    record, model = await line.turn(text="are you there?")
    assert (record.answer_status, len(model.sent)) == ("answered", 1)


async def test_a_pending_upload_the_start_program_adds_is_bound_to_the_call_s_run_and_read(line: _Line) -> None:
    added = media_id("a")
    await line.uploads.upload(added, "alice")
    await line.program(f'{{input: {{text: .message, attachments: ["{added}"]}}}}')

    record, model = await line.turn()

    assert record.error is None
    assert _images(model) == [base64.b64encode(PICTURE).decode("ascii")]
    meta = await line.uploads.meta(added)
    assert (meta.pending, meta.bound_record_id) == (False, line.runs.starts[0]["run_id"])
