# tai42-channel-slack

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

A Slack `channel` plugin for the TAI ecosystem. `ask(..., channel="slack")`
posts the question to a Slack conversation via `chat.postMessage`, as the bot of
a workspace a person connected; the human replies **in the message's thread**;
the Slack Events API delivers the reply to this plugin's inbound door, which
verifies the request signature and hands the typed answer to the platform
in-process — so a tool blocked on a question resumes with a real human answer,
out-of-band.

## The TAI ecosystem

TAI is an open-source runtime for MCP tools, agents, and workflows. A `channel`
is a registered deliverer that pushes an interaction question to a human on a
specific medium and bridges the reply back into the interactions store. This
package is one such deliverer (Slack); siblings back the same contract with
Telegram or Twilio (SMS/WhatsApp). The ecosystem is open-ended: any package can
back the same contract, so this repo is this channel's own full doc home, and
the documentation site covers the platform-level story:

- Interactions concept: https://docs.tai42.ai/concepts/interactions
- For channel authors (section of the interactions concept): https://docs.tai42.ai/concepts/interactions#for-channel-authors
- Plugin catalog: https://docs.tai42.ai/plugins

Its only tai-* dependencies are `tai42-contract` (the `Channel` protocol,
`ChannelDelivery`, `ChannelDeliveryError`, and the `tai42_app` handle) and
`tai42-kit[redis]` (`HttpxClient`, `RedisClient`, `TaiBaseSettings`, the
settings cache and the connection probe). Beyond those it depends on `httpx`,
`starlette`, `pydantic` / `pydantic-settings` and `regex` — Slack is
called over plain HTTPS and its requests are verified with stdlib `hmac`; no
`slack_sdk`, no Bolt.

## Install

Requires **Python 3.13+**. Install from PyPI into the environment that runs the
server:

```bash
uv add tai42-channel-slack
```

Or from source — clone this repo and add it as an editable dependency; the
`tai42-*` dependencies resolve in-tree from the workspace.

```bash
git clone https://github.com/tai42ai/tai42   # next to your app checkout
cd /path/to/your/app
uv add --editable ../tai42/plugins/channel-slack
```

## Discovery

The skeleton discovers this plugin through the manifest's `channel_modules`
field — at app load it imports `tai42_channel_slack.register`, which registers
the `"slack"` channel, the `slack_bot` connector's connection steps, the
connection probe, the Events API inbound route
`POST /api/channels/slack/inbound`, and the interactivity route
`POST /api/channels/slack/interactive` as a side-effect. A bare
`import tai42_channel_slack` registers nothing (library use).

```yaml
channel_modules: [tai42_channel_slack.register]
```

`ask(..., channel="slack")` then selects it by name.

## Configuration

Settings are read from the `CHANNEL_SLACK_` environment group (see
`SlackSettings` / `SlackRedisSettings`). They describe the deployment and its
Slack app, never a workspace: a bot's token and user id are its connection's.
No credential is an LLM-visible tool parameter. The recipient
is resolved per question: a caller may request one (`ask(...,
recipient=...)`), and the plugin sends to it only if it is on the operator
allowlist — an unlisted recipient fails loudly, nothing is sent; a question
without a requested recipient goes to the operator default. The allowlist bounds
sends alone and checks no answer.

| Env var                              | Meaning                                                                                                                                         |
| ------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| `CHANNEL_SLACK_SIGNING_SECRET`       | the Slack app's signing secret, verifying both inbound doors (SecretStr)                                                                        |
| `CHANNEL_SLACK_DEFAULT_CONNECTION`   | connection id, as `tai connections list` prints it, of the bot that sends what goes out on no conversation route; unset, such a send is refused |
| `CHANNEL_SLACK_ALLOWED_RECIPIENTS`   | whitelist of channel/DM ids a caller may request — comma-separated or a JSON list; empty rejects every requested recipient                      |
| `CHANNEL_SLACK_DEFAULT_RECIPIENT`    | channel/DM id (`C…`/`D…`) used when the caller requests none                                                                                    |
| `CHANNEL_SLACK_REDIS_URL`            | the plugin's store, e.g. `redis://redis:6379/0`; unset, `TAI_DEFAULT_REDIS_URL`                                                                 |
| `CHANNEL_SLACK_API_BASE_URL`         | Slack Web API origin, default `https://slack.com/api`; a test stand-in's address                                                                |
| `CHANNEL_SLACK_HTTP_TIMEOUT_SECONDS` | outbound HTTP budget, default `30`                                                                                                              |
| `CHANNEL_SLACK_DEDUPE_TTL`           | handled-`event_id` replay-guard window, seconds, default `172800`                                                                               |

The credential/target fields default to unset, so importing the package never
demands configuration; a delivery or inbound event that needs an unset one
raises loudly, naming the missing env var. An unset or empty signing
secret fails CLOSED — both inbound doors raise rather than ever verifying
against a forgeable key.

## Setup

The Slack app is the deployment's and is set up once; each workspace's bot is
then connected. All links: https://docs.slack.dev

1. Create a Slack app and copy its signing secret into
   `CHANNEL_SLACK_SIGNING_SECRET`. Start the deployment, so that Slack's signed
   check of the two addresses below succeeds.
2. OAuth & Permissions → give the bot the scopes `chat:write`, `users:read`,
   `files:read`, `reactions:read`, `reactions:write`, and the history scope of
   each kind of conversation it is to hear: `channels:history` (public
   channels), `groups:history` (private channels), `im:history` (direct
   messages), `mpim:history` (group direct messages). Without `files:read` every
   file a person shares is refused.
   `users:read` lets a form write a date and time in the person's own time zone;
   without it a form uses the question's `time_zone`, and the server log names
   the missing scope. `reactions:read` brings the emoji people put on messages,
   and `reactions:write` puts one.
3. Event Subscriptions → enable, Request URL =
   `{TAI_PUBLIC_BASE_URL}/api/channels/slack/inbound`, and subscribe to the bot
   events `message.channels`, `message.groups`, `message.im` and `message.mpim`
   (those that match the history scopes), to `reaction_added` and
   `reaction_removed`, and to `tokens_revoked`.
4. Interactivity & Shortcuts → enable, Request URL =
   `{TAI_PUBLIC_BASE_URL}/api/channels/slack/interactive`. Every button needs
   this second address: a tap on an answer option, the button that opens a form,
   and the form itself (same signing secret, verified the same way).
5. Install the app to the workspace and copy its Bot User OAuth Token
   (`xoxb-…`). After adding a scope, install it again in each workspace.
   Invite the bot to every channel it is to read or post in.
6. Connect the bot: **Slack bot** on the Connectors screen, or
   `tai connections connect slack_bot --way paste --field-file bot_token=-`,
   which reads the token from stdin. The token is tried with `auth.test`; the
   workspace id Slack answers is the connection's account, and the bot's user id
   and the workspace's name are its details.
7. To answer messages, create a route that names the connection:
   `tai conversations create <name> --door channel:slack --connection <connection id> …`.
   One workspace answers through one route.
8. To send outside any conversation, put a connection id (`tai connections list`)
   in `CHANNEL_SLACK_DEFAULT_CONNECTION`, the fallback channel id in
   `CHANNEL_SLACK_DEFAULT_RECIPIENT`, and the ids callers may request in
   `CHANNEL_SLACK_ALLOWED_RECIPIENTS`.

When Slack refuses a bot's token itself (`invalid_auth`, `token_revoked`,
`account_inactive`, `token_expired`) at a send, or at the check the plugin makes
of every connected bot once per `CHANNELS_PROBE_INTERVAL_SECONDS` (default
`300`), or sends a `tokens_revoked` event naming the bot, the connection goes to
the state `error` and its owner is told; a reconnect is the way back. A
disconnect revokes the token (`auth.revoke`): Slack deactivates the bot user and
takes it out of its channels, so invite it again after connecting the workspace
again.

## How an answer travels

1. A tool calls `ask(question, channel="slack", ...)`. The runtime
   persists the interaction, mints a single-use callback ticket, and hands the
   plugin a `ChannelDelivery`.
2. `SlackChannel.deliver` resolves the recipient — the caller-requested id if
   it is on `CHANNEL_SLACK_ALLOWED_RECIPIENTS` (unlisted refuses loudly,
   nothing sent), else `CHANNEL_SLACK_DEFAULT_RECIPIENT` — and the sending bot,
   the connection of the workspace in the delivery's `sender_identity`, else
   `CHANNEL_SLACK_DEFAULT_CONNECTION`, and posts the
   question there via `chat.postMessage`. Success is the JSON `ok: true` field — Slack answers
   HTTP 200 even for failed sends, so the status code is never the signal; any
   failure raises `ChannelDeliveryError` loudly. One send attempt, no retry
   (`chat.postMessage` offers no idempotency key).
3. For `text` and `select` questions the message says to reply **in the thread** and shows the
   deadline; the correlation is stored in Redis under the workspace, the conversation the
   response names and the message's `ts` (`channel:slack:corr:{workspace_id}:{channel}:{ts}`),
   with TTL = the question's remaining budget. For `confirm` and `external` questions the
   callback URL rides the message as a plain link instead — the human answers through the
   callback door directly, and no correlation state exists. For `form` questions the message
   shows the deadline and carries a **Fill form** button; before it is sent, the question's
   record (the form as it was asked) is stored under `channel:slack:form:{interaction_id}` with
   TTL = the remaining budget (released if the send fails).
4. **`form` questions.** The button click reaches the interactivity door
   `POST /api/channels/slack/interactive` as a `block_actions` payload; the door
   verifies the signature, reads the question's record, and opens a Block Kit modal
   (`views.open`) built from the schema — one input per property (see **Form
   capabilities** below). Each opened form has a record of its own, so two people
   who open one form never see each other's entries. On submit, a
   `view_submission` payload arrives; the door coerces the state to the schema's
   JSON types and hands the answer to the platform in-process (see **Submit**
   below for what the person then sees).
5. The human replies in the thread. The Slack Events API POSTs the event to
   `POST /api/channels/slack/inbound`, which reads a bounded body, verifies
   the `X-Slack-Signature` v0 HMAC over the raw bytes (constant-time,
   ±300 s replay window, fail-closed), resolves the connection of the workspace
   the event is delivered to (none served: acked, logged and dropped), claims the
   `event_id` (an event already
   handled is acked as a duplicate; one still being handled by an earlier delivery
   is answered `503`, so Slack retries it after that delivery), and matches the
   reply's workspace, conversation and `thread_ts` against the correlation store.
   The platform claims the reply's text in-process as the question's answer. The
   conversation the question was posted to answers it, whoever there replies and
   whether or not it is on the allowlist. A thread reply that
   matches no pending question bridges into the conversation instead. A message
   whose text is blank is not bridged and gets the one `unreadable` notice; a blank
   reply to a pending question leaves it open.
6. The platform validates the answer against the question's stored
   format and records it; the blocked `ask` returns it.

When a question ends elsewhere — answered in the Studio inbox, or withdrawn — the plugin's
`settle` drops what it kept for it: the correlation, the question's record and the forms open
on it. A later thread reply is the conversation's next message. A tap on the question's option
button or on its **Fill form** button shows the person alone the reply `question_unavailable`
(see [Refusals and notices](#refusals-and-notices)). A tap on a notification's reply option
enters the conversation as the person's message.

### What a message shows

Every message goes out as blocks that draw its whole text, with or without buttons. The
text shows as written: `&`, `<` and `>` are escaped once, and a typed `@here` or `#name`
stays plain text and notifies nobody. A web address starting with `http://` or `https://`
is a link, and `<address>` or `<address|label>` is the link as written; an address in a
code span stays text. A text over the 3000 characters Slack takes in one section is split
into several, with nothing cut, and the descriptions of a long option list are drawn ten
to a block. The message's `text`, which Slack shows in its preview, is the same composed text;
a notification's also names its options, sections and place.

### Messages and files people send

- A message's text is read as the person typed it, not in Slack's encoding: `&amp;` reads
  `&`, a mention `@name`, a channel `#name`, a labelled link `label (url)`, an emoji the
  emoji itself.
- A shared file is fetched with the bot token (scope `files:read`) where Slack hosts it. A
  file kept on another service is fetched at that service's address with no credential. In a
  channel shared with another workspace Slack sends a file without its details, and the door
  reads them by the file's id (`files.info`).
- A file shared in the thread of a pending question enters the conversation first; the words
  written with it then answer the question. A file with no words leaves the question open.
- A message carrying attachments, such as a forwarded message, gets the one
  `unsupported_type` notice for them; its comment and its files still bridge.

### Replies

A thread reply's `thread_ts` (when it differs from its own `ts`) is the `ts` of the message it
quotes; the channel passes it to `conversations.accept` (and on the ladder's `InboundBridge`
when the reply answers an ask) as `reply_to_medium_message_id`, and the platform resolves it
into the turn's — or the asker's — typed `reply_to` (`{message_id, status, text}`). An
option-button tap is a reply to the message holding the buttons; a form modal submission
quotes nothing. A tap's `reply_id` entry parameter reaches the asker as `params`.

### Reactions

An emoji a person puts on a message or takes off one (`reaction_added`, `reaction_removed`)
goes to `conversations.accept_reaction` and runs a turn as a conversation event of kind
`reaction`: `emoji` is Slack's name of it, `participant` the Slack user id, `event_id` the
envelope's. The door answers `accepted` when it is taken in, and `ignored` for a workspace with
no usable connection or no route, a conversation with no thread yet, a reaction over the hourly
limit (which is lost), the bot's own, and an emoji on anything but a message or on one whose
conversation Slack does not name. An emoji goes out by `reactions.add`; a name Slack does not
know (`invalid_name`) is refused as the caller's input.

## Form capabilities

A `form` question renders as one Block Kit modal. Each schema property maps to a
control, and the per-send layout (`pages`, `data`, `reactions`) drives display
elements, a review page, conditional show/hide and mid-form reactions.

**Field controls.** `string` → a plain text input; `string` with an `enum` (or a
per-send `options` list) → a **radio group** of five choices or fewer, a
**select** above that; `string`+`format: date` → a date picker; `string`+
`format: time` → a time picker; `string`+`format: date-time` → a date and
time picker (the answer is written in the person's own time zone, read from their Slack account when
the form opens, else in the question's `time_zone`, else in UTC); an **array of
strings** → a **checkbox group** of five choices or fewer, a **multi-select** above
that, or a multiline text box (one entry per line) when the array declares no
choices; `boolean` → a Yes/No radio (the caller's `true_label`/`false_label` when set), which is also what `control: radio` on it draws; `integer`/`number` → a number input. A
`string` may also carry an `inputMode` naming the kind of text it collects: `email`
→ an **email text input**, `url` → a **url text input** (both Slack text elements
that carry their own built-in check); `numeric`, `decimal` and `tel` keep a plain
text input (see the degrade below); `text` is the plain text input. A property may
also name a `control`: `chips`, `dropdown` or `radio` on a choice and
`textarea` on a `string` (see below).

**Input kinds (the Slack degrade).** Slack offers no numeric or phone keyboard hint
on a text element, so `numeric`, `decimal` and `tel` render as a plain text input.
Slack's `number_input` is deliberately not used for a `numeric`/`decimal` string: it
is a number field, not a keyboard on text, and a string answer must arrive exactly as
typed. Only `email` and `url`, which Slack draws as dedicated text elements, keep a
distinct control. The value is always the string typed — `inputMode` draws the
control, it never validates.

**Chips (the Slack degrade).** Slack has **no** chip input (its `Tag` element is
display-only), so a choice with `control: chips` renders as the shape's default
choice control: a **radio group** / **select** for a single string, a **checkbox
group** / **multi-select** for an array of strings — the same control the choice
would draw without `control`.

**Dropdown.** A choice with `control: dropdown` renders as a **select** for a single
string and a **multi-select** for an array of strings, however few its choices.

**Round buttons.** A `string` with `control: radio` renders as a **radio group** of up to 10
choices, the most Slack draws; a longer list is refused, naming the property and the count: at the
ask when the property declares it, at the send when it comes with the send.

Choices declared with names (`oneOf` of `{"const": <value>, "title": <name>}` in place of `enum`)
show the name and submit the value; a `description` is the option's second line.

A property with one of these three controls may declare no choices: its list then comes with each
send (`data.options`), and a send that brings none is refused.

**Text length bounds.** A declared `maxLength`/`minLength` on a `string` is drawn as
Slack's `max_length`/`min_length` on **both** the single-line plain text input and the
multi-line textarea (`control: textarea`), so Slack shows and enforces the maximum in
the modal. Slack caps `max_length` at **3000**; a declared `maxLength` above it is
refused loudly at delivery — never silently truncated. Slack's `email_text_input` and
`url_text_input` (the `email`/`url` input modes) accept no length bound, so a declared
`maxLength`/`minLength` is not drawn on them; it stays enforced at the answer door.

**Second lines.** A field may carry a **second line** of text (its schema
`description`), drawn as the input block's **hint** under the control; a per-send
option may carry a **second line** too (its `description`), drawn as the option's
**description** under its label. Both are capped at Slack's own per-element limits
(an option description at 75 characters) and an over-cap value is refused loudly,
naming the field — never truncated, never dropped.

**Dates (the Slack degrade).** Slack's date picker draws **no** minimum,
maximum or disabled dates, and Slack has **no** range picker. So a declared date
bound, an unavailable-days rule, or a range (two date fields — an end field naming
its start field, with a day-span bound) renders as plain date pickers with nothing
drawn to prevent an out-of-range pick. The constraint is **enforced on submit**:
the platform's one answer check rejects an out-of-range date, an unavailable day,
or a range that is out of order or out of span, and the form stays open with that reason
under the offending field.

**Display elements and the review page.** A page's ordered display blocks render
as a `header` (heading), a `section` (body), or an `image` block (an image with no
drawable source degrades to its alt text). Input pages render as titled groups in one
view, since Slack has no page-by-page step. A form with a **review** page draws its fields
first; Submit replaces them with the review — the page's title, its display blocks and a
readback of one line per shown field with a value — whose **Back** button returns to the
fields with every entry kept, and whose Submit sends the answer.

**Submit.** Slack waits three seconds for an answer to a submit. A form with no submit check,
and no change still being worked on, is answered with its outcome at once: accepted, the modal
closes. A form that runs a check on submit, or one submitted while a change is still being
worked on, first shows _Sending your answer…_ (the caller's `wording.status.sending` when set)
and then what came of it: _Your answer was sent._, the review page where it was not shown yet,
the fields again with what is wrong and every entry kept, or the reply `question_unavailable`.
A field that the submitted values bring into view is shown before anything is sent, and the
person submits again.

**Conditional fields.** A property's `visibleWhen` predicate is evaluated **by the platform**
(never a call to the form's consumer). It holds from the moment the form opens. The controlling
field dispatches a `block_actions` on change — a one-line typed field on **Enter**, where Slack
shows a hint saying so — and the modal is redrawn via `views.update`. Every predicate is
applied again on submit, which is when a multi-line field's counts. A field whose controlling
field is hidden is hidden with it, and a hidden field is dropped from the answer, so a value
left behind for it is never submitted.

**Reacting forms.** When a form's ask names a reaction handler and declares `reactions`
triggers, a reacting field dispatches a `block_actions` on change. The door acknowledges it at
once, runs the handler through the platform's one reaction seam and redraws the form by
`views.update` with the returned update — setting or clearing values, replacing a field's
choice list, showing a per-field error, and filling a display slot (a computed total shows as a
`section`). The acts on one open form are worked one at a time, in the order they arrive, and
its state is kept in the plugin's store. A value the form sets or clears replaces what the
person entered in that field; every other entry stays. A new choice list keeps the person's
pick where it still offers it and clears it where it does not. The `submitted` trigger runs the
handler as the consumer's final check: its errors keep the form open, each under its field; a
clean check lets the answer through. An answer the form wrote into is checked again before it
is sent, and a broken shape keeps the form open with each failing field's sentence (the
caller's `wording.form.fields.<field>.required` or `invalid` when set, else the `field_*` reply
of the broken shape). A handler failure surfaces loudly — a notice to the person plus a logged
error — never a stale or silent value. The notice is the reply `form_update_failed` (its
optional `{reason}` token takes the reason a reaction raised as `FormReactionError`, empty for
any other failure or for an update the modal cannot draw). A `page_advanced` trigger has no
Slack event (the input pages are one view, with no page-advance step), so only `field_changed`
and `submitted` fire here.

**Field errors.** The modal shows errors per field and no line over the whole form;
a missing required value is the Slack client's own check.

**Form buttons and title.** The modal's chrome carries the sender's own words, the platform's
as the default, all read from the per-send `wording` catalogue. The **open** button on the chat
message reads `wording.form.open` (else _Fill form_, cap 75 characters). The modal's **submit**
reads the **last** page's `button_label` (the form's terminal action; a non-terminal page's
label is not drawn — Slack renders every page in one modal with one submit), else — for a form
with **no pages** — the caller's `wording.form.submit`, else _Submit_. The modal's **close**
reads `wording.form.cancel` (else _Cancel_) and its **title** reads `wording.form.title` (else
_Please respond_); each is capped at Slack's **24**-character modal-text limit and refused
loudly over it. The whole catalogue rides the question's record, so the modal built at click
time and every redraw show the caller's words. The review's button back to the fields reads
`wording.form.back` (else _Back_, cap 75 characters). A choice list's `wording.choice.label`
and a non-form question's `wording.answer` controls draw nothing on Slack: the choices are
inline buttons (no list opener) and a Tier-1 ask is a text link (no button) with no input hint.

**Field placeholders and the review line.** A field's
`wording.form.fields[name].choice_label` draws as the `placeholder` of that field's
**select** (`static_select`/`multi_static_select`), capped at Slack's **150**-character
placeholder limit and refused loudly over it; a radio or checkbox group has no
placeholder slot and draws none, and an absent label leaves Slack's own default prompt.
A review with nothing filled in reads `wording.form.review_empty` (else _No answers to
review yet._). A boolean field's two
radio options read `wording.form.fields[name].true_label` / `false_label` (else _Yes_ /
_No_), each capped at Slack's **75**-character option-text limit and refused loudly at
send over it; the review readback shows the same words.

**Message lines.** A Tier-1 (`confirm`/`external`) ask's link and
deadline lines read `wording.lines.answer_link` (`{url}` → the callback URL) and
`wording.lines.deadline` (`{deadline}` → the date and time in each reader's own zone); a Tier-2
(`text`/`select`) ask composes `wording.lines.reply` and the deadline line and, where its
choices do not fit as buttons, lists them through `wording.lines.options` (`{options}` → the
joined list); a form's message carries the deadline line alone. Each is a plain substitution,
the platform's own line when absent.

### Refusals and notices

The channel words no refusal of its own. Each is a reply of the platform with a code, drawn at the
moment the person reads it from the conversation route's `reply_texts`, in the conversation's
language, else in its built-in text; `tai conversations reply-codes --door channel:slack` lists the codes.

| Moment                                                                      | Reply                                                                                                                    |
| --------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------ |
| A tap on a button, or an act on an open form, of a question that has ended  | `question_unavailable`                                                                                                   |
| A form that could not update itself, or whose answer could not be passed on | `form_update_failed`                                                                                                     |
| A submitted form's answer the platform refuses, under the field             | `answer_rejected`, its `{reason}` the platform's own, else `no_reason_retry`                                             |
| A field whose value breaks its shape after the form wrote into the answer   | the `field_*` reply of the shape                                                                                         |
| A thread reply that does not fit its question                               | `answer_rejected`, or `answer_rejected_final` when the refusal closes the question; none under the ask's `bridge` policy |

A message's button and an open form stay after their question's records are gone. The button's
value is the question's id, and the form's `private_metadata` that id and the conversation's: the
text itself is the route's of today, however old the message is. In a conversation shared between
workspaces, a person's Submit of a form whose question has ended names the person's own workspace,
so a person of another workspace reads the built-in text there.

Operational notes: answers must be typed in-thread; non-answer traffic (edits,
bot echoes, top-level messages, threads with no pending
question) is always acked 2xx so Slack never disables the event subscription;
the question message shows the deadline, and the waiting ask surfaces an
unanswered question through its own timeout.

## Development

From `plugins/channel-slack` of a source checkout, install the package with its dev tools into the
repository's one environment, `.venv` at its root, and run the gates:

```bash
uv sync --locked
uv run --no-sync pytest -m "not integration" --cov --cov-report=term-missing
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync pyright
```

The live integration suite (`pytest -m integration`) posts a real message to a
workspace. It reads `SLACK_LIVE_TEST_BOT_TOKEN`, `CHANNEL_SLACK_DEFAULT_RECIPIENT`
and `CHANNEL_SLACK_REDIS_URL`; a test fails naming each one that is unset.

Deferred by design: Socket Mode inbound (needs a managed background task —
platform scope; webhook mode needs exactly the public URL the external
interactions flow already requires) — the plugin runs in webhook mode only.

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
