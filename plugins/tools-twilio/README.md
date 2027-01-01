# tai42-tools-twilio

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

Twilio provisioning tools for the TAI ecosystem — manifest-loaded REST tools that
list a Twilio account's incoming phone numbers, read a number's inbound-message
webhook, and set a number's inbound-message webhook URL.

All Twilio traffic is direct REST through tai42-kit's curl client (no `twilio`
SDK); requests carry HTTP Basic auth (`AccountSid:AuthToken`). The package
registers its tools through the `tai42_app` handle from `tai42_contract.app` and
never imports the skeleton.

## The TAI ecosystem

TAI is an open-source runtime for MCP tools, agents, and workflows. A tool is a
callable the host loads from a plugin manifest; this package supplies the Twilio
number-provisioning tools. The ecosystem is open-ended, so this repo is these
tools' own full doc home, and the documentation site covers the platform-level
story:

- Tools and extensions concept: https://docs.tai42.ai/concepts/tools-and-extensions
- Build a tool (guide): https://docs.tai42.ai/guides/build-a-tool
- Plugin catalog: https://docs.tai42.ai/plugins

## Install

Requires **Python 3.13+**. Install from PyPI into the environment that runs the
server:

```bash
uv add tai42-tools-twilio
```

Or from source — clone this repo and add it as an editable dependency; the
`tai42-*` dependencies resolve in-tree from the workspace.

```bash
git clone https://github.com/tai42ai/tai42   # next to your app checkout
cd /path/to/your/app
uv add --editable ../tai42/plugins/tools-twilio
```

## Catalog

| Tool                        | Description                                                                                                                                                        |
| --------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `list_twilio_numbers`       | Lists the account's incoming phone numbers, following Twilio's paging to exhaustion, and returns each number's `sid`, `phone_number`, `sms_url`, and `sms_method`. |
| `get_twilio_number_webhook` | Reads one number's inbound-message webhook and returns its `sid`, `phone_number`, `sms_url`, and `sms_method`.                                                     |
| `set_twilio_number_webhook` | Sets a number's inbound-message webhook to an https URL and returns the updated `sid`, `phone_number`, and `sms_url`.                                              |

## The Twilio connection

The tools act as a Twilio account through the connector `twilio`, which the Twilio channel
plugin (`tai42-channel-twilio`) ships: install it before this plugin. Each call goes out
under the account SID and auth token of a connection the caller may use, their own or a
shared one. A caller with several names the one to act as by its id, in the call's
`connection` argument. A call with no connection to act as is refused before any request.

## Provisioning a number's inbound webhook

These tools configure the Twilio side of an inbound-message flow: they point a
number's "A message comes in" webhook at the platform's inbound endpoint so
Twilio POSTs each message there. `list_twilio_numbers` finds the number's sid,
`get_twilio_number_webhook` reads its current webhook, and
`set_twilio_number_webhook` writes a new one, called with:

```json
{ "phone_number_sid": "PN...", "sms_url": "https://app.example/api/channels/twilio/inbound" }
```

It returns:

```json
{
  "sid": "PN...",
  "phone_number": "+15551234567",
  "sms_url": "https://app.example/api/channels/twilio/inbound"
}
```

`set_twilio_number_webhook` requires an `https` URL and rejects an empty or
non-https value before any network call. Every Twilio non-2xx raises loudly with
its status and body — never remapped to success — and the Basic-auth header is
never echoed into the error.

## Configuration

The tools read the REST base and timeout the deployment's Twilio channel reads: one value
configures both.

| Setting         | Env var                               | Default                             | Purpose                                              |
| --------------- | ------------------------------------- | ----------------------------------- | ---------------------------------------------------- |
| API base        | `CHANNEL_TWILIO_API_BASE_URL`         | `https://api.twilio.com/2010-04-01` | Twilio REST origin (carries the API version prefix). |
| Request timeout | `CHANNEL_TWILIO_HTTP_TIMEOUT_SECONDS` | `30`                                | Per-request timeout.                                 |

The account SID and auth token are the connection's, never settings. A connection that
lacks either raises loudly (fails closed), naming the connection and never the value.

## Development

From `plugins/tools-twilio` of a source checkout, install the package with its dev tools into the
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
