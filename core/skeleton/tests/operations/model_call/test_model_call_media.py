"""A media attachment read through the platform's media seam: a pending one of the caller's bound to the run's row.

The media ingest and its metadata store run as they are over an in-process Redis and storage, under the platform's
app. A pending upload of the caller's is bound to the call's run row and read as the model's block; once bound it is
read again as it is, by its id or its served reference; another principal's pending upload and an unknown id are
refused with the media's text.
"""

from __future__ import annotations

import base64
import contextlib
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from fakeredis import aioredis
from langchain_core.messages import AIMessage, HumanMessage
from tai42_contract.errors import OperationError
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX

from tai42_skeleton.app import instance
from tai42_skeleton.conversations.media_meta import InboundMediaMetaStore
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.interactions import media_ingest, served_media
from tai42_skeleton.interactions.media import store_data_image
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.model_call import operation, prepare
from tai42_skeleton.operations.model_call.errors import (
    CallerAskRefusedError,
    ProviderRefusalError,
    ThreadBusyError,
)
from tai42_skeleton.operations.model_call.pause import thread_wait
from tai42_skeleton.operations.model_call.thread_store import CallThread
from tai42_skeleton.settings.media_ingest import media_retention_settings

from ..._fakes.memory_storage import InMemoryBytesStorage
from ..._fakes.scripted_chat import ScriptedChatModel, answer
from ..._fakes.template_holders import fresh_referees
from ..._interactions_store import configure_interactions_store
from ...conversations.conftest import media_meta_on_fakeredis, put_media_meta
from ._rig import DURABLE, RigStores, bind_rig_stores

pytestmark = pytest.mark.usefixtures("process_app_bound")

_PICTURE = b"\x89PNG picture bytes"


@pytest.fixture(autouse=True)
def _media_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    media_retention_settings.cache_clear()
    yield
    media_retention_settings.cache_clear()


@pytest.fixture(autouse=True)
async def _media_redis(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[aioredis.FakeRedis]:
    async with media_meta_on_fakeredis(monkeypatch) as client:
        yield client


@pytest.fixture(autouse=True)
def storage(monkeypatch: pytest.MonkeyPatch) -> InMemoryBytesStorage:
    fresh_referees(monkeypatch)
    provider = InMemoryBytesStorage()
    monkeypatch.setattr(instance.app._storage_registry, "_provider", provider)
    monkeypatch.setattr(instance.app, "_resource_manager_cache", None)
    return provider


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> RigStores:
    bound = RigStores()
    bind_rig_stores(monkeypatch, bound)
    return bound


async def _upload(principal: str, data: bytes = _PICTURE, *, mime: str = "image/png", filename: str = "pic.png") -> str:
    async def source() -> AsyncIterator[bytes]:
        yield data

    ingested = await media_ingest.ingest_principal_media(
        source=source(), declared_mime=mime, filename=filename, declared_size=len(data), principal=principal
    )
    return ingested.media_id


def _blocks(model: ScriptedChatModel) -> list[dict[str, Any]]:
    message = next(m for m in model.sent[0] if isinstance(m, HumanMessage))
    assert isinstance(message.content, list)
    return [block for block in message.content if isinstance(block, dict)]


async def _bound_to(media_id: str) -> tuple[bool, str | None]:
    meta = await InboundMediaMetaStore(ConversationsSettings()).get(media_id)
    assert meta is not None
    return meta.pending, meta.bound_record_id


async def test_a_pending_upload_of_the_callers_is_bound_to_the_runs_row_and_read_again_once_bound(
    stores: RigStores,
) -> None:
    media_id = await _upload("alice")
    first = stores.script(answer("a picture"))
    again = stores.script(answer("the same picture"))

    await stores.call(run="run-1", input={"text": "what is it?", "attachments": [media_id]})
    assert await _bound_to(media_id) == (False, "run-1")
    await stores.call(run="run-2", input={"text": "and now?", "attachments": [f"{MEDIA_ROUTE_PREFIX}{media_id}"]})

    assert await _bound_to(media_id) == (False, "run-1")
    for model in (first, again):
        [image] = [block for block in _blocks(model) if block.get("type") == "image"]
        assert image["base64"] == base64.b64encode(_PICTURE).decode("ascii")
        assert image["mime_type"] == "image/png"


@pytest.mark.parametrize("case", ["another principal's", "a visitor's", "expired", "unknown"])
async def test_a_media_not_the_callers_is_refused_before_any_model_request(stores: RigStores, case: str) -> None:
    store = InboundMediaMetaStore(ConversationsSettings())
    if case == "unknown":
        media_id = "u" * 43
    elif case == "a visitor's":
        media_id = "v" * 43
        await put_media_meta(store, media_id, pending=True, bound_record_id=None, expiry_at=time.time() + 600)
    else:
        media_id = await _upload("alice" if case == "expired" else "bob")
    if case == "expired":
        await store.make_due(media_id, now=time.time() - 1)
    model = stores.script()

    with pytest.raises(BadRequestError) as refused:
        await stores.call(input={"text": "what is it?", "attachments": [media_id]})

    assert str(refused.value) == f"media {media_id} is unknown, expired or not yours"
    assert model.sent == []


@pytest.mark.parametrize(
    "refusal",
    [
        "caller ask",
        "checkpoint",
        "another attachment",
        "a bound media's bytes gone",
        "its own bytes gone",
        "waiting run",
    ],
)
async def test_a_refused_call_binds_no_upload_and_an_inputs_refusal_ends_no_waiting_run(
    stores: RigStores, monkeypatch: pytest.MonkeyPatch, storage: InMemoryBytesStorage, refusal: str
) -> None:
    media_id = await _upload("alice")
    ended: list[str | None] = []

    @contextlib.asynccontextmanager
    async def _held(thread: CallThread) -> AsyncIterator[None]:
        ended.append(thread.given)
        yield

    monkeypatch.setattr(operation, "thread_held_for_call", _held)
    stores.script()
    arguments: dict[str, Any] = {"thread": "t"}
    attachments = [media_id]
    if refusal == "caller ask":

        def _refused(_tools: Any) -> None:
            raise CallerAskRefusedError("no landing")

        monkeypatch.setattr(prepare, "refuse_caller_ask_without_landing", _refused)
    elif refusal == "checkpoint":
        arguments["checkpoint"] = "c1"
    elif refusal == "another attachment":
        attachments.append("u" * 43)
    elif refusal == "its own bytes gone":
        storage.items.clear()
    elif refusal.endswith("bytes gone"):
        gone = "g" * 43
        await put_media_meta(
            InboundMediaMetaStore(ConversationsSettings()),
            gone,
            pending=False,
            bound_record_id="msg-1",
            expiry_at=time.time() + 600,
        )
        attachments.append(gone)
    else:

        @contextlib.asynccontextmanager
        async def _still_busy(thread: CallThread) -> AsyncIterator[None]:
            raise ThreadBusyError(str(thread.given), 1, thread_wait.PAUSED_STATE)
            yield

        monkeypatch.setattr(operation, "thread_held_for_call", _still_busy)

    with pytest.raises(OperationError):
        await stores.call(
            input={"text": "what is it?", "attachments": attachments},
            **arguments,
        )

    assert await _bound_to(media_id) == (True, None)
    assert ended == []
    assert all(not list(saver.list(None)) for saver in stores.savers.values())


async def test_one_upload_named_twice_is_bound_once_and_read_in_both_places(stores: RigStores) -> None:
    media_id = await _upload("alice")
    model = stores.script(answer("twice"))
    line = {"role": "user", "content": "earlier", "attachments": [media_id]}

    await stores.call(thread="t", input={"text": "now", "unseen": [line], "attachments": [media_id]})

    assert await _bound_to(media_id) == (False, "run-1")
    images = [
        block["base64"]
        for message in model.sent[0]
        if isinstance(message, HumanMessage)
        for block in message.content
        if isinstance(block, dict) and block["type"] == "image"
    ]
    assert images == [base64.b64encode(_PICTURE).decode("ascii")] * 2


async def test_a_picture_the_outbound_store_holds_is_read_in_a_line_and_in_the_attachments(
    stores: RigStores, monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any
) -> None:
    configure_interactions_store(monkeypatch)
    monkeypatch.setattr(served_media, "client_ctx", fake_client_ctx)
    store = InteractionStore(interactions_settings().key_prefix)
    encoded = base64.b64encode(_PICTURE).decode("ascii")
    media_id = await store_data_image(store, fake_redis, f"data:image/png;base64,{encoded}", ttl_seconds=120)
    model = stores.script(answer("seen"))
    line = {"role": "assistant", "content": "the picture sent", "attachments": [media_id]}

    await stores.call(thread="t", input={"text": "what was it?", "unseen": [line], "attachments": [media_id]})

    sent = [message.content for message in model.sent[0] if isinstance(message, AIMessage)]
    assert sent == [f"the picture sent\nAttached file: {media_id} (image/png)"]
    [image] = [block for block in model.sent[0][-1].content if isinstance(block, dict) and block["type"] == "image"]
    assert image["base64"] == encoded


async def test_an_assistant_line_names_an_inline_image_and_a_media_in_the_order_given(stores: RigStores) -> None:
    media_id = await _upload("alice")
    model = stores.script(answer("seen"))
    attachments = [{"url": "data:image/gif;base64,AAAA"}, media_id]
    line = {"role": "assistant", "content": "the pictures", "attachments": attachments}

    await stores.call(thread="t", input={"text": "which?", "unseen": [line]})

    assert [message.text for message in model.sent[0] if isinstance(message, AIMessage)] == [
        f"the pictures\nAttached file: inline image (image/gif)\nAttached file: {media_id} (image/png)"
    ]


@pytest.mark.parametrize("provider", ["openai", "anthropic", "google"])
@pytest.mark.parametrize(("mime", "filename"), [("text/csv", "rows.csv"), ("text/plain", "notes.txt")])
async def test_a_text_document_is_handed_to_every_provider_as_text(
    stores: RigStores, mime: str, filename: str, provider: str
) -> None:
    media_id = await _upload("alice", "name,city\nAda,Köln\n".encode(), mime=mime, filename=filename)
    model = stores.script(answer("read"))

    await stores.call(input={"text": "what is in it?", "attachments": [media_id]}, llm_provider=provider)

    assert _blocks(model)[1] == {"type": "text", "text": "name,city\nAda,Köln\n"}


async def test_a_text_document_is_handed_without_its_utf_8_signature(stores: RigStores) -> None:
    media_id = await _upload("alice", "name,city\nAda,Köln\n".encode("utf-8-sig"), mime="text/csv", filename="rows.csv")
    model = stores.script(answer("read"))

    await stores.call(input={"text": "what is in it?", "attachments": [media_id]})

    assert _blocks(model)[1] == {"type": "text", "text": "name,city\nAda,Köln\n"}


@pytest.mark.parametrize("encoding", ["latin-1", "cp1251", "utf-16"])
async def test_a_text_document_that_is_not_utf_8_is_refused_before_any_model_request(
    stores: RigStores, encoding: str
) -> None:
    text = "город" if encoding == "cp1251" else "Köln"
    media_id = await _upload("alice", text.encode(encoding), mime="text/csv", filename="rows.csv")
    model = stores.script(answer("read"))

    with pytest.raises(BadRequestError) as raised:
        await stores.call(
            input={"text": "what is in it?", "attachments": [media_id]}, thread="t", checkpoint_provider=DURABLE
        )

    assert (raised.value.status, raised.value.message) == (
        400,
        f"a text/csv attachment {media_id} is not UTF-8 text",
    )
    assert model.sent == []
    assert all(not list(saver.list(None)) for saver in stores.savers.values())
    assert await _bound_to(media_id) == (True, None)


async def _refused_file(case: str) -> tuple[str, str]:
    """A media the platform refuses to read for ``alice``, and the text it refuses it with."""
    if case == "another encoding":
        media_id = await _upload("alice", "Ada,Köln".encode("latin-1"), mime="text/csv", filename="rows.csv")
        return media_id, f"a text/csv attachment {media_id} is not UTF-8 text"
    media_id = "u" * 43
    return media_id, f"media {media_id} is unknown, expired or not yours"


@pytest.mark.parametrize("role", ["user", "assistant"])
@pytest.mark.parametrize("case", ["another encoding", "unknown"])
async def test_a_file_of_a_line_the_platform_refuses_is_named_in_the_lines_text_and_the_call_answered(
    stores: RigStores, caplog: pytest.LogCaptureFixture, case: str, role: str
) -> None:
    media_id, refusal = await _refused_file(case)
    model = stores.script(answer("went on"))
    line = {"role": role, "content": "the rows", "attachments": [media_id]}

    answered = await stores.call(thread="t", input={"text": "and now?", "unseen": [line]})

    assert answered == "went on"
    handed = model.sent[0][-2]
    assert (handed.type, handed.text) == (
        "human" if role == "user" else "ai",
        f"the rows\nAttached file: {media_id} ({refusal})",
    )
    assert all(block["type"] == "text" for block in handed.content if isinstance(block, dict))
    [logged] = [record.getMessage() for record in caplog.records if "is not handed" in record.getMessage()]
    assert logged == f"line 0 attachment {media_id} is not handed: {refusal}"


async def test_a_line_s_readable_file_is_handed_beside_a_refused_one(stores: RigStores) -> None:
    picture = await _upload("alice")
    media_id, refusal = await _refused_file("another encoding")
    model = stores.script(answer("seen"))
    line = {"role": "user", "attachments": [media_id, picture]}

    await stores.call(thread="t", input={"text": "and now?", "unseen": [line]})

    words, image = _blocks(model)
    assert words == {"type": "text", "text": f"Attached file: {media_id} ({refusal})"}
    assert (image["type"], image["base64"]) == ("image", base64.b64encode(_PICTURE).decode("ascii"))
    assert (await _bound_to(picture), await _bound_to(media_id)) == ((False, "run-1"), (True, None))


async def test_a_line_s_refused_file_stays_named_once_the_provider_refused_the_input(stores: RigStores) -> None:
    picture = await _upload("alice")
    media_id, refusal = await _refused_file("another encoding")
    stores.script(_ProviderRefusedError())
    line = {"role": "user", "content": "both", "attachments": [media_id, picture]}

    with pytest.raises(ProviderRefusalError):
        await stores.call(thread="t", input={"text": "x", "unseen": [line]}, checkpoint_provider=DURABLE)

    named = f"both\nAttached file: {media_id} ({refusal})\nAttached file: {picture} (image/png)"
    assert stores.lines() == [("human", named)]


class _ProviderRefusedError(Exception):
    """A provider's refusal of the request itself."""

    status_code = 400
