"""The ``create_elevenlabs_transcript`` tool: the text spoken in the sound file at an address.

Reads the file through the platform's one source loader and sends it to ElevenLabs through the
REST client in :mod:`tai42_tools_elevenlabs._internal.tools.elevenlabs_client`.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.connectors import call_connection

from tai42_tools_elevenlabs._internal.tools.elevenlabs_client import create_transcript


@tai42_app.tools.tool(tags={"elevenlabs", "speech-to-text"})
async def create_elevenlabs_transcript(source: str) -> str:
    """Return the text spoken in a sound file, transcribed by ElevenLabs.

    Args:
        source: The sound file's address: a ``http(s)`` url, a ``data:`` URI, or a bare storage
            resource id.

    Returns:
        The transcript as plain text, in the language spoken.
    """
    connection = call_connection()
    audio, _ = await tai42_app.storage.resource_manager.load(source, with_mime=False)
    return await create_transcript(connection, audio)
