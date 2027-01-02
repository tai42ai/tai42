# tai42-tools-whatsapp

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

WhatsApp provisioning tools for the TAI ecosystem — manifest-loaded Meta Graph
tools that register a message template, list the business account's message
templates, delete a template by name, and subscribe the app to a WhatsApp
Business Account's webhooks.

All Graph traffic is direct REST through tai42-kit's curl client (no vendor
SDK), as the WhatsApp number the call acts with; the Graph host and pinned API version ride the settings below. The package
registers its tools through the `tai42_app` handle from `tai42_contract.app` and
never imports the skeleton.

## The TAI ecosystem

TAI is an open-source runtime for MCP tools, agents, and workflows. A tool is a
callable the host loads from a plugin manifest; this package supplies the
WhatsApp provisioning tools. The ecosystem is open-ended, so this repo is these
tools' own full doc home, and the documentation site covers the platform-level
story:

- Tools and extensions concept: https://docs.tai42.ai/concepts/tools-and-extensions
- Build a tool (guide): https://docs.tai42.ai/guides/build-a-tool
- Plugin catalog: https://docs.tai42.ai/plugins

## Install

Requires **Python 3.13+**. Install from PyPI into the environment that runs the
server:

```bash
uv add tai42-tools-whatsapp
```

Or from source — clone this repo and add it as an editable dependency; the
`tai42-*` dependencies resolve in-tree from the workspace.

```bash
git clone https://github.com/tai42ai/tai42   # next to your app checkout
cd /path/to/your/app
uv add --editable ../tai42/plugins/tools-whatsapp
```

The tools use the connector `whatsapp`, which the plugin `tai42/channel-whatsapp`
ships: installing this plugin from the marketplace is refused where no installed
plugin ships it.

## Catalog

| Tool                         | Description                                                                                            |
| ---------------------------- | ------------------------------------------------------------------------------------------------------ |
| `register_whatsapp_template` | Registers a message template on the account and returns Graph's id and review status.                  |
| `list_whatsapp_templates`    | Lists every message template on the account, following Graph's paging cursors to exhaustion.           |
| `delete_whatsapp_template`   | Deletes a message template by name (percent-encoded into the query) and returns Graph's response.      |
| `subscribe_whatsapp_app`     | Subscribes the app to the account's webhooks, optionally overriding the callback URI and verify token. |

## The connection the tools act with

Each tool call acts with one connection of the connector `whatsapp`: a WhatsApp
number, connected once for the channel and these tools alike. The call goes out
under that connection's access token, to the WhatsApp Business Account the number
belongs to. It is a connection of the caller's own or one shared with everyone;
a caller who can use several names one by its id in the tool's `connection`
argument, and a call with none it can act with is refused before any request.

## Registering templates

`register_whatsapp_template` takes `name`, `language`, `category`, and a
Graph-shaped `components` list (all required and non-empty). `components` is
passed through unchanged — Graph validates its shape and rejects a malformed one
with its own error, which propagates. The tool returns Graph's response (the new
template's id and review status).

`list_whatsapp_templates` returns the concatenated `data` across every page,
following Graph's `paging.next` cursor until Graph stops sending one, so a long
template catalog is never silently truncated. `delete_whatsapp_template` takes a
single `name`, percent-encoded into the delete query.

## Subscribing webhooks

`subscribe_whatsapp_app` subscribes the app to the account's webhooks. With both
`callback_uri` and `verify_token` supplied it overrides the app's configured
webhook with Meta's `override_callback_uri` + `verify_token` pair; with neither
it subscribes to the app's configured webhook. Supplying exactly one of the two
raises.

## Configuration

| Setting         | Env var                                 | Default                            | Purpose                                 |
| --------------- | --------------------------------------- | ---------------------------------- | --------------------------------------- |
| API base        | `CHANNEL_WHATSAPP_API_BASE_URL`         | `https://graph.facebook.com/v23.0` | Graph API origin with a pinned version. |
| Request timeout | `CHANNEL_WHATSAPP_HTTP_TIMEOUT_SECONDS` | `30`                               | Per-request HTTP timeout.               |

Both are shared with the WhatsApp channel's settings. The access token and the
business account are the connection's, never a setting; the token never appears in
a log or a raised error. Every non-2xx from Graph raises with Graph's status and
body — never a silent default.

## Development

From `plugins/tools-whatsapp` of a source checkout, install the package with its dev tools into the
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
