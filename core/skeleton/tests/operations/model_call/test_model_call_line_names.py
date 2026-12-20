"""What an assistant line's text names its files by: an image given in its own URI has no name, every other form is
named as it was given."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from typing import Any

import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from ..._fakes.scripted_chat import answer
from ._rig import Rig, rig_bound

_INLINE = "data:image/png;base64," + base64.b64encode(b"p" * 30_000).decode("ascii")


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        yield bound


def _line(role: str, *urls: str, content: str = "") -> dict[str, Any]:
    return {"role": role, "content": content, "attachments": [{"url": url} for url in urls]}


def _texts(messages: list[BaseMessage]) -> list[str]:
    return [message.text for message in messages if isinstance(message, HumanMessage | AIMessage)]


async def test_an_inline_image_of_an_assistant_line_leaves_the_threads_earlier_turns_standing(rig: Rig) -> None:
    rig.script(answer("noted"))
    second = rig.script(answer("alice"))
    await rig.call(thread="t", input={"text": "my name is alice"})

    await rig.call(thread="t", input={"text": "who am i?", "unseen": [_line("assistant", _INLINE, content="here")]})

    assert _texts(second.sent[0]) == [
        "my name is alice",
        "noted",
        "here\nAttached file: inline image (image/png)",
        "who am i?",
    ]


@pytest.mark.parametrize("scheme", ["data", "DATA"])
async def test_an_assistant_line_of_inline_images_alone_names_each(rig: Rig, scheme: str) -> None:
    model = rig.script(answer("seen"))
    images = [f"{scheme}:image/png;base64,AAAA", f"{scheme}:image/gif;base64,AAAA"]

    await rig.call(thread="t", input={"text": "now", "unseen": [_line("assistant", *images)]})

    assert [message.text for message in model.sent[0] if isinstance(message, AIMessage)] == [
        "Attached file: inline image (image/png)\nAttached file: inline image (image/gif)"
    ]


async def test_an_inline_image_of_a_user_line_is_an_image_block(rig: Rig) -> None:
    model = rig.script(answer("seen"))

    await rig.call(thread="t", input={"text": "now", "unseen": [_line("user", _INLINE, content="here")]})

    line = next(message for message in model.sent[0] if isinstance(message, HumanMessage))
    assert line.text == "here"
    assert [block["url"] for block in line.content if isinstance(block, dict) and block["type"] == "image"] == [_INLINE]


async def test_an_image_by_its_web_url_is_named_by_it_in_an_assistant_line(rig: Rig) -> None:
    model = rig.script(answer("seen"))
    url = "https://example.com/cat.png"

    await rig.call(thread="t", input={"text": "now", "unseen": [_line("assistant", url, content="here")]})

    assert [message.text for message in model.sent[0] if isinstance(message, AIMessage)] == [
        f"here\nAttached file: {url} (image/*)"
    ]
