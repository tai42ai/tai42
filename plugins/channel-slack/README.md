# tai42-channel-slack

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

A Slack `channel` plugin for the TAI ecosystem. `ask(..., channel="slack")`
posts the question to a configured Slack channel via `chat.postMessage`; the
human replies **in the message's thread**; the Slack Events API delivers the
reply to this plugin's inbound door, which verifies the request signature and
forwards the typed answer to the interaction's public callback URL — so a tool
blocked on a question resumes with a real human answer, out-of-band.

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
`tai42-kit[redis]` (`HttpxClient`, `RedisClient`, `TaiBaseSettings`, and the
settings cache). Beyond those it depends on `httpx`, `starlette`, and
`pydantic` / `pydantic-settings` — the whole Slack surface is two HTTPS POSTs
plus stdlib `hmac`; no `slack_sdk`, no Bolt.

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
the `"slack"` channel, the Events API inbound route
`POST /api/channels/slack/inbound`, and the interactivity route
`POST /api/channels/slack/interactive` as a side-effect. A bare
`import tai42_channel_slack` registers nothing (library use).

```yaml
channel_modules: [tai42_channel_slack.register]
```

`ask(..., channel="slack")` then selects it by name.

## Configuration

Settings are read from the `CHANNEL_SLACK_` environment group (see
`SlackSettings` / `SlackRedisSettings`). Credentials are operator-bound
environment configuration — never LLM-visible tool parameters. The recipient
is resolved per question: a caller may request one (`ask(...,
recipient=...)`), and the plugin sends to it only if it is on the operator
allowlist — an unlisted recipient fails loudly, nothing is sent; a question
without a requested recipient goes to the operator default.

| Env var | Meaning |
| --- | --- |
| `CHANNEL_SLACK_BOT_TOKEN` | bot token, `xoxb-…`, scopes `chat:write` and `users:read` (SecretStr) |
| `CHANNEL_SLACK_SIGNING_SECRET` | Events API signing secret (SecretStr) |
| `CHANNEL_SLACK_ALLOWED_RECIPIENTS` | whitelist of channel/DM ids a caller may request — comma-separated or a JSON list; empty rejects every requested recipient |
| `CHANNEL_SLACK_DEFAULT_RECIPIENT` | channel/DM id (`C…`/`D…`) used when the caller requests none |
| `CHANNEL_SLACK_REDIS_URL` | correlation store, e.g. `redis://redis:6379/0` |
| `CHANNEL_SLACK_HTTP_TIMEOUT_SECONDS` | outbound HTTP budget, default `30` |
| `CHANNEL_SLACK_DEDUPE_TTL` | handled-`event_id` replay-guard window, seconds, default `172800` |

All credential/target fields default to unset, so importing the package never
demands configuration; a delivery or inbound event against an unconfigured
channel raises loudly, naming the missing env var. An unset or empty signing
secret fails CLOSED — the inbound door raises rather than ever verifying
against a forgeable key.

## Slack app setup

All links: https://docs.slack.dev

1. Create a Slack app; install it to the workspace with bot scopes `chat:write`
   and `users:read` (plus `channels:history` for a public channel target or `im:history` for a
   DM target); copy the bot token into `CHANNEL_SLACK_BOT_TOKEN`. `users:read` lets a form write
   a date and time in the person's own time zone. An app installed without it is approved once
   more after the scope is added; until then its forms open and use the question's `time_zone`,
   and the server log names the missing scope.
2. Copy the app's signing secret into `CHANNEL_SLACK_SIGNING_SECRET`.
3. Event Subscriptions → enable, Request URL =
   `{TAI_PUBLIC_BASE_URL}/api/channels/slack/inbound` (the app must
   already be running so the signed `url_verification` handshake succeeds),
   and subscribe to bot events `message.channels` (and/or `message.im`).
4. Interactivity & Shortcuts → enable, Request URL =
   `{TAI_PUBLIC_BASE_URL}/api/channels/slack/interactive` — required
   for `form` questions, whose modal is opened and submitted through this door
   (same signing secret, verified the same way).
5. Invite the bot to every target channel; put the fallback channel id in
   `CHANNEL_SLACK_DEFAULT_RECIPIENT` and list the ids callers may request in
   `CHANNEL_SLACK_ALLOWED_RECIPIENTS`.
6. There is no boot-time registration call — the dashboard Request URLs are the
   registration.

## How an answer travels

1. A tool calls `ask(question, channel="slack", ...)`. The runtime
   persists the interaction, mints a single-use callback ticket, and hands the
   plugin a `ChannelDelivery`.
2. `SlackChannel.deliver` resolves the recipient — the caller-requested id if
   it is on `CHANNEL_SLACK_ALLOWED_RECIPIENTS` (unlisted refuses loudly,
   nothing sent), else `CHANNEL_SLACK_DEFAULT_RECIPIENT` — and posts the
   question there via `chat.postMessage`. Success is the JSON `ok: true` field — Slack answers
   HTTP 200 even for failed sends, so the status code is never the signal; any
   failure raises `ChannelDeliveryError` loudly. One send attempt, no retry
   (`chat.postMessage` offers no idempotency key).
3. For `text` and `select` questions the message says to reply **in the
   thread** and shows the deadline; the response's `ts` is stored in Redis as
   `ts → callback_url` with TTL = the question's remaining budget. For
   `confirm` and `external` questions the callback URL rides the message as a
   plain link instead — the human answers through the callback door directly,
   and no correlation state exists. For `form` questions the message carries a
   **Fill form** button; before it is sent, a form record (`{callback_url,
   interaction_id, ttl_deadline, schema, question, ...}`) is stored in Redis under
   `channel:slack:form:{interaction_id}` with TTL = the remaining budget
   (released if the send fails).
4. **`form` questions.** The button click reaches the interactivity door
   `POST /api/channels/slack/interactive` as a `block_actions` payload; the door
   verifies the signature, peeks the form record, and opens a Block Kit modal
   (`views.open`) built from the schema — one input per property (see **Form
   capabilities** below). On submit, a `view_submission` payload arrives; the door
   coerces the state to the schema's JSON types and forwards `{"answer": {...}}` to
   the stored callback URL. A door `2xx` closes the modal and drops the record; a
   `400` shows the door's message on the form (record kept); a `404` shows an
   expired notice, the caller's `wording.status.unavailable` when set (record dropped).
5. The human replies in the thread. The Slack Events API POSTs the event to
   `POST /api/channels/slack/inbound`, which reads a bounded body, verifies
   the `X-Slack-Signature` v0 HMAC over the raw bytes (constant-time,
   ±300 s replay window, fail-closed), claims the `event_id` (an event already
   handled is acked as a duplicate; one still being handled by an earlier delivery
   is answered `503`, so Slack retries it after that delivery), matches the
   reply's `thread_ts` against the correlation store, and forwards
   `{"answer": "<typed text>"}` to the stored callback URL. A thread reply that
   matches no pending question bridges into the conversation instead. A message
   whose text is blank is not bridged and gets the one `unreadable` notice; a blank
   reply to a pending question leaves it open. A message shared with no comment
   (blank text carrying attachments) gets the one `unsupported_type` notice instead.
6. The public callback route validates the answer against the question's stored
   format and records it; the blocked `ask` returns it.

### Replies

A thread reply's `thread_ts` (when it differs from its own `ts`) is the `ts` of the message it
quotes; the channel passes it to `conversations.accept` (and on the ladder's `InboundBridge`
when the reply answers an ask) as `reply_to_medium_message_id`, and the platform resolves it
into the turn's — or the asker's — typed `reply_to` (`{message_id, status, text}`). An
option-button tap is a reply to the message holding the buttons; a form modal submission
quotes nothing. A tap's `reply_id` entry parameter reaches the asker as `params`.

## Form capabilities

A `form` question renders as one Block Kit modal. Each schema property maps to a
control, and the per-send layout (`pages`, `data`, `reactions`) drives display
elements, a review step, conditional show/hide and mid-form reactions.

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
or a range that is out of order or out of span, and the door shows that rejection as
an inline error on the offending field (the modal stays open to correct it).

**Display elements and the review step.** A page's ordered display blocks render
as a `header` (heading), a `section` (body), or an `image` block (an image with no
drawable source degrades to its alt text). A **review** page renders a generic
readback `section` of the values entered so far before the submit button. Slack
modals are a single surface with no native multi-step, so pages render as titled
groups and the review step is **a final titled group in the one modal** (not a
pushed confirmation view).

**Conditional fields.** A property's `visibleWhen` predicate is evaluated **by the
platform** (never a call to the form's consumer): the controlling field dispatches a
`block_actions` on change and the modal is re-rendered via `views.update` to show or
hide the dependent field. The predicate is also enforced on submit — a field hidden
by it is dropped from the answer, so a value left behind for a now-hidden field is
never submitted.

**Reacting forms.** When a form's ask names a reaction handler and declares
`reactions` triggers, a reacting field dispatches a `block_actions` on change; the
door runs the handler through the platform's one reaction seam and applies the
returned update by `views.update` — setting or clearing values, replacing a field's choice list,
showing a per-field error (as a context line), and filling a display slot (a
computed total shows as a `section`). The accumulated reaction state rides the view's
`private_metadata`, so it survives each re-render. The `submitted` trigger runs the
handler on `view_submission` as the consumer's final check: its per-field errors keep
the modal open as inline errors; a clean check lets the answer through. A clean check
that replaces a choice list drops a pick the new list no longer offers, then lays its
own values on; that answer is checked again, and a broken shape keeps the modal open,
redrawn with the new list and the field's sentence (the caller's
`wording.form.fields.<field>.required` or `invalid` when set). A handler
failure surfaces loudly — a notice to the person plus a logged error — never a stale
or silent value. The notice reads `wording.form.update_failed` when set (its optional
`{reason}` token takes the reason a reaction raised as `FormReactionError`, empty for any
other failure or for an update the modal cannot draw), else the platform's line. A reaction
reason is at most 500 characters, so the line with each token filled at that bound must fit
Slack's 3000-character section-text limit; a longer line is refused at send. A
`page_advanced` trigger has no Slack event (the single-surface
modal has no page-advance step), so only `field_changed` and `submitted` fire here.

**Field errors.** The modal shows errors per field and draws no `wording.form.error_line`;
a missing required value is the Slack client's own check.

**Form buttons and title.** The modal's chrome carries the sender's own words, the
platform's as the default, all read from the per-send `wording` catalogue. The **open**
button on the chat message reads `wording.form.open` (else *Fill form*, cap 75
characters). The modal's **submit** reads the **last** page's `button_label` (the form's
terminal action; a non-terminal page's label is not drawn — Slack renders every page in
one modal with one submit), else — for a form with **no pages** — the caller's
`wording.form.submit`, else *Submit*. The modal's **close** reads `wording.form.cancel`
(else *Cancel*) and its **title** reads `wording.form.title` (else *Please respond*);
each is capped at Slack's **24**-character modal-text limit and refused loudly over it.
The whole catalogue rides the form record, so the modal built at click time and every
re-render show the caller's words. `wording.form.back` draws nothing — the modal is one
surface with no page-back step. A choice list's `wording.choice.label` and a non-form
question's `wording.answer` controls draw nothing on Slack: the choices are inline
buttons (no list opener) and a Tier-1 ask is a text link (no button) with no input hint.

**Field placeholders and the review line.** A field's
`wording.form.fields[name].choice_label` draws as the `placeholder` of that field's
**select** (`static_select`/`multi_static_select`), capped at Slack's **150**-character
placeholder limit and refused loudly over it; a radio or checkbox group has no
placeholder slot and draws none, and an absent label leaves Slack's own default prompt.
The review step's empty readback reads `wording.form.review_empty` (else *No answers to
review yet.*), within Slack's 3000-character section-text limit. A boolean field's two
radio options read `wording.form.fields[name].true_label` / `false_label` (else *Yes* /
*No*), each capped at Slack's **75**-character option-text limit and refused loudly at
send over it; the review readback shows the same words.

**Message lines and the refusal sentence.** A Tier-1 (`confirm`/`external`) ask's link
and deadline lines read `wording.lines.answer_link` (`{url}` → the callback URL) and
`wording.lines.deadline` (`{deadline}` → the date and time in each reader's own zone); a Tier-2 (`text`/`select`)
ask composes `wording.lines.reply` and the deadline line and lists its choices through
`wording.lines.options` (`{options}` → the joined list). Each is a plain substitution,
the platform's own line when absent. When the door rejects a modal submission in place,
the modal's inline error reads `wording.answer.rejected` (its optional `{reason}` token
→ the door's reason, empty when the door gave none), else the door's reason, else a
generic line; the thread-reply
rejection notice draws the same caller sentence through the shared answer ladder, which
also honours the ask's `on_mismatch` digression policy carried on the correlation record.
When the form's question is gone (its record expired before the submit, or the door
reports the ask gone), the modal's error reads `wording.status.unavailable`, else the
platform's expired line; the line rides the modal's own `private_metadata`, so it reaches
the person after the record is gone, and a line that pushes `private_metadata` past
Slack's 3000-character limit is refused at send.

Operational notes: answers must be typed in-thread; non-answer traffic (edits,
bot echoes, other channels, top-level messages, threads with no pending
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

The live integration suite (`pytest -m integration`) posts a real message to
the configured workspace; without a `CHANNEL_SLACK_*` credential it needs, a
test fails naming the variable.

Deferred by design: Socket Mode inbound (needs a managed background task —
platform scope; webhook mode needs exactly the public URL the external
interactions flow already requires) — the plugin runs in webhook mode only.

## License

Apache-2.0. See `LICENSE` and `NOTICE`.

## Correlation surface (2.0)

Since 2.0 inbound answers resolve through the platform's shared inbound-answer
ladder: the plugin exposes its correlation store over the contract's
`CorrelationStore` port (reserve / peek / release) plus a transport ack, and the
skeleton owns the forward / retry-in-place / bridge ladder. The plugin-local
`pop`/`restore` correlation helpers from 1.x are gone.
