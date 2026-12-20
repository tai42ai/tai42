"""A model call's attachments, in their four forms, reaching the model as image blocks, a document as a file block.

Over ``model_call_stack``: a media id the media door minted is bound to the call's row and read, an image or a
document, and an image's same id on a second call is read again as a bound media, its served reference the same media;
another principal's pending id is refused with the spine's text; a stored file is read through the storage's one check
and another principal's is refused with that check's text; an image by an ``https`` URL, by an ``http`` one and by a
``data:`` URI each reaches the model as given, the provider's refusal of one ending the call with its ``502``; an
attachment with no text is a whole input.
"""

from __future__ import annotations

import base64
from collections.abc import Callable

import pytest
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX

from tai42_e2e.channel_stubs import TINY_PNG
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.media_uploads import uploaded_media
from tai42_e2e.session_setup import person
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.media_results import PDF_BYTES, PDF_DATA_URL

from ._model_call_support import called, image_urls, refused, sent_messages

pytestmark = pytest.mark.needs("helper:llm", "store:redis", "setting:checkpoint:redis")

_PNG_DATA = "data:image/png;base64,"


def _user_images(llm_stub: LlmStub, index: int = -1) -> list[str]:
    """The image URLs of the last user message of the ``index``-th model request."""
    users = [message for message in sent_messages(llm_stub, index) if message["role"] == "user"]
    return image_urls(users[-1])


async def test_a_media_id_is_bound_and_read_and_a_second_call_reads_it_by_its_id_and_its_served_reference(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    media_id = await uploaded_media(api, "photo.png", "image/png", TINY_PNG)
    llm_stub.reset()
    llm_stub.script([{"content": "a pixel"}, {"content": "the same pixel"}])

    first = await called(api, {"input": {"text": "what is it", "attachments": [media_id]}})
    second = await called(
        api, {"input": {"text": "again", "attachments": [media_id, f"{MEDIA_ROUTE_PREFIX}{media_id}"]}}
    )

    assert (first["answer"], second["answer"]) == ("a pixel", "the same pixel")
    expected = f"{_PNG_DATA}{base64.b64encode(TINY_PNG).decode()}"
    assert _user_images(llm_stub, 0) == [expected]
    assert _user_images(llm_stub, 1) == [expected, expected]


async def test_a_document_s_media_id_reaches_the_model_as_a_file_block(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    media_id = await uploaded_media(api, "report.pdf", "application/pdf", PDF_BYTES)
    llm_stub.reset()
    llm_stub.script([{"content": "a report"}])

    body = await called(api, {"input": {"text": "what is it", "attachments": [media_id]}})

    assert body["answer"] == "a report"
    (asked,) = [message for message in sent_messages(llm_stub) if message["role"] == "user"]
    assert [part["file"]["file_data"] for part in asked["content"] if part["type"] == "file"] == [PDF_DATA_URL]


async def test_an_attachment_with_no_text_is_a_whole_input(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    media_id = await uploaded_media(api, "photo.png", "image/png", TINY_PNG)
    llm_stub.reset()
    llm_stub.script([{"content": "seen"}])

    assert (await called(api, {"input": {"attachments": [media_id]}}))["answer"] == "seen"
    assert len(_user_images(llm_stub)) == 1


async def test_another_principal_s_pending_media_is_refused(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    media_id = await uploaded_media(person(model_call_stack, uniq), "photo.png", "image/png", TINY_PNG)
    llm_stub.reset()

    answer = await refused(person(model_call_stack, uniq), {"input": {"text": "look", "attachments": [media_id]}})

    assert answer == (400, f"media {media_id} is unknown, expired or not yours")
    assert llm_stub.requests == []


async def test_a_stored_file_is_read_through_the_one_check_and_another_principal_s_refused_with_its_text(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    owner, other = person(model_call_stack, uniq), person(model_call_stack, uniq)
    resource_id = f"{uniq('stored-photo')}.png"
    await owner.post(
        "/api/storage/resources",
        json={"id": resource_id, "content_base64": base64.b64encode(TINY_PNG).decode()},
    )
    llm_stub.reset()
    llm_stub.script([{"content": "stored pixel"}])

    answered = await called(owner, {"input": {"text": "look", "attachments": [{"file": resource_id}]}})
    assert answered["answer"] == "stored pixel"
    assert len(_user_images(llm_stub)) == 1

    fetched = await other.request_raw("GET", f"/api/storage/resources/{resource_id}/content")
    assert fetched.status_code != 200, fetched.text
    llm_stub.reset()
    answer = await refused(other, {"input": {"text": "look", "attachments": [{"file": resource_id}]}})
    assert answer == (fetched.status_code, fetched.json()["error"])
    assert llm_stub.requests == []


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("https://images.example.com/cat.png", id="https"),
        pytest.param("http://images.example.com/cat.png", id="http"),
        pytest.param(f"{_PNG_DATA}{base64.b64encode(TINY_PNG).decode()}", id="data"),
    ],
)
async def test_an_image_by_its_url_reaches_the_model_as_given(
    model_call_stack: TaiStack, llm_stub: LlmStub, url: str
) -> None:
    llm_stub.reset()
    llm_stub.script([{"content": "a cat"}])

    assert (await called(model_call_stack.api(), {"input": {"text": "what", "attachments": [{"url": url}]}}))[
        "answer"
    ] == "a cat"
    assert _user_images(llm_stub) == [url]


async def test_the_provider_s_refusal_of_a_link_is_a_502_with_its_text(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    url, refusal = "https://images.example.com/gone.png", uniq("could not download the image")
    llm_stub.reset()
    llm_stub.script([{"refusal": {"status": 400, "type": "invalid_request_error", "message": refusal}}])

    status, error = await refused(model_call_stack.api(), {"input": {"text": "what", "attachments": [{"url": url}]}})

    assert status == 502
    assert refusal in error
    assert _user_images(llm_stub) == [url]
