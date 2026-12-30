"""Tests for the ElevenLabs client: the connection's key, the multipart request on the wire,
the settings, non-2xx propagation, and redirect refusal (the key never reaches a redirect
host).

The calls run through tai42-kit's real curl client against a loopback stub (a
transport-level mock cannot intercept curl_cffi); no test reaches an ElevenLabs host.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from email import message_from_string
from typing import Any

import pytest
from curl_cffi.requests.exceptions import Timeout
from tai42_contract.connectors import call_connection

from tai42_tools_elevenlabs._internal.tools.elevenlabs_client import (
    ElevenLabsSettings,
    create_transcript,
    elevenlabs_settings,
)

from .conftest import elevenlabs_connection, transcript_reply

_JSON = {"Content-Type": "application/json"}


def _form_parts(request: dict[str, Any]) -> dict[str, tuple[str | None, str]]:
    """The request's multipart form: each field's file name and content, by the field's name."""
    message = message_from_string(f"Content-Type: {request['headers']['content-type']}\n\n{request['body']}")
    assert message.get_content_type() == "multipart/form-data"
    parts: dict[str, tuple[str | None, str]] = {}
    for part in message.walk():
        if part.is_multipart():
            continue
        name = part.get_param("name", header="content-disposition")
        content = part.get_payload()
        assert isinstance(name, str)
        assert isinstance(content, str)
        parts[name] = (part.get_filename(), content)
    return parts


@pytest.mark.parametrize("api_key", [None, ""])
def test_a_connection_without_a_key_raises_naming_it(api_key: str | None) -> None:
    connection = elevenlabs_connection(api_key=api_key)
    with pytest.raises(ValueError, match=f"connection {connection.id} holds no ElevenLabs API key"):
        asyncio.run(create_transcript(connection, b"sound"))


@pytest.mark.usefixtures("elevenlabs_env")
def test_settings_default_to_the_public_api() -> None:
    assert elevenlabs_settings() == ElevenLabsSettings(
        api_base_url="https://api.elevenlabs.io", http_timeout_seconds=240
    )


@pytest.mark.usefixtures("resource_manager")
def test_the_request_carries_the_key_the_model_and_the_file(
    elevenlabs_env: Callable[..., None], stub_server: Any
) -> None:
    elevenlabs_env(api_key="key_abc", api_base_url=stub_server.base_url)
    text = asyncio.run(create_transcript(call_connection(), b"ID3 \x00 sound"))
    assert text == "hello"

    (request,) = stub_server.requests
    assert request["method"] == "POST"
    assert request["path"] == "/v1/speech-to-text"
    assert request["headers"]["xi-api-key"] == "key_abc"
    assert _form_parts(request) == {
        "model_id": (None, "scribe_v3"),
        "tag_audio_events": (None, "false"),
        "file": ("audio", "ID3 \x00 sound"),
    }


@pytest.mark.usefixtures("resource_manager")
def test_the_timeout_setting_ends_a_slow_call(elevenlabs_env: Callable[..., None], stub_server: Any) -> None:
    elevenlabs_env(api_base_url=stub_server.base_url, timeout=0.2)

    def slow(_request: dict[str, Any]) -> tuple[int, dict[str, str], str]:
        time.sleep(1)
        return transcript_reply("late")

    stub_server.set_responder(slow)
    with pytest.raises(Timeout):
        asyncio.run(create_transcript(call_connection(), b"sound"))


@pytest.mark.usefixtures("resource_manager")
def test_a_non_2xx_raises_with_its_body_and_without_the_key(
    elevenlabs_env: Callable[..., None], stub_server: Any
) -> None:
    elevenlabs_env(api_key="key_secret", api_base_url=stub_server.base_url)
    detail = {"detail": {"type": "authentication_error", "code": "invalid_api_key", "message": "Invalid API key"}}
    stub_server.set_responder(lambda _r: (401, _JSON, json.dumps(detail)))
    with pytest.raises(ValueError, match="transcript create failed: HTTP 401") as excinfo:
        asyncio.run(create_transcript(call_connection(), b"sound"))
    assert "Invalid API key" in str(excinfo.value)
    assert "key_secret" not in str(excinfo.value)


@pytest.mark.usefixtures("resource_manager")
def test_a_redirect_is_not_followed(elevenlabs_env: Callable[..., None], stub_server: Any, local_server: Any) -> None:
    elevenlabs_env(api_key="key_secret", api_base_url=stub_server.base_url)
    target = f"{local_server.base_url}/v1/speech-to-text"
    stub_server.set_responder(lambda _r: (307, {"Location": target}, ""))
    with pytest.raises(ValueError, match="transcript create failed: HTTP 307") as excinfo:
        asyncio.run(create_transcript(call_connection(), b"sound"))
    # The redirect target recorded no request: the key never left the configured host.
    assert local_server.requests == []
    assert "key_secret" not in str(excinfo.value)
