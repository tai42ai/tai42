# tai42-tools-elevenlabs

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

ElevenLabs speech-to-text tool for the TAI ecosystem — one manifest-loaded REST tool
that takes the address of a sound file and returns the text spoken in it.

The ElevenLabs traffic is direct REST through tai42-kit's curl client (no `elevenlabs`
SDK). The package registers its tool through the `tai42_app` handle from
`tai42_contract.app` and never imports the skeleton.

## The TAI ecosystem

TAI is an open-source runtime for MCP tools, agents, and workflows. A tool is a
callable the host loads from a plugin manifest; this package supplies the ElevenLabs
speech-to-text tool. The ecosystem is open-ended, so this repo is this tool's own full
doc home, and the documentation site covers the platform-level story:

- Tools and extensions concept: https://docs.tai42.ai/concepts/tools-and-extensions
- Build a tool (guide): https://docs.tai42.ai/guides/build-a-tool
- Plugin catalog: https://docs.tai42.ai/plugins

## Install

Requires **Python 3.13+**. Install from PyPI into the environment that runs the
server:

```bash
uv add tai42-tools-elevenlabs
```

Or from source — clone this repo and add it as an editable dependency; the
`tai42-*` dependencies resolve in-tree from the workspace.

```bash
git clone https://github.com/tai42ai/tai42   # next to your app checkout
cd /path/to/your/app
uv add --editable ../tai42/plugins/tools-elevenlabs
```

## Catalog

| Tool                           | Description                                                                     |
| ------------------------------ | ------------------------------------------------------------------------------- |
| `create_elevenlabs_transcript` | Takes the address of a sound file (`source`) and returns the text spoken in it. |

## The ElevenLabs connection

The tool acts as an ElevenLabs account: the plugin ships the connector `elevenlabs` (one
way: paste an ElevenLabs API key), and each tool call receives the caller's own connection
of it, else the deployment's shared one. A call with no connection to act as is refused
before any request. A key restricted to some endpoints must allow speech to text.

## Transcribing a file

`source` is an `http(s)` URL, a `data:` URI, a bare storage resource id, or the served
reference of a file sent to the deployment — the same addresses the built-in
`document_link_to_text` tool takes:

```json
{ "source": "https://app.example/recordings/note.mp3" }
```

A served reference is the address an attachment carries: the path
`/api/interactions/media/{media_id}`, or the full link where the deployment has a public
address (`TAI_PUBLIC_BASE_URL`). The platform opens both forms in its own process, so
the tool needs no public address to read such a file.

The platform reads the file and the tool sends its bytes to ElevenLabs' `scribe_v3`
model, which detects the language itself. The result is the transcript as plain text;
sounds that are not speech are left out of it.

ElevenLabs takes the common audio formats (AAC, AIFF, FLAC, M4A, MP3, OGG, OPUS, WAV,
WebM), and the sound of a video file, of at least 100 milliseconds, up to 15 hours and
under 5 GB; its
[speech-to-text page](https://elevenlabs.io/docs/overview/capabilities/speech-to-text)
holds the current list. The platform's own limit on a file fetched from a URL is lower:
`TAI_URL_GUARD_MAX_RESPONSE_BYTES`, 100 MiB by default.

An address the platform refuses or cannot read raises before anything is sent to
ElevenLabs. Every ElevenLabs non-2xx raises loudly with its status and body, and the API
key is never echoed into the error. Redirects are not followed, so the key cannot reach
another host.

## Configuration

| Setting         | Env var                           | Default                     | Purpose                                                                                                           |
| --------------- | --------------------------------- | --------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| API base        | `ELEVENLABS_API_BASE_URL`         | `https://api.elevenlabs.io` | ElevenLabs API origin; an account in a data-residency region has its own. Privileged — receives the API key.      |
| Request timeout | `ELEVENLABS_HTTP_TIMEOUT_SECONDS` | `240`                       | Longest one call to ElevenLabs may take, the upload and the transcription included. Raise it for long recordings. |

The API key is the connection's, never a setting. A connection that lacks it raises
loudly (fails closed), naming the connection.

## Development

From `plugins/tools-elevenlabs` of a source checkout, install the package with its dev tools into the
repository's one environment, `.venv` at its root, and run the gates:

```bash
uv sync --locked --extra dev
uv run --no-sync pytest --cov --cov-report=term-missing
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync pyright
```

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
