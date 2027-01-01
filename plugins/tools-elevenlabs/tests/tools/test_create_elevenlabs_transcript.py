"""Tests for the ``create_elevenlabs_transcript`` tool: the text of the file at an address, a
served reference among them, an address that cannot be read, a call with no connection, and registration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from tai42_contract.connectors import NoCallConnectionError
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX

from tai42_tools_elevenlabs.tools.create_elevenlabs_transcript import create_elevenlabs_transcript

from .conftest import transcript_reply


def test_returns_the_text_of_the_file_at_the_address(
    elevenlabs_env: Callable[..., None], stub_server: Any, resource_manager: Any
) -> None:
    elevenlabs_env(api_base_url=stub_server.base_url)
    resource_manager.files["recordings/note.mp3"] = b"the sound of a note"
    stub_server.set_responder(lambda _r: transcript_reply("Grüße, and good morning."))
    assert asyncio.run(create_elevenlabs_transcript("recordings/note.mp3")) == "Grüße, and good morning."
    (request,) = stub_server.requests
    assert "the sound of a note" in request["body"]


@pytest.mark.parametrize(
    "reference",
    [f"{MEDIA_ROUTE_PREFIX}note-1", f"https://app.example{MEDIA_ROUTE_PREFIX}note-1"],
    ids=["path", "full-link"],
)
def test_a_served_reference_reaches_the_loader_as_it_came(
    elevenlabs_env: Callable[..., None], stub_server: Any, resource_manager: Any, reference: str
) -> None:
    elevenlabs_env(api_base_url=stub_server.base_url)
    resource_manager.files[reference] = b"the sound of a note"
    stub_server.set_responder(lambda _r: transcript_reply("good morning"))
    assert asyncio.run(create_elevenlabs_transcript(reference)) == "good morning"
    (request,) = stub_server.requests
    assert "the sound of a note" in request["body"]


@pytest.mark.usefixtures("resource_manager")
def test_an_address_that_cannot_be_read_raises_before_any_call(
    elevenlabs_env: Callable[..., None], stub_server: Any
) -> None:
    elevenlabs_env(api_base_url=stub_server.base_url)
    with pytest.raises(FileNotFoundError, match=r"recordings/missing\.mp3"):
        asyncio.run(create_elevenlabs_transcript("recordings/missing.mp3"))
    assert stub_server.requests == []


def test_a_call_with_no_connection_raises() -> None:
    with pytest.raises(NoCallConnectionError):
        asyncio.run(create_elevenlabs_transcript("recordings/note.mp3"))


def test_registration(load_registrations: Callable[[str], Any]) -> None:
    app = load_registrations("tai42_tools_elevenlabs.tools.create_elevenlabs_transcript")
    assert set(app.tools.registered) == {"create_elevenlabs_transcript"}
    assert app.tools.tags["create_elevenlabs_transcript"] == {"elevenlabs", "speech-to-text"}
