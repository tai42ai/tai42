"""An image reaches each provider in the form its API takes, and the platform makes no request of its own for one.

Each provider's chat model is built through the kit against a local stand-in of its API, and the request it received
is read. Any name looked up but the stand-in's fails the test. Each provider's package is an optional extra; its cases
need it installed.
"""

from __future__ import annotations

import base64
import socket
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any, override

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.content import create_image_block
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import Field, SecretStr

from tai42_kit.llm.image_blocks import ImageLinkRefusedError, check_image_links, image_handing_class

from ._provider_stub import PROVIDERS, VENDOR_IMPORT_WARNINGS, ProviderStub, build_against

pytestmark = VENDOR_IMPORT_WARNINGS

_LINK = "https://files.example.com/a.png?size=2"
_PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode()
_DATA = f"data:image/png;base64,{_PNG}"

_SHAPES: dict[str, dict[str, Any]] = {
    "link": dict(create_image_block(url=_LINK)),
    "link-chat-completions": {"type": "image_url", "image_url": {"url": _LINK}},
    "data": dict(create_image_block(url=_DATA)),
    "data-chat-completions": {"type": "image_url", "image_url": {"url": _DATA}},
    "base64": dict(create_image_block(base64=_PNG, mime_type="image/png")),
}


def _openai_shape(url: str) -> dict[str, Any]:
    return {"type": "image_url", "image_url": {"url": url}}


# provider -> (the block its request carries for a link, None where its API takes none; for the image itself)
_SENT: dict[str, tuple[Any, Any]] = {
    "openai": (_openai_shape(_LINK), _openai_shape(_DATA)),
    "xai": (_openai_shape(_LINK), _openai_shape(_DATA)),
    "mistral": (_openai_shape(_LINK), _openai_shape(_DATA)),
    "huggingface": (_openai_shape(_LINK), _openai_shape(_DATA)),
    "anthropic": (
        {"type": "image", "source": {"type": "url", "url": _LINK}},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": _PNG}},
    ),
    "google": (
        {"fileData": {"file_uri": _LINK, "mime_type": "image/png"}},
        {"inlineData": {"data": _PNG, "mime_type": "image/png"}},
    ),
    "ollama": (None, [_PNG]),
}


@pytest.fixture(autouse=True)
def _no_outgoing_request(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    looked_up: list[str] = []
    resolve = socket.getaddrinfo

    def only_the_stub(host: Any, *args: Any, **kwargs: Any) -> Any:
        name = host.decode() if isinstance(host, bytes) else host
        if name != "127.0.0.1":
            looked_up.append(name)
            raise OSError(f"an outgoing request to {name}")
        return resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", only_the_stub)
    yield
    assert looked_up == []


def _by_person(block: dict[str, Any]) -> list[BaseMessage]:
    return [HumanMessage(content=[{"type": "text", "text": "what is it?"}, block])]


def _by_tool(block: dict[str, Any]) -> list[BaseMessage]:
    call = {"name": "look", "args": {}, "id": "call00001"}
    return [
        HumanMessage(content="look"),
        AIMessage(content="", tool_calls=[call]),
        ToolMessage(content=[block], tool_call_id="call00001", name="look"),
    ]


def _values(sent: Any) -> Iterator[Any]:
    """Every value the request's body holds, at any depth."""
    yield sent
    for inner in sent.values() if isinstance(sent, dict) else sent if isinstance(sent, list) else ():
        yield from _values(inner)


@pytest.mark.parametrize("written", [_by_person, _by_tool])
@pytest.mark.parametrize("shape", list(_SHAPES))
@pytest.mark.parametrize("provider", list(PROVIDERS))
def test_an_image_reaches_the_provider_as_its_api_takes_it(
    stub: ProviderStub, provider: str, shape: str, written: Any
) -> None:
    link, image = _SENT[provider]
    expected = link if shape.startswith("link") else image
    llm = build_against(provider, stub)
    messages = written(_SHAPES[shape])
    if expected is None:
        with pytest.raises(ImageLinkRefusedError, match=f"^the model provider {provider} takes an image"):
            llm.invoke(messages)
        assert stub.requests == []
        return
    llm.invoke(messages)
    assert len(stub.requests) == 1
    assert expected in list(_values(stub.requests[0].body))


def test_google_is_named_the_type_of_a_link_only_where_the_link_tells_an_images(stub: ProviderStub) -> None:
    llm = build_against("google", stub)
    llm.invoke(_by_person(dict(create_image_block(url="https://files.example.com/picture.php"))))
    assert {"fileData": {"file_uri": "https://files.example.com/picture.php"}} in list(_values(stub.requests[0].body))


def test_google_is_handed_the_link_of_any_file_a_message_holds(stub: ProviderStub) -> None:
    link = "https://files.example.com/a.pdf"
    llm = build_against("google", stub)
    llm.invoke(_by_person({"type": "file", "url": link, "mime_type": "application/pdf"}))
    assert {"fileData": {"file_uri": link, "mime_type": "application/pdf"}} in list(_values(stub.requests[0].body))


def test_google_keeps_the_signature_of_an_image_it_drew(stub: ProviderStub) -> None:
    signature = base64.b64encode(b"signed").decode()
    drawn = {**_SHAPES["data-chat-completions"], "extras": {"signature": signature}}
    llm = build_against("google", stub)
    llm.invoke([HumanMessage(content="draw"), AIMessage(content=[drawn]), HumanMessage(content="again")])
    assert signature in list(_values(stub.requests[0].body))


_PERCENT_ENCODED = "data:image/svg+xml,%3Csvg%3E%3C%2Fsvg%3E"


@pytest.mark.parametrize("provider", ["google", "ollama", "anthropic"])
def test_a_percent_encoded_data_uri_is_sent_as_its_bytes(stub: ProviderStub, provider: str) -> None:
    llm = build_against(provider, stub)
    llm.invoke(_by_person(dict(create_image_block(url=_PERCENT_ENCODED))))
    assert base64.b64encode(b"<svg></svg>").decode() in list(_values(stub.requests[0].body))


@pytest.mark.parametrize("written", [_by_person, _by_tool])
@pytest.mark.parametrize(
    "block",
    [
        dict(create_image_block(url=_PERCENT_ENCODED)),
        {"type": "image_url", "image_url": {"url": _PERCENT_ENCODED}},
        {"type": "image_url", "image_url": _PERCENT_ENCODED},
    ],
    ids=["library", "chat-completions", "bare address"],
)
def test_anthropic_is_sent_a_percent_encoded_data_uri_as_base64_with_its_type(
    stub: ProviderStub, block: dict[str, Any], written: Any
) -> None:
    build_against("anthropic", stub).invoke(written(block))
    source = {
        "type": "base64",
        "media_type": "image/svg+xml",
        "data": base64.b64encode(b"<svg></svg>").decode(),
    }
    assert {"type": "image", "source": source} in list(_values(stub.requests[0].body))


def test_anthropic_keeps_the_cache_mark_of_a_percent_encoded_image(stub: ProviderStub) -> None:
    marked = {**create_image_block(url=_PERCENT_ENCODED), "cache_control": {"type": "ephemeral"}}
    build_against("anthropic", stub).invoke(_by_person(marked))
    assert stub.requests[0].body["messages"][0]["content"][1]["cache_control"] == {"type": "ephemeral"}


def _two_tools_answer(first: Any, second: Any) -> list[BaseMessage]:
    calls = [{"name": "look", "args": {}, "id": call_id} for call_id in ("c1", "c2")]
    return [
        HumanMessage(content="look"),
        AIMessage(content="", tool_calls=calls),
        ToolMessage(content=first, tool_call_id="c1", name="look"),
        ToolMessage(content=second, tool_call_id="c2", name="look"),
    ]


def test_openai_chat_completions_is_sent_the_images_of_tools_in_one_user_message_after_their_results(
    stub: ProviderStub,
) -> None:
    text = {"type": "text", "text": "the front"}
    messages = [
        *_two_tools_answer([text, _SHAPES["base64"]], [_SHAPES["link"], _SHAPES["data-chat-completions"]]),
        AIMessage(content="both seen"),
        HumanMessage(content="and now?"),
    ]
    build_against("openai", stub).invoke(messages)

    assert stub.requests[0].path == "/v1/chat/completions"
    sent = stub.requests[0].body["messages"]
    assert [message["role"] for message in sent] == ["user", "assistant", "tool", "tool", "user", "assistant", "user"]
    assert [sent[2]["tool_call_id"], sent[3]["tool_call_id"]] == ["c1", "c2"]
    assert sent[2]["content"] == [
        text,
        {"type": "text", "text": "[attachment 1, in the next user message]"},
    ]
    assert sent[3]["content"] == [
        {"type": "text", "text": "[attachment 2, in the next user message]"},
        {"type": "text", "text": "[attachment 3, in the next user message]"},
    ]
    assert sent[4]["content"] == [
        {"type": "text", "text": "[attachment 1 of the tool results]"},
        _openai_shape(_DATA),
        {"type": "text", "text": "[attachment 2 of the tool results]"},
        _openai_shape(_LINK),
        {"type": "text", "text": "[attachment 3 of the tool results]"},
        _openai_shape(_DATA),
    ]


def test_openai_chat_completions_is_sent_the_file_of_a_tool_in_a_user_message(stub: ProviderStub) -> None:
    file = {"type": "file", "base64": _PNG, "mime_type": "application/pdf", "filename": "a.pdf"}
    build_against("openai", stub).invoke(_by_tool(file))
    sent = stub.requests[0].body["messages"]
    assert [part["type"] for part in sent[2]["content"]] == ["text"]
    assert sent[3]["role"] == "user"
    assert sent[3]["content"][1] == {
        "type": "file",
        "file": {"file_data": f"data:application/pdf;base64,{_PNG}", "filename": "a.pdf"},
    }


def test_openai_chat_completions_is_sent_tool_results_of_text_alone_as_they_are(stub: ProviderStub) -> None:
    text = [{"type": "text", "text": "the front"}]
    build_against("openai", stub).invoke(_two_tools_answer(text, "the back"))
    sent = stub.requests[0].body["messages"]
    assert [message["content"] for message in sent[2:]] == [text, "the back"]


@pytest.mark.parametrize(
    ("settings", "given"),
    [({"use_responses_api": True}, {}), ({}, {"tools": [{"type": "web_search"}]})],
    ids=["by a setting", "by the call's tools"],
)
def test_openai_responses_is_sent_the_image_of_a_tool_in_its_result(
    settings: dict[str, Any], given: dict[str, Any]
) -> None:
    from langchain_openai import ChatOpenAI

    seen: list[list[BaseMessage]] = []

    class _Seen(ChatOpenAI):
        def _generate(self, messages: list[BaseMessage], *_: Any, **__: Any) -> ChatResult:
            seen.append(messages)
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

    messages = _by_tool(_SHAPES["base64"])
    image_handing_class("openai", _Seen)(model="m", api_key=SecretStr("k"), **settings).invoke(messages, **given)
    assert seen == [messages]


def test_ollama_is_sent_an_image_whose_base64_names_a_file_as_the_image(
    stub: ProviderStub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "held").write_bytes(b"the host's own")
    monkeypatch.chdir(tmp_path)
    llm = build_against("ollama", stub)
    llm.invoke(_by_person(dict(create_image_block(base64="held", mime_type="image/png"))))
    assert ["held"] in list(_values(stub.requests[0].body))


class _Vendor(BaseChatModel):
    """A chat model that keeps the messages each generation hook was handed."""

    seen: list[list[BaseMessage]] = Field(default_factory=list)

    @property
    @override
    def _llm_type(self) -> str:
        return "vendor"

    def _generate(self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **_: Any) -> ChatResult:
        self.seen.append(messages)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

    async def _agenerate(
        self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **_: Any
    ) -> ChatResult:
        self.seen.append(messages)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

    def _stream(
        self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **_: Any
    ) -> Iterator[ChatGenerationChunk]:
        self.seen.append(messages)
        yield ChatGenerationChunk(message=AIMessageChunk(content="ok"))

    async def _astream(
        self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **_: Any
    ) -> AsyncIterator[ChatGenerationChunk]:
        self.seen.append(messages)
        yield ChatGenerationChunk(message=AIMessageChunk(content="ok"))


async def test_every_call_of_a_model_hands_its_images_in_the_providers_form() -> None:
    llm = image_handing_class("mistral", _Vendor)()
    messages = _by_person(_SHAPES["link"])
    llm.invoke(messages)
    await llm.ainvoke(messages)
    assert [chunk.text for chunk in llm.stream(messages) if chunk.text] == ["ok"]
    assert [chunk.text async for chunk in llm.astream(messages) if chunk.text] == ["ok"]
    assert [seen[0].content[1] for seen in llm.seen] == [_openai_shape(_LINK)] * 4
    assert messages == _by_person(_SHAPES["link"])
    assert type(llm).__name__ == "_Vendor"


def test_messages_holding_no_image_are_handed_as_they_are() -> None:
    llm = image_handing_class("google", _Vendor)()
    messages = [SystemMessage(content="be brief"), HumanMessage(content=["hi", {"type": "text", "text": "there"}])]
    llm.invoke(messages)
    assert llm.seen == [messages]


def test_only_ollama_refuses_an_image_by_its_link() -> None:
    refusing = []
    for provider in PROVIDERS:
        try:
            check_image_links(provider)
        except ImageLinkRefusedError as exc:
            refusing.append(str(exc))
    assert refusing == [
        "the model provider ollama takes an image as its bytes, never by its link: "
        "give the image as an upload, a stored file or a data: URI"
    ]


def test_an_unknown_provider_is_refused() -> None:
    with pytest.raises(ValueError, match="Unsupported chat model provider: 'nope'"):
        check_image_links("nope")
    with pytest.raises(ValueError, match="Unsupported chat model provider: 'nope'"):
        image_handing_class("nope", _Vendor)
