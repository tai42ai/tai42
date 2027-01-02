# tai42-channel-twilio

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

A Twilio SMS/WhatsApp **channel** plugin for the TAI ecosystem. It delivers an
`ask` question to a human's phone through the Twilio Messages API and
bridges the human's reply back into the interactions store — so an agent can
reach a person out-of-band instead of only showing the question in the Studio
inbox. It implements the `tai42_contract.channels.Channel` protocol and registers
under the name `"twilio"`.

## The TAI ecosystem

TAI is an open-source runtime for MCP tools, agents, and workflows. A `Channel`
is "how a question reaches a human" — a pluggable deliverer the runtime resolves
by name when `ask` is called with `channel=...`. This package is one such
deliverer (Twilio SMS/WhatsApp); siblings back the same contract with Telegram
or Slack. The ecosystem is open-ended: any package can back the same contract,
so this repo is this plugin's own full doc home, and the documentation site
covers the platform-level story:

- Interactions concept: https://docs.tai42.ai/concepts/interactions
- For channel authors (section of the interactions concept): https://docs.tai42.ai/concepts/interactions#for-channel-authors
- Plugin catalog: https://docs.tai42.ai/plugins

Its only tai-* dependencies are `tai42-contract` (the `Channel` protocol,
`ChannelDelivery`, `ChannelDeliveryError`, and the `tai42_app` handle) and
`tai42-kit[redis]` (`HttpxClient`, `RedisClient`, `TaiBaseSettings`, and the
settings cache). Beyond those it depends on `httpx`, `starlette`, and
`pydantic` / `pydantic-settings`. There is **no Twilio SDK**: the send is one Basic-auth form POST over
`httpx`, and webhook signature validation is ~30 lines of stdlib
`hmac`/`hashlib`/`base64`.

## Install

Requires **Python 3.13+**. Install from PyPI into the environment that runs the
server:

```bash
uv add tai42-channel-twilio
```

Or from source — clone this repo and add it as an editable dependency; the
`tai42-*` dependencies resolve in-tree from the workspace.

```bash
git clone https://github.com/tai42ai/tai42   # next to your app checkout
cd /path/to/your/app
uv add --editable ../tai42/plugins/channel-twilio
```

## Discovery

The runtime discovers this plugin through the manifest's `channel_modules` key:

```yaml
channel_modules: ['tai42_channel_twilio.register']
```

At app load the runtime imports `register.py`, which fires the registrations as
its import side-effect: the `"twilio"` channel on `tai42_app.channels`, the steps and
the probe of its connector, and — via the `inbound` import — the two unauthenticated
webhook routes on `tai42_app.http`. A bare `import tai42_channel_twilio` registers
**nothing** — the package is library-safe; only the register module carries the
side-effect.

## Configuration

A Twilio number is a **connection** of the `twilio` connector: its account SID, auth
token and number are the connection's, so one deployment serves as many numbers as its
people connect. The settings describe the deployment, never a number. They are read from
the `CHANNEL_TWILIO_` environment group (see `TwilioSettings` / `TwilioRedisSettings`):

| Env var                                  | Required                                 | Meaning                                                                                                                   |
| ---------------------------------------- | ---------------------------------------- | ------------------------------------------------------------------------------------------------------------------------- |
| `CHANNEL_TWILIO_DEFAULT_CONNECTION`      | for sends on no conversation route       | Id of the connection such a send goes out from, as `tai connections list` prints it                                       |
| `CHANNEL_TWILIO_DEFAULT_RECIPIENT`       | for recipient-less asks                  | Destination number used when the caller requests no recipient (E.164, or `whatsapp:+...`)                                 |
| `CHANNEL_TWILIO_ALLOWED_RECIPIENTS`      | for caller-requested recipients          | Whitelist a caller-requested recipient must be on — comma-separated or a JSON list; an unlisted request is refused loudly |
| `CHANNEL_TWILIO_REDIS_URL`               | yes                                      | Correlation and reply-window store (plugin-owned Redis)                                                                   |
| `CHANNEL_TWILIO_REDIS_MAX_CONNECTIONS` … | no                                       | The rest of the kit `RedisConnectionSettings` fields, same names under this prefix                                        |
| `CHANNEL_TWILIO_API_BASE_URL`            | no (`https://api.twilio.com/2010-04-01`) | Origin of the Twilio REST API; change it only to point at a test stand-in                                                 |
| `CHANNEL_TWILIO_HTTP_TIMEOUT_SECONDS`    | no (30.0)                                | Longest one call to Twilio may take, seconds                                                                              |
| `CHANNEL_TWILIO_DEDUPE_TTL`              | no (172800)                              | Seen-MessageSid replay-guard window, seconds                                                                              |

Every send also needs the deployment's public address, `TAI_PUBLIC_BASE_URL`: the
message names its delivery-status address under it. Without it a send is refused before
anything goes out.

Recipient policy is operator-owned: a caller may request a recipient per ask,
but it is sent to only if it is on `CHANNEL_TWILIO_ALLOWED_RECIPIENTS` (fail
closed — an unlisted recipient raises, nothing is sent); with no requested
recipient the ask goes to `CHANNEL_TWILIO_DEFAULT_RECIPIENT`, which is trusted
without an allowlist check.

## Connect a number

Connect **twilio** on the Connectors screen, or from the CLI:

```bash
tai connections connect twilio --way paste \
  --field account_sid=AC... --field-file auth_token=token.txt \
  --field from_number=+15550001111
```

`from_number` is the number people text; a WhatsApp sender is written
`whatsapp:+15550001111`. Spaces, hyphens, dots and parentheses in it are dropped; a
number without its `+` and country code is refused, a short code is taken as it is. A
number connects once per deployment. Twilio is not asked at the connect: a wrong SID or
token shows at the first send or at the next probe (§ A refused credential).

A conversation route answers from the number of the connection it names, and a number
answers through one route:

```bash
tai conversations create chat-line \
  --door channel:twilio --connection <connection id> \
  --target-name chat --runs-as chat-bot
```

Two steps happen **out-of-band** (the plugin never changes a Twilio account's
configuration):

1. Point each number's _"A message comes in"_ webhook at
   `{public base URL}/api/channels/twilio/inbound`, HTTP POST (Twilio console
   or REST API). Configure the inbound webhook URL with `#rp=5xx` (and `#rc=` of
   at least 1) so a message refused while the server reloads is delivered again.
   The same override covers a redelivery that arrives while the first delivery of
   its `MessageSid` is still being handled: it is answered `503` and retried once
   that delivery has finished; a `MessageSid` already handled is acknowledged.
2. Deploy behind a TLS-terminating proxy you control that sets
   `X-Forwarded-Proto` / `X-Forwarded-Host` — the webhook signature is
   validated against the public URL reconstructed from those headers, so it
   always tracks what Twilio actually called.

The **delivery-status address** needs no step: every message names its own as its
`StatusCallback`, `{public base URL}/api/channels/twilio/status/<number>` with the number
URL-encoded, so a late failure is recorded on every number, SMS and WhatsApp alike.

### A refused credential

When Twilio refuses a connection's credential (its error `20003`: a wrong or rotated
token, a suspended or closed account), the connection goes to the `error` state with
Twilio's text and its owner gets a notice. It is found at a send, or by the probe: every
`CHANNELS_PROBE_INTERVAL_SECONDS` (default `300`) the deployment reads each connected
number's account at Twilio. A rate limit, an outage or a refused recipient says nothing
of the credential and changes nothing. **Reconnect** with the current token is the way
back.

A disconnect revokes nothing at Twilio: the auth token is the whole account's and stays
live until its holder rotates it there. The number's inbound webhook also stays set at
Twilio until it is removed there.

## How a human answers

A `text` or `select` question arrives as a normal SMS (a select ask lists its
options numbered). The human **just replies** — no code to quote, no prefix.
Correlation is fully out-of-band: the next text from that person to the number that
asked is the answer of the pair's pending question, so one question can be pending per
number pair at a time; a second concurrent one is rejected loudly. A reply that carries
media is never an answer: it bridges as one turn per media item and the question stays
pending.

A `confirm` or `external` question arrives as a tappable link and is answered
in the browser via the callback door — no SMS reply is expected or matched, and
it never consumes the number pair.

### Replies

On WhatsApp-over-Twilio, a reply to a message from the last 7 days carries
`OriginalRepliedMessageSid`; the channel passes it to `conversations.accept` (and on the
ladder's `InboundBridge` when the reply answers an ask) as `reply_to_medium_message_id`, and
the platform resolves it into the turn's — or the asker's — typed `reply_to`
(`{message_id, status, text}`). An SMS carries no reply field, so it quotes nothing.

## Media and the message vocabulary (the medium's honest ceiling)

Both `deliver` (questions) and `notify` (fire-and-forget) support **display
media**, degraded honestly per kind to this text-first medium — so this channel
advertises `supports_media_notifications`:

| Media kind                  | Rendering                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `image` / `video` / `audio` | A Twilio `MediaUrl` attachment (a public `https` url Twilio fetches). To an SMS number every item rides the first message, beside its words, and the carrier applies its own per-type fallback. To a `whatsapp:` number each item is a message of its own with no words, since WhatsApp carries one media object per message and drops the words sent beside a video or an audio; the items go first, in order, then the words. An inline `data:` image is refused with `ChannelInputError` — Twilio fetches a url, not inline bytes. The item's caption is alt-text a `MediaUrl` cannot carry, so it is dropped rather than leaked into the body. |
| `document`                  | A `filename: url` body line (its suggested download name — which a `MediaUrl` cannot carry — followed by the link; `caption` then bare `url` are the fallbacks). MMS document rendering is carrier-unreliable, so a named tappable link is the honest degradation.                                                                                                                                                                                                                                                                                                                                                                                 |
| `link`                      | A `caption: url` body line, or the bare `url` when no caption rides (SMS has no rich link cards; the human taps through).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |

A **content-only** notify (blank message) sends its media alone: an image/video/audio-only
send goes out as a **body-less MMS** (the `Body` field is omitted, only the `MediaUrl`
rides — Twilio accepts that when media is present); a document/link-only send renders that
labelled line **as** the body.

**Refusals and notices.** The channel words none of its own. Each is a reply of the platform with
a code, and the conversation route's `reply_texts` sets its text per code and language;
`tai conversations reply-codes --door channel:twilio` lists the codes.

**Long text.** Twilio takes at most 1600 characters in one message. A longer notice or
question goes out in several, in order, broken at a line end or a space; the media of an
SMS rides the first. Between two messages of one send the channel waits for the first one's
delivery receipt, at most `CONVERSATIONS_DELIVERY_RECEIPT_WAIT_SECONDS`; a failed one stops the
rest and fails the send.

### What does NOT reach this channel (honest reachability)

The new message vocabulary adds tappable options, sectioned option lists, shared
locations, pre-approved templates, fillable forms, and interactive header/footer
enhancements. **SMS/MMS supports none of them natively** — no tappable buttons, no map
pin, no template component model, no form. A reaction, an emoji put on a message, has no
place in Twilio's messaging API either. So this channel advertises **only**
`supports_media_notifications` and declares none of
`supports_interactive_notifications` / `supports_location_notifications` /
`supports_template_notifications` / `supports_form_notifications` /
`supports_form_delivery` / `supports_message_reactions`. The platform's central capability
guard (`notify_user`, the conversations delivery executor and the message-reaction
operation) reads these flags and **refuses** a message carrying an unsupported shape, or a
reaction, _before it ever reaches this channel_ — rather than letting the channel fake an
affordance or silently drop the content:

| Shape                                                        | Reaches this channel? | Why                                                                     |
| ------------------------------------------------------------ | --------------------- | ----------------------------------------------------------------------- |
| `media` (image/video/audio/document/link)                    | **yes**               | `supports_media_notifications = True`; rendered as above                |
| `options` (flat `ReplyOption`/`LinkOption`)                  | no                    | needs `supports_interactive_notifications` — refused upstream           |
| `sections` (titled `ReplyOption` groups)                     | no                    | needs `supports_interactive_notifications` — refused upstream           |
| `header` / `footer`                                          | no                    | ride an interactive surface (options/sections), so refused transitively |
| `location`                                                   | no                    | needs `supports_location_notifications` — refused upstream              |
| `template` (`ChannelTemplate`)                               | no                    | needs `supports_template_notifications` — refused upstream (see below)  |
| `schema` (ask-less form)                                     | no                    | needs `supports_form_notifications` — refused upstream                  |
| `form` delivery (an `ask` form)                              | no                    | needs `supports_form_delivery` — refused upstream                       |
| message reaction (an emoji put on the participant's message) | no                    | needs `supports_message_reactions` — refused upstream                   |

**Templates.** This channel does not use Twilio's Content API / `ContentSid` template
sends today — every outbound is a freeform `Body` (plus any `MediaUrl`). It therefore does
not advertise `supports_template_notifications`, so a `ChannelTemplate` is refused before it
reaches here, keeping that behaviour coherent (approved-template sends over a `whatsapp:`
number are the dedicated `channel-whatsapp` plugin's job).

A `select` **ask** (the `deliver` path, whose `options` are a plain `list[str]`, not the
notify vocabulary) still renders its options as numbered body lines, and the human answers
by **typing** one option — the typed reply is taken verbatim as the question's answer and
checked against the option set. That typed-reply mapping is a
real answer path and the medium's honest ceiling for choice input; there is no button-tap
or reply-by-number machinery. Because an inbound SMS matches purely by its **text**, an
author-set option **id** can never round-trip over this channel — it is dropped, never
echoed back on the reply.

## Security

- Each number's requests authenticate with its own connection's auth token, via
  `X-Twilio-Signature`: `base64(HMAC-SHA1(auth_token, public_url + sorted form pairs))`,
  validated **fail-closed** with a constant-time compare. Before it only the number is
  used, to find the connection: a message's `To`, or the path of a delivery status. A bad
  signature, and a number with no served connection, are answered `401`.
- Twilio's signature scheme carries no timestamp, so a captured request
  validates forever; the `MessageSid` dedupe window (48h default) plus HTTPS
  are the replay guards.
- The auth token is a `SecretStr` — it never surfaces in a repr, log line, or
  traceback; the plaintext is read only at the Basic-auth and HMAC seams.
- The unauthenticated route bounds its body read (1 MiB → 413) before any
  signature work.

## v1 limits

| Limit                                                                         | Consequence                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                | Future                                          |
| ----------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------- |
| Recipients fixed by operator env (`_ALLOWED_RECIPIENTS`/`_DEFAULT_RECIPIENT`) | A question can only reach a whitelisted or default number — no dynamic/unlisted destinations                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               | Directory-backed recipient resolution           |
| One pending question per number pair                                          | A second concurrent `ask` over this channel fails loudly with `PendingReplyExistsError` while the first is unanswered/unexpired. The pair is released at once when the first question ends anywhere but in the SMS thread (answered elsewhere, expired, or withdrawn by a cancel, a route's `cancel_expr`, or an erase of its thread, route or person); nothing is sent to the human                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | Number pool via Messaging Service sticky sender |
| SMS-first; WhatsApp freeform only                                             | With `whatsapp:` numbers, a question outside the human's 24h session window is rejected by Twilio (error 63016) as a loud delivery failure. The channel reports that window on every turn of a tool-targeted route as `turn.reply_window` (`open` for 24 hours from each inbound's first receipt, else `closed`; `none` on an SMS pair), read once per tool turn, so 63016 stays the final check                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | Approved-template (`ContentSid`) sends          |
| Single send attempt                                                           | A transient Twilio outage fails the ask instead of retrying (no idempotency key exists → a blind retry risks double-texting)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               | App-side dedupe + retry                         |
| Send delivery receipts never re-send                                          | The Twilio StatusCallback closes the loop on both legs: a send a conversation record owns (a **bridge** outbound, or a send recorded on a conversation route) has each message's `delivered`/`read`/`failed`/`undelivered` kept on that record (one late failure ends it `failed`, not just the ask's timeout; it is `delivered` once every message it sent is reported `delivered` or `read`), and a **`notify_user` send** made outside any conversation route has its receipt resolved through the send-outcome index and posted as a `delivery_receipt` event on the originating trace (`ERROR` on failure). Every receipt also releases the platform's hold on the next send to the same participant (the channel declares `confirms_delivery_by_receipt`): a later message waits for the previous one's `delivered`/`read`, at most `CONVERSATIONS_DELIVERY_RECEIPT_WAIT_SECONDS`. The trace event never re-sends or fails the run, and correlates only when a trace was ambient at the send and the interactions store is configured; a status neither leg owns is acked and logged | —                                               |
| No timestamp in Twilio's signature scheme                                     | Replay of a captured request validates forever for that URL+body; MessageSid dedupe (48h default window) + HTTPS are the guards                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | — (Twilio protocol property)                    |

## Development

From `plugins/channel-twilio` of a source checkout, install the package with its dev tools into the
repository's one environment, `.venv` at its root, and run the gates:

```bash
uv sync --locked
uv run --no-sync pytest -m "not integration" --cov --cov-report=term-missing
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync pyright
```

The live integration suite (`pytest -m integration`) sends real messages via the
Twilio API. It reads its account from environment variables of its own, which the plugin
itself does not read: `CHANNEL_TWILIO_ACCOUNT_SID`, `CHANNEL_TWILIO_AUTH_TOKEN` and
`CHANNEL_TWILIO_FROM` (the sending number), and sends to
`CHANNEL_TWILIO_DEFAULT_RECIPIENT`; without one of them a test fails naming it.

## License

Apache-2.0. See `LICENSE` and `NOTICE`.

## Correlation surface

Inbound answers resolve through the platform's shared inbound-answer ladder: the plugin
exposes its correlation store over the contract's `CorrelationStore` port (reserve /
peek / release) plus a transport ack, and the platform decides whether a message answers
the pending question, asks for another answer, or enters the conversation.
