# tai42-channel-telegram

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

A Telegram `Channel` plugin for the TAI ecosystem. It delivers an `ask`
question to a Telegram chat as a `sendMessage`, sent by a bot a person
connected — a
ForceReply for typed `text`/`select` answers, a tappable URL button opening the
interaction callback door for `confirm`/`external`, a `web_app` webview button
for `form` — and bridges the human's
typed reply back to the interactions store through its own verified webhook
route, one per bot. Outbound is plain HTTPS over a pooled `httpx` client; there is no
Telegram SDK dependency (the Bot API is flat JSON-over-HTTPS).

## The TAI ecosystem

TAI is an open-source runtime for MCP tools, agents, and workflows. A `Channel`
is a registered deliverer that pushes an interaction question to a human on a
specific medium and bridges the reply back into the interactions store — so
`ask` can reach a person out-of-band instead of only showing the question
in the Studio inbox. This package is one such channel (Telegram); siblings back
the same contract with Slack or Twilio SMS/WhatsApp. The ecosystem is
open-ended: any package can back the same contract, so this repo is this
channel's own full doc home, and the documentation site covers the
platform-level story:

- Interactions concept: https://docs.tai42.ai/concepts/interactions
- For channel authors (section of the interactions concept): https://docs.tai42.ai/concepts/interactions#for-channel-authors
- Plugin catalog: https://docs.tai42.ai/plugins

Its only tai-* dependencies are `tai42-contract` (the `Channel` protocol and the
`tai42_app` handle) and `tai42-kit[redis]` (the pooled HTTP and Redis clients, the
settings base and the machinery channels share). Beyond those it depends on `httpx`, `starlette`, and
`pydantic` / `pydantic-settings`.

## Install

Requires **Python 3.13+**. Install from PyPI into the environment that runs the
server:

```bash
uv add tai42-channel-telegram
```

Or from source — clone this repo and add it as an editable dependency; the
`tai42-*` dependencies resolve in-tree from the workspace.

```bash
git clone https://github.com/tai42ai/tai42   # next to your app checkout
cd /path/to/your/app
uv add --editable ../tai42/plugins/channel-telegram
```

## Discovery

The skeleton discovers this channel through the manifest's `channel_modules`
field — at app load it imports `tai42_channel_telegram.register`, which fires
the registrations as a side-effect: the `"telegram"` channel name on
`tai42_app.channels`, the public routes (a bot's inbound door, the sign-up page
and its status, the manager bot's door), the `telegram` connector's connection
steps, the startup check of the webhook secret, and the connection probe:

```yaml
channel_modules:
  - tai42_channel_telegram.register
```

A bare `import tai42_channel_telegram` (library use) does NOT register anything.

## Configuration

Settings are read from the `CHANNEL_TELEGRAM_` environment group (see
`TelegramSettings`). They describe the deployment, never a bot: a bot's token is
its connection's. No credential is a tool parameter or visible to the LLM:

| Env var                                   | Default                               | Purpose                                                                                                                                                                                                                                                                                                                                                            |
| ----------------------------------------- | ------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `CHANNEL_TELEGRAM_WEBHOOK_SECRET`         | required                              | The deployment's `setWebhook` secret_token, the same for every bot; verified on every inbound update. The plugin refuses to boot without it                                                                                                                                                                                                                        |
| `CHANNEL_TELEGRAM_MANAGER_BOT_TOKEN`      | —                                     | Token of the deployment's manager bot; set, the connector offers **Create a bot here**                                                                                                                                                                                                                                                                             |
| `CHANNEL_TELEGRAM_DEFAULT_CONNECTION`     | —                                     | Connection id of the bot that sends what goes out on no conversation route; unset, such a send is refused                                                                                                                                                                                                                                                          |
| `CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS`     | `[]`                                  | Whitelist of chats a caller may name in a send on no conversation route (numeric id — negative for groups — or `@username`), as a comma-separated string or a JSON list. A route's own sends and the answers to a question are not checked against it. A form cannot be drawn in a group or a channel — Telegram allows the `web_app` button in private chats only |
| `CHANNEL_TELEGRAM_DEFAULT_RECIPIENT`      | —                                     | The chat questions go to when the caller names no recipient (trusted; not checked against the allowlist); unset, such a send is refused                                                                                                                                                                                                                            |
| `CHANNEL_TELEGRAM_REDIS_URL`              | required (or `TAI_DEFAULT_REDIS_URL`) | Redis of the plugin's store: handled updates, pending questions, tappable options, sign-up tickets                                                                                                                                                                                                                                                                 |
| `CHANNEL_TELEGRAM_API_BASE_URL`           | `https://api.telegram.org`            | Bot API origin (stub servers/e2e only)                                                                                                                                                                                                                                                                                                                             |
| `CHANNEL_TELEGRAM_HTTP_TIMEOUT_SECONDS`   | `30`                                  | Budget per outbound HTTP call                                                                                                                                                                                                                                                                                                                                      |
| `CHANNEL_TELEGRAM_OPTION_TAP_TTL_SECONDS` | `86400`                               | How long a notification's tappable options stay resolvable; a bot's connection may set its own                                                                                                                                                                                                                                                                     |
| `CHANNEL_TELEGRAM_DEDUPE_TTL`             | `172800`                              | Handled-update and refused-media notice replay-guard window, seconds                                                                                                                                                                                                                                                                                               |

`TAI_PUBLIC_BASE_URL` (the deployment's own setting) is required for a bot to
connect: its setup builds the webhook address from it. A Redis connection is
required for every message, because the plugin claims each update in it before
handling it: with neither `CHANNEL_TELEGRAM_REDIS_URL` nor
`TAI_DEFAULT_REDIS_URL` set, a bot fails on every message.

Optional Redis connection tuning (see `TelegramCorrelationSettings`):

| Env var                                   | Default | Purpose                                                                                               |
| ----------------------------------------- | ------- | ----------------------------------------------------------------------------------------------------- |
| `CHANNEL_TELEGRAM_REDIS_MAX_CONNECTIONS`  | —       | Pool size cap                                                                                         |
| `CHANNEL_TELEGRAM_SOCKET_TIMEOUT`         | —       | Per-command socket timeout (seconds)                                                                  |
| `CHANNEL_TELEGRAM_SOCKET_CONNECT_TIMEOUT` | —       | Connect-phase timeout (seconds)                                                                       |
| `CHANNEL_TELEGRAM_RETRY_ON_TIMEOUT`       | `false` | Retry commands on timeout                                                                             |
| `CHANNEL_TELEGRAM_RETRY_ATTEMPTS`         | `0`     | Exponential-backoff retries on connection errors. A refused password is raised at once, never retried |

## How an answer travels

1. A tool calls `ask(question, channel="telegram", ...)`. The runtime
   persists the interaction, mints a public callback ticket, and calls this
   plugin's `deliver` with the question and its `callback_url`.
2. `deliver` resolves the sending bot and the recipient chat. With a
   `sender_identity`, which a conversation route's sends carry, the bot is the
   connection of that identity and the recipient is taken as given. Without
   one, the bot is `CHANNEL_TELEGRAM_DEFAULT_CONNECTION`'s and a caller-supplied
   recipient must be on `CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS` or the delivery
   is refused (fail closed, nothing sent). No recipient means
   `CHANNEL_TELEGRAM_DEFAULT_RECIPIENT`.
   The question goes out as one `sendMessage`, or, over Telegram's 4096
   characters, as several in order, the last carrying the question's controls
   and taking its reply. The Bot API has no idempotency key, so a failed call
   raises `ChannelDeliveryError` instead of retrying (a blind retry could
   double-send), and once one message of a send is out — a file ahead of the
   question, say — the error is never marked `retryable`.
   - **`text` / `select` (typed reply):** a `text` ask with no suggested
     replies carries `reply_markup: {force_reply: true}`; the sent `message_id →
callback_url` mapping is stored in a plugin-owned Redis key
     (`channel:telegram:corr:{bot_id}:{chat_id}:{message_id}`, TTL = the
     question's remaining budget — scoped by bot and chat because a Telegram
     `message_id` is unique only inside one bot's chat). The reply input's placeholder reads the caller's
     `wording.answer.reply_hint` when set, else **Reply to answer** (1-64
     characters — a longer hint is refused before the send). A `select` ask (and
     a `text` ask carrying suggested replies) renders its options as a native
     **inline keyboard**, one callback button per option — a tap resolves through
     the correlation ladder, and a typed reply to the same message still anchors
     the same correlation. The keyboard replaces the reply prompt, so a `text`
     ask carrying options draws no placeholder, and `wording.choice.label` (the
     list-opening button on channels with a native list) names no control here,
     on a `select` ask or on a `text` ask carrying options.
   - **`confirm` / `external` (tap):** the message carries a tappable URL
     button opening the callback door directly — no correlation state, no
     inbound involvement. The button's text reads the caller's
     `wording.answer.open` when set, else **Answer**. The affirmative control
     (`wording.answer.confirm`) is drawn by the callback confirm page, not by
     this channel.
   - **`form` (webview):** the message carries a `web_app` button opening the
     schema-rendered callback page as an in-chat webview; the page POSTs the
     answer straight to the callback door, so like the tap forms there is no
     correlation state and no inbound involvement. The button's text reads the
     caller's `wording.form.open` when set, else **Fill form**. Advertised by the
     `supports_form_delivery` capability flag. Telegram accepts a `web_app`
     button in a PRIVATE chat only, so a `form` question to a group or channel
     recipient fails the send where every other format succeeds; a session's
     question then goes out as a link to its question card. The form's
     `wording.form.cancel`/`back` label the webview's own chrome and its heading
     (`wording.form.title`) is the callback page's — this channel draws none of them.
   - **Deadline line (every format):** every question's text ends with a
     deadline line reading the caller's `wording.lines.deadline` when set, else
     **(Answer before `<deadline>`.)** — the `{deadline}` token is filled by a
     plain substitution with the date and clock time in the ask's `time_zone`
     (UTC when it names none).
     `wording.lines.answer_link` / `reply` / `options` name no control here
     (Telegram draws a url button, a force_reply or an inline keyboard, not those
     sentences) and are drawn nowhere.
3. The human replies in Telegram. Telegram POSTs the update to the bot's own
   public route `POST /api/channels/telegram/inbound/{bot_id}`, which
   `setWebhook` was given, with the shared `secret_token`, when the bot was
   connected.
4. The inbound door verifies `X-Telegram-Bot-Api-Secret-Token` against the
   configured secret — constant-time over sha256 digests of both sides, and
   FAIL CLOSED: an unset or empty secret answers 500, never "skip
   verification". The body is read through a streaming bounded reader (413 the
   moment it crosses 1 MiB). The bot's connection is read by the id in the path
   and the update is claimed. A reply is matched on
   `message.reply_to_message.message_id` in the chat the question was sent to,
   whoever in that chat wrote it and whether or not the chat is on the
   allowlist. The platform claims the reply's text in-process as the question's
   answer, validated against the question's stored `answer_format`, and records
   it.
5. The blocked `ask` call returns the recorded answer.

When a question ends elsewhere — answered in the Studio inbox, or withdrawn — the
plugin's `settle` drops what it kept for it: the correlation, the option records
and the anchor (`channel:telegram:ask:{interaction_id}`). A later reply or tap on
that message enters the conversation as the person's message.

The parked correlation record also carries the ask's `on_mismatch` policy, read by the
shared answer ladder when a reply lands off-format: under the `retry` policy the human is
told what's expected in the platform's reply `answer_rejected` (`answer_rejected_final`
when a refusal also closes the question); under the `bridge` policy the reply is bridged as
a fresh turn and no notice is sent.

The channel words no refusal or notice of its own. Each is a reply of the platform with a
code, and the conversation route's `reply_texts` sets its text per code and language;
`tai conversations reply-codes --door channel:telegram` lists the codes.

Telegram redelivers an update until it gets a 2xx, so the inbound status code
is the retry contract:

| Condition                                                                                                  | Response                                                                                                                                            |
| ---------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| Configured secret unset/empty                                                                              | 500 (fail closed, logged)                                                                                                                           |
| Header missing or mismatched                                                                               | 401 (one constant deny body)                                                                                                                        |
| Body over the cap / not a JSON object                                                                      | 413 / 400                                                                                                                                           |
| No served connection for the bot in the path                                                               | 200 "ignored", nothing written (reason logged)                                                                                                      |
| No integer `update_id`, or a message or reaction with no integer `message_id`                              | 400                                                                                                                                                 |
| Update id already handled for this bot                                                                     | 200 "ignored", nothing handled again                                                                                                                |
| Update id still being handled by an earlier delivery                                                       | 503, so Telegram repeats it once that delivery has finished                                                                                         |
| Update out of scope (no message and no reaction, or no conversation route for it)                          | 200 "ignored" (reason logged)                                                                                                                       |
| Reaction: emoji put on or taken off a message                                                              | 200 "accepted", one `reaction` event per emoji; one over the hourly limit is lost (a warning in the log), the other emoji of the update still go in |
| Reaction in a chat with no conversation route or no thread                                                 | 200 "ignored" (a warning in the log)                                                                                                                |
| Any other failure while a reaction is handed over                                                          | exception → 500; Telegram's redelivery hands every emoji of the update over again, and one already taken in starts no second turn                   |
| Message whose text is blank                                                                                | 200 "ignored", one "could not be read" notice and an `unreadable` event (kind `text`); a pending question stays open                                |
| Content the channel has no reader for (a poll, a venue, any content member it does not read)               | 200 "ignored", one "not supported" notice and an `unsupported_type` event                                                                           |
| Service message the channel lists (a chat event of the Bot API `Message` object, such as a member joining) | 200 "ignored", no reply                                                                                                                             |
| Service event the channel does not list                                                                    | 200 "ignored", one "not supported" notice and an `unsupported_type` event (kind `other`)                                                            |
| Message that answers no pending question (not a reply, or a reply with no pending correlation)             | bridged as a new turn                                                                                                                               |
| Tap on a keyboard button whose token no live option holds                                                  | bridged as a new turn carrying the tapped button's text, as a reply to the keyboard's message, with no entry parameters                             |
| Such a tap whose button text cannot be read off the update                                                 | 200 "ignored", one "no longer available" notice and a `choice_unavailable` event (kind `callback_query`)                                            |
| Answer recorded                                                                                            | 200 "forwarded", mapping cleared                                                                                                                    |
| Question takes no answer any more (answered elsewhere, withdrawn, expired, closed)                         | 200 "accepted", mapping cleared, the reply bridged as a new turn                                                                                    |
| Answer refused, the question still open                                                                    | 200 "rejected", mapping KEPT — the human can reply again; under the `bridge` policy 200 "accepted", mapping KEPT, the reply bridged                 |
| Answer refused and the question closed by it                                                               | 200 "accepted", mapping cleared, the human told, the reply bridged                                                                                  |
| The question's submit check failed, or a store fault                                                       | exception → 500, Telegram's redelivery is the recovery                                                                                              |

## Notification vocabulary → Bot API

`notify_user` (and the conversation delivery machine) may hand this channel a rich
`ChannelNotification`. Each shape maps onto a native Bot API affordance; the channel
advertises the matching capability flags (`supports_media_notifications`,
`supports_location_notifications`, `supports_interactive_notifications`,
`supports_form_delivery`, `supports_message_reactions`) and honestly declines the rest.

| Shape                                              | Bot API mapping                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| -------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `message` (+ `link` media)                         | `sendMessage` (each `link` item appended as a labelled text line)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `media` — `image` / `document` / `video` / `audio` | one `sendPhoto` / `sendDocument` / `sendVideo` / `sendAudio` per item, the item's `caption` carried along. Every file is **uploaded** (`multipart/form-data`), so a document of any type arrives, under the item's `filename`; without one, a file from the web takes the last part of its url, and a file the platform holds is named by its kind and type (`document.pdf`). The bytes come from the platform's store for a file it holds, else from the item's `https` url, up to the platform's cap for the kind (`MEDIA_INGEST_MAX_*_BYTES`); a file that cannot be read, or is over the cap, fails the send. A `data:` image is refused before anything is sent |
| `options` — `ReplyOption`                          | one inline-keyboard **callback button** per option; a tap submits the option's text                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `options` — `LinkOption`                           | a native inline **url button**; a tap opens the url, no message is submitted                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `sections`                                         | Telegram has **no native sectioned list**: the rows across every section render as callback buttons grouped in section order, and each **section title renders as a text header line** above the keyboard (a clean, documented degradation)                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `header` (media)                                   | the standard composition — the media is sent **with the body as its caption** and the keyboard attached (`sendPhoto`/`sendDocument`/`sendVideo`/`sendAudio` carrying `reply_markup`) when the body fits Telegram's 1024-UTF-16-unit caption cap (emoji count double); a longer body degrades to a separate media message followed by the text-plus-keyboard message                                                                                                                                                                                                                                                                                                  |
| `footer`                                           | a trailing **muted italic line** under the body (`parse_mode=HTML` is set only when a footer is present, so a plain interactive send is byte-for-byte unchanged)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `location`                                         | `sendVenue` when the location carries **both** a name and an address (Telegram's venue send requires both); with only one of them, a `sendLocation` pin followed by one `sendMessage` whose text is that label; with neither, the bare `sendLocation` pin                                                                                                                                                                                                                                                                                                                                                                                                            |
| `template`                                         | **not supported** — Telegram has no vendor-template concept, so `supports_template_notifications` is absent and `notify_user` refuses a template send up front                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `schema` (ask-less form notification)              | **not supported** — an ask-less form has no callback sink for an in-chat webview to POST to, so `supports_form_notifications` is absent and `notify_user` refuses it up front                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |

### Callback-data id strategy

A reply-option button's `callback_data` is the option's **author-set `id` sent verbatim**
when it is set and fits Telegram's 64-byte cap (so the tap echoes it back on the wire),
otherwise a **channel-minted token** — the option's index, or a short deterministic hash
only when that index would collide with an author-set id on another button in the same
keyboard. Either token is resolved back to the exact option through the per-anchor side
record (`channel:telegram:opts:{bot_id}:{chat_id}:{message_id}`), which **also** keeps the author-set
id and any row description independently of the wire token — so a bridged tap can surface
them as params (below) even when the id was too long to ride the wire.

## Inbound entry parameters

When a tapped option is **bridged** into the conversation as a fresh turn (a tap that
answers no pending ask — on a `notify` option, say),
the channel forwards opaque **entry parameters** alongside the turn text. They ride verbatim
to a `tool` target's payload under its own `params` key; the platform attaches **no meaning
and no trust**. This is the channel's public inbound contract:

| `params` key        | Set when                                                               | Value                        |
| ------------------- | ---------------------------------------------------------------------- | ---------------------------- |
| `reply_id`          | A reply option / list row carrying an **author-set id** is tapped      | that author-set id, verbatim |
| `reply_description` | The tapped **sectioned-list row** carried a secondary description line | that description             |

A tap that **answers** a pending ask hands the platform the option's text as the answer,
with the same params beside it (the tap's token is already consumed to select the option). Values are transport-bounded (per the platform's
entry-param limits); an over-cap value is dropped (never truncated), and if the aggregate
still overflows the whole set is dropped and the turn bridges without it — a participant message
is never lost to a params bound. An option with no author-set id (a `select`/suggested-reply
ask, a plain notify option) carries no params, and neither does a tap whose token no live
option holds: it bridges the tapped button's text alone.

When a tap or a media reply **answers** a pending ask, the asker receives these entries as
the answer's `params`, beside the unchanged answer.

### Replies

A message sent as a reply carries `reply_to_message.message_id`; the channel passes it to
`conversations.accept` (and on the ladder's `InboundBridge` when the reply answers an ask) as
`reply_to_medium_message_id`, and the platform resolves it into the turn's — or the
asker's — typed `reply_to` (`{message_id, status, text}`). An inline-keyboard tap is a reply
to the message holding the keyboard. A forum-topic message whose `reply_to_message` is the
topic's own first message (`message_id == message_thread_id`) is not a reply, and
`external_reply` (a message of another chat) is not read.

### Reactions

The update `message_reaction` holds a person's whole lists of emoji on a message before and
after a change. The channel hands each emoji that changed to `conversations.accept_reaction`,
with the `event_id` `<update_id>:<emoji>:added` or `:removed`. A custom emoji is its id; a paid
reaction has no emoji (`null`), and `paid` stands in its `event_id`. The participant is the
`user`'s id, else the `actor_chat`'s. A reaction answers no pending question.

`react_to_message` puts one emoji on a participant's message with `setMessageReaction`. An emoji
Telegram refuses raises `ChannelInputError` with Telegram's own words, any other failure
`ChannelDeliveryError`.

## Setup

1. Generate a webhook secret (1-256 chars of `[A-Za-z0-9_-]`) for
   `CHANNEL_TELEGRAM_WEBHOOK_SECRET`, and give the plugin a Redis
   (`CHANNEL_TELEGRAM_REDIS_URL` or `TAI_DEFAULT_REDIS_URL`).
2. Set `TAI_PUBLIC_BASE_URL` (the deployment's own setting) to the deployment's public origin.
   Telegram only delivers webhooks over **HTTPS** (TLS ≥ 1.2) to ports
   **443, 80, 88, or 8443**.
3. Connect a bot, on the Connectors screen or with `tai connections connect telegram`:
   - **Enter the values yourself** (`--way paste`): create a bot with
     [@BotFather](https://t.me/BotFather) (`/newbot`) and paste its token.
   - **Create a bot here** (`--way signup`): offered where the deployment runs a manager
     bot. For that, create one bot with BotFather and put its token in
     `CHANNEL_TELEGRAM_MANAGER_BOT_TOKEN`; the plugin turns on its permission to manage
     bots and sets its webhook itself. A person then creates their own bot in the manager
     bot's chat, and it connects by itself.

   Connecting points the bot's webhook at
   `{TAI_PUBLIC_BASE_URL}/api/channels/telegram/inbound/<bot id>` and asks for the updates
   `message`, `callback_query` and `message_reaction`. A reconnect sets it again, which each
   bot needs after a change of the public address or the secret, and to receive reactions
   where its webhook does not ask for `message_reaction`.

4. To answer messages, create a route that names the connection:
   `tai conversations create <name> --door channel:telegram --connection <connection id> …`.
   One bot answers through one route.
5. To send outside any conversation, put a connection id (`tai connections list`) in
   `CHANNEL_TELEGRAM_DEFAULT_CONNECTION`, the fallback chat in
   `CHANNEL_TELEGRAM_DEFAULT_RECIPIENT`, and any chats callers may address per ask in
   `CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS` (numeric chat ids, negative for groups, or
   `@username`).

Every `CHANNELS_PROBE_INTERVAL_SECONDS` (default `300`) the plugin asks Telegram
(`getMe`) whether each connected bot's token still stands. A refused one puts the
connection in the `error` state and its owner is told; a reconnect is the way back.

A disconnect removes the bot's webhook and the connection. The Bot API revokes no bot's
own token, so the token stays live at Telegram: the bot stays its owner's and can be
connected again with it.

## Bot tokens stay out of logs

The Bot API carries a bot's token in every request path (`/bot<id>:<secret>/…`), and
`httpx` logs each request line at INFO. Loading the channel registers a token mask
with the kit's transport-log redaction (`tai42_kit.logging.register_transport_redaction`),
so every `httpx`/`httpcore` record shows `/bot<redacted>/…` before any handler
formats it.

## Development

From `plugins/channel-telegram` of a source checkout, install the package with its dev tools into the
repository's one environment, `.venv` at its root, and run the gates:

```bash
uv sync --locked
uv run --no-sync pytest -m "not integration" --cov --cov-report=term-missing
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync pyright
```

The offline suite is fully self-contained (fake transport, in-memory Redis).
The live suite (`uv run pytest -m integration`) sends real messages through the
Bot API as the bot of `TELEGRAM_LIVE_BOT_TOKEN`, to the chat in
`CHANNEL_TELEGRAM_DEFAULT_RECIPIENT`, both read from the ambient environment; with
either unset, a test fails naming it. It never calls `setWebhook`.

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
