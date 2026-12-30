"""Direct ElevenLabs REST client for the speech-to-text tool.

Sends a file to ElevenLabs' "Create transcript" call through tai42-kit's curl client
(no ``elevenlabs`` SDK) and returns the transcript's text.

Every non-2xx raises ``ValueError`` loudly with the status and body and is never
caught or remapped. The ``xi-api-key`` header is never echoed into a raise, and
redirects are OFF so libcurl cannot replay it onto a redirect host.

The API key is that of the connection the call is handed; one that lacks it raises
naming the connection.

The call is the one published at
https://elevenlabs.io/docs/api-reference/speech-to-text/convert.
"""

from __future__ import annotations

import json
from contextlib import closing

from curl_cffi import CurlMime
from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_contract.app import tai42_app
from tai42_contract.connectors import ResolvedConnection
from tai42_kit.clients.impl.curl import CurlClient
from tai42_kit.settings import TaiBaseSettings, settings_cache

#: ElevenLabs' speech-to-text model for recorded audio (https://elevenlabs.io/docs/overview/models).
MODEL_ID = "scribe_v3"


class ElevenLabsSettings(TaiBaseSettings):
    """ElevenLabs tool configuration, read from the ``ELEVENLABS_`` env group."""

    model_config = SettingsConfigDict(env_prefix="ELEVENLABS_")

    api_base_url: str = Field(
        default="https://api.elevenlabs.io",
        description=(
            "Origin of the ElevenLabs API; change it for an account in a data-residency region, "
            "or to point at a test stand-in."
        ),
    )
    http_timeout_seconds: float = Field(
        default=240.0,
        gt=0,
        description="Longest one call to ElevenLabs may take, in seconds, the upload and the transcription included.",
    )


@settings_cache
def elevenlabs_settings() -> ElevenLabsSettings:
    return ElevenLabsSettings()


#: The field of the connector's way that holds the pasted API key.
API_KEY_FIELD = "api_key"


def _api_key(connection: ResolvedConnection) -> str:
    """The ElevenLabs API key ``connection`` holds, revealed.

    A connection that holds none, or an empty one, raises, so an empty key never reaches ElevenLabs.
    """
    key = connection.credential.fields.get(API_KEY_FIELD)
    if key is None or not key.get_secret_value():
        raise ValueError(f"connection {connection.id} holds no ElevenLabs API key")
    return key.get_secret_value()


async def create_transcript(connection: ResolvedConnection, audio: bytes) -> str:
    """POST ``audio`` to ``/v1/speech-to-text`` and return the text of its transcript.

    A non-2xx raises loudly with ElevenLabs' status and body.
    """
    settings = elevenlabs_settings()
    headers = {"xi-api-key": _api_key(connection)}
    session_ctx = tai42_app.clients.client_ctx(CurlClient, session_params={}, fresh=True)
    with closing(CurlMime()) as form:
        form.addpart("model_id", data=MODEL_ID.encode())
        # The transcript is what is said: without this, sounds may be written into it, as "(laughter)".
        form.addpart("tag_audio_events", data=b"false")
        # Only a part with a file name is sent as a file.
        form.addpart("file", filename="audio", data=audio)
        async with session_ctx as session:
            resp = await session.request(
                url=f"{settings.api_base_url}/v1/speech-to-text",
                method="POST",
                headers=headers,
                multipart=form,
                timeout=settings.http_timeout_seconds,
                allow_redirects=False,
            )
    if not 200 <= resp.status_code < 300:
        raise ValueError(f"ElevenLabs transcript create failed: HTTP {resp.status_code} {resp.text}")
    return json.loads(resp.text)["text"]
