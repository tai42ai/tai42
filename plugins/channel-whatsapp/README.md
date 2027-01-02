# tai42-channel-whatsapp

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

A Meta **WhatsApp API** channel plugin for the TAI ecosystem. It delivers
an `ask` question to a human on WhatsApp through the Cloud (Graph) API and
bridges the human's reply back into the interactions store — so an agent can
reach a person out-of-band instead of only showing the question in the Studio
inbox. It implements the `tai42_contract.channels.Channel` protocol and registers
under the name `"whatsapp"`. Each number it speaks for is a **connection** of the
connector `whatsapp`, which the plugin declares: connected by its owner, private or
shared, and named by the conversation route that answers from it. It is for numbers hosted directly on Meta's
Cloud API (no BSP/Twilio in front); the Twilio-hosted path is the sibling
`tai42-channel-twilio`.

## The TAI ecosystem

TAI is an open-source runtime for MCP tools, agents, and workflows. A `Channel`
is "how a question reaches a human" — a pluggable deliverer the runtime resolves
by name when `ask` is called with `channel=...`. This package is one such
deliverer (WhatsApp API); siblings back the same contract with Twilio,
Telegram, or Slack. The ecosystem is open-ended: any package can back the same
contract, so this repo is this plugin's own full doc home, and the documentation
site covers the platform-level story:

- Interactions concept: https://docs.tai42.ai/concepts/interactions
- For channel authors (section of the interactions concept): https://docs.tai42.ai/concepts/interactions#for-channel-authors
- Plugin catalog: https://docs.tai42.ai/plugins

Its only tai-* dependencies are `tai42-contract` (the `Channel` protocol,
`ChannelDelivery`, `ChannelDeliveryError`, and the `tai42_app` handle) and
`tai42-kit[redis]` (`HttpxClient`, `RedisClient`, `TaiBaseSettings`, and the
settings cache). Beyond those it depends on `httpx`, `starlette`, and
`pydantic` / `pydantic-settings`. The server uses **no Meta SDK**: the send is one
Bearer-auth JSON POST over `httpx`, and webhook signature validation is a few
lines of stdlib `hmac`/`hashlib`. The sign-up page alone loads Meta's JavaScript SDK,
in the browser of the person who connects a number.

## Install

Requires **Python 3.13+**. Install from PyPI into the environment that runs the
server:

```bash
uv add tai42-channel-whatsapp
```

Or from source — clone this repo and add it as an editable dependency; the
`tai42-*` dependencies resolve in-tree from the workspace.

```bash
git clone https://github.com/tai42ai/tai42   # next to your app checkout
cd /path/to/your/app
uv add --editable ../tai42/plugins/channel-whatsapp
```

## Discovery

The runtime discovers this plugin through the manifest's `channel_modules` key:

```yaml
channel_modules: ['tai42_channel_whatsapp.register']
```

At app load the runtime imports `register.py`, which fires the registrations as
its import side-effect: the `"whatsapp"` channel on `tai42_app.channels`, the
connector's connection steps, the credential check, and the public routes on
`tai42_app.http` (the webhook, the forms' data endpoint, the sign-up page). A bare
`import tai42_channel_whatsapp` registers **nothing** — the package is library-safe; only
the register module carries the side-effect.

## Configuration

Settings are read from the `CHANNEL_WHATSAPP_` environment group (see
`WhatsAppSettings` / `WhatsAppRedisSettings`). They describe the deployment and its Meta
app, never a number: a number's access token, `phone_number_id`, messaging account id and
PIN are its connection's.

| Env var                                         | Required                                                                        | Meaning                                                                                                                                                                                                                                                                                                                   |
| ----------------------------------------------- | ------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `CHANNEL_WHATSAPP_APP_SECRET`                   | yes                                                                             | Meta app secret (`SecretStr`) — the `X-Hub-Signature-256` HMAC key for inbound webhooks, and the app's half of the sign-up's code exchange                                                                                                                                                                                |
| `CHANNEL_WHATSAPP_VERIFY_TOKEN`                 | yes                                                                             | Shared token (`SecretStr`) Meta sends in its GET webhook verification handshake; each number's webhook subscription is made with it                                                                                                                                                                                       |
| `CHANNEL_WHATSAPP_APP_ID`                       | for the sign-up way and the app-removed event                                   | The Meta app's id — the sign-up page opens Meta's dialog with it and the exchange names it. An app-removed event is matched by it: unset, that event changes nothing                                                                                                                                                      |
| `CHANNEL_WHATSAPP_SIGNUP_CONFIG_ID`             | for the sign-up way                                                             | The id of the Meta app's sign-up configuration the dialog is opened with; that configuration decides whether the token it yields expires                                                                                                                                                                                  |
| `CHANNEL_WHATSAPP_DEFAULT_CONNECTION`           | for sends with no route                                                         | The connection (an id, as `tai connections list` prints it) that sends where no route names one: a `notify_user` naming a recipient, or a question asked outside any conversation. Unset, such a send is refused                                                                                                          |
| `CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY`             | for endpoint-driven forms (reacting, shape-checked or drawing a field per case) | The deployment's RSA-2048 **private** key (PEM, `SecretStr`) — the Flow data endpoint decrypts each endpoint-driven form request's AES key with it. Required only to publish/serve a form that reacts while open, carries a shape the Flow cannot check itself, or draws a field per case; a static form never touches it |
| `CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY_PASSPHRASE`  | no                                                                              | Passphrase protecting `CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY` when the PEM is encrypted (`SecretStr`)                                                                                                                                                                                                                         |
| `CHANNEL_WHATSAPP_ALLOWED_RECIPIENTS`           | for cold templates                                                              | Whitelist of WhatsApp ids a **template** send may reach when the recipient is not a known contact of the sending number — comma-separated or a JSON list, a number compared by its digits. Questions and replies are not fenced by it                                                                                     |
| `CHANNEL_WHATSAPP_TEMPLATE_CONTACT_WINDOW_DAYS` | no (30)                                                                         | Rolling "seen within N days" window admitting a template send to a recipient the sending number has received a message from; `0` disables known-contact tracking (allowlist-only templates). A number's connection may set its own                                                                                        |
| `CHANNEL_WHATSAPP_API_BASE_URL`                 | no                                                                              | Graph API origin + pinned version (default `https://graph.facebook.com/v23.0`)                                                                                                                                                                                                                                            |
| `CHANNEL_WHATSAPP_REDIS_URL`                    | yes                                                                             | Correlation, known-contact and reply-window store (plugin-owned Redis)                                                                                                                                                                                                                                                    |
| `CHANNEL_WHATSAPP_REDIS_MAX_CONNECTIONS` …      | no                                                                              | The rest of the kit `RedisConnectionSettings` fields, same names under this prefix                                                                                                                                                                                                                                        |
| `CHANNEL_WHATSAPP_HTTP_TIMEOUT_SECONDS`         | no (30.0)                                                                       | Timeout of each Graph API call, seconds                                                                                                                                                                                                                                                                                   |
| `CHANNEL_WHATSAPP_DEDUPE_TTL`                   | no (172800)                                                                     | Seen-`wamid` replay-guard window, seconds                                                                                                                                                                                                                                                                                 |

The platform's `TAI_PUBLIC_BASE_URL` is the deployment's public HTTPS address. The webhook
address a number is subscribed with and the forms' data endpoint are both built from it, so a
number cannot connect without it.

Every call to Meta carries the credential of one connection, read when it is used and
never cached. A reply goes out on its route's connection; a send with no route on
`CHANNEL_WHATSAPP_DEFAULT_CONNECTION`. Recipient policy is split by what
Meta itself fences. **Freeform** sends (questions, replies, media) reach any
requested recipient — Meta's own 24-hour customer-service window is the fence, so a
send to a number outside it is rejected by Meta (error 131047) and raises. The
channel tracks that window per `(phone_number_id, wa_id)` pair from each client
message's Meta `timestamp` and reports it on every turn of a tool-targeted route as
`turn.reply_window` (`open` until `closes_at`, or `closed`), so a route can pick a
template before Meta refuses a freeform reply; 131047 stays the final check.
**Template** sends are the one send Meta delivers cold, so they keep an operator
fence: the recipient must be on `CHANNEL_WHATSAPP_ALLOWED_RECIPIENTS` **or** be a
known contact — a `(phone_number_id, wa_id)` pair the inbound webhook has seen
within the number's own `template_contact_window_days`, or else
`CHANNEL_WHATSAPP_TEMPLATE_CONTACT_WINDOW_DAYS`; a cold, unlisted recipient raises. A
recipient is always caller-supplied — there is no default recipient, so a recipientless
request raises.

### The Meta app

Done once, in the Meta App Dashboard:

1. Point the WhatsApp webhook callback URL at
   `{public base URL}/api/channels/whatsapp/inbound` and set the verify
   token to `CHANNEL_WHATSAPP_VERIFY_TOKEN`. Meta issues a `GET` handshake
   the route answers by echoing `hub.challenge`.
2. Subscribe the app to the `messages` and `account_update` webhook fields. Meta sends
   account events to the app's own callback URL alone, so of several deployments under one
   Meta app only the one at that URL receives them.
3. For the sign-up way: create a sign-up configuration
   (`CHANNEL_WHATSAPP_SIGNUP_CONFIG_ID`), and add the deployment's public host, over HTTPS, to
   the app's **Allowed domains** and **Valid OAuth redirect URIs**.

### Connecting a number

A number is connected on the Studio's Connectors screen or with `tai connections connect
whatsapp`, by one of two ways:

| Way                                   | What it takes                                                                                                                                                                                                                                                                                            |
| ------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `signup` — _Sign up with Meta_        | The number's PIN; then the plugin's page (`GET /api/channels/whatsapp/signup`) opens Meta's dialog, where the person signs in and picks the number. The code Meta returns is exchanged for the number's token. A sign-up that does not hand back one number and exactly one messaging account is refused |
| `paste` — _Enter the values yourself_ | `phone_number_id`, `waba_id` (the messaging account id), `access_token` (a token of this deployment's Meta app) and `pin`. The token is tried on the number before anything is kept                                                                                                                      |

`pin` is the number's six-digit two-step verification PIN; a number that has none takes the six
digits given. A number still in use in the WhatsApp Business app is refused on both ways: take it
out of the app first, and back up its chats before, since Meta deletes them with the account there.

Each connect and each reconnect then does three things at Meta with the number's token, each safe
to repeat:

1. subscribes the Meta app to the messaging account's webhooks, with this deployment's
   `/api/channels/whatsapp/inbound` as the address and `CHANNEL_WHATSAPP_VERIFY_TOKEN` as the
   verify token — reconnect after `TAI_PUBLIC_BASE_URL` changes;
2. registers the number for the Cloud API with its PIN — Meta allows 10 registrations of a number
   in 72 hours, and each connect and reconnect spends one;
3. registers the public key of `CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY` on the number, where that key
   is set — reconnect each number after a key rotation.

Meta's refusal of any of them refuses the connect with Meta's text. A disconnect calls nothing at
Meta: the subscription stays and the token stays live until the business removes the app from its
account there.

A route names its number with `connection_id` (`tai conversations create … --connection <id>`);
its `our_identity` is the connection's `phone_number_id`, written by the server, and one number
answers through one route. An inbound message for a number with no usable connection is logged and
dropped, and Meta is answered as accepted.

When Meta refuses a number's credential (error code 190 or 0), at a send or at the check the
plugin makes of every connected number once per `CHANNELS_PROBE_INTERVAL_SECONDS`, the connection
goes to the state `error` with Meta's text and its owner is told; `Reconnect` is the way back. The
`account_update` events for a removed app (`PARTNER_APP_UNINSTALLED`, only where the app is the
one `CHANNEL_WHATSAPP_APP_ID` names) and a disabled account (`DISABLED_UPDATE` with the state
`DISABLE`) do the same to every connection of that messaging account, which then reads _WhatsApp
reported PARTNER_APP_UNINSTALLED: the business removed the app from this account._ or _WhatsApp
reported DISABLED_UPDATE: this WhatsApp Business account is disabled._ Any other failure
leaves the connection as it is.

## How a human answers

A `text` question arrives as a normal WhatsApp message; the human **just
replies** — no code to quote, no prefix. A question sent as plain text past WhatsApp's 4096
characters goes out as several messages, in order. A `select` question, and a `text` question
that carries suggested replies, renders natively: a
few short options become tappable **reply buttons**, more options become an
interactive **list**, and past those platform caps it falls back to a numbered
plaintext list. A tap answers by a question-bound id that maps back to the exact
option text; the human may always **type** an option instead, and a `text` question takes any
words. A `form` question
renders as an in-chat **WhatsApp Flow** — one screen of typed fields the human
fills and submits: a `string` becomes a text field, a `string` with a short
`enum` a **radio group** (a longer enum, or a per-send option list, a dropdown),
an **array of strings** a **checkbox group** (multiple choice), a `boolean` an
opt-in toggle (under `control: radio`, two radio buttons that stay unanswered until one is
picked), and an `integer`/`number` a numeric text field. A `control: chips`
choice draws a **chip grid** (`ChipsSelector`) — single-pick for a string `enum`,
multi-pick for an array — for Meta's 2–20 choices, else it **degrades** to the
default control (the radio/dropdown or checkbox group) for that shape. Whether a field
draws chips is decided by its schema `enum`, so a send (or a reaction update) whose
per-send option list for a chip grid has fewer than 2 or more than 20 entries is
refused, naming the property and the count. A `control: dropdown` choice draws a
**dropdown** for a string `enum` of any length; WhatsApp has no dropdown that takes
several choices, so an array of strings keeps its **checkbox group**. A
`control: radio` string draws a **radio group** of up to 20 choices, the most
WhatsApp draws; a longer list is refused, naming the property and the count. Choices
declared with names (a `oneOf` of `const` and `title` in place of `enum`) show the name
and submit the value. A
property with one of these controls may declare no choices: its list then comes with
each send (`data.options`), a send that brings none is refused, and a `chips` one draws
the default control. A
`control: textarea` string draws a **multi-line text area**, and a declared
`maxLength`/`minLength` is drawn as the field's character limit (`max-chars`/
`min-chars` on a single-line field, `max-length` on the text area) as well as
enforced at the answer door. A `string` field's
`inputMode` hint picks the text field's keyboard: `numeric` and `decimal` draw
the **numeric keypad** (it admits a decimal separator), `tel` the **phone
keypad**, `email` the **email keyboard**, and `url` **degrades to a plain text
field** (Meta has no `url` input-type); `text` (or no hint) is the plain text
field. `inputMode` only chooses the keyboard — the value is always submitted as
the typed string, never coerced. A `string` with
`format: date` renders a **CalendarPicker**, bounded by the platform date
constraints it carries (`minDate`/`maxDate`, `unavailableDates`); a `format: date-time`
field is drawn as that calendar and a **time** under it when the ask names its `time_zone` (the
answer is one instant in that zone; a field shown for one exact date and time is refused there),
else as one text field that takes the instant with its offset. Such a text field's same
constraints are checked by the data endpoint, as are those of a
`format: date` field drawn as a choice (one with an `enum` or per-send options). For both, the published
Flow holds only which of those bounds a field has; their values ride each send's
form data, so forms that differ only in a date bound's value share one Flow. A declared
date range is drawn as **one range control** when both ends are drawn as calendars
and sit on the same page with the same visibility, no other field depends on either end, and the form has no
**review** page, else as **two date fields** (a documented degrade — a review page
reads each field's value back as text, which a range object cannot render) — either
way its ordering/span is enforced at
the single answer facet, so the submitted answer is always the two date values,
never a combined object. The one range control is bounded by both ends' date bounds
together (the later `minDate`, the earlier `maxDate`, every excluded day of either end);
a send whose pair would leave no date to pick (that merged `minDate` later than that
merged `maxDate`) is refused before anything is sent, naming the pair. The platform-drawn texts of a send ride the sender's `wording` catalogue. The chat
button that **opens** the Flow reads `wording.form.open` (else _Fill form_; ≤20
characters), a page-less form's screen **title** reads `wording.form.title` (else
_Form_) and its terminal button reads `wording.form.submit` (else _Submit_; ≤35
characters), each page's own primary button reads its `button_label` (else
_Continue_/_Submit_; ≤35 characters), and the list-opening button of a `select` ask, a `text` ask's suggested
replies or an options/sections notification reads `wording.choice.label` (else _Choose an
option_; ≤20 characters) with its numbered-text fallback hint reading
`wording.choice.reply_hint`. A non-form `confirm`/`external` ask is a text link whose
line reads `wording.lines.answer_link` (its `{url}` token filled with the callback
link).
A field may carry a **second line** of text
(its schema `description`): it draws as the control's **helper-text** on a text,
text-area or date field and, since a choice control (chips included) and an opt-in take
no helper-text, as a **caption** rendered immediately after such a control (inside the
same `If` when the field is conditional), so the content is never dropped; a date range
drawn as one range control carries each end's second line as its own caption after the
control. Helper text is refused past 80 characters and a caption past 409 (Meta's caps),
naming the property. A per-send option may carry a **second line** too (its `description`):
on a dropdown, radio group or checkbox group it is drawn under the option title (at most
300 characters, Meta's cap — a longer one is refused naming the property); a **chip** has
no second-line slot, so on a chip grid it is folded onto the chip's title after an em dash
(`Gold — 2-3 days`), which Meta leaves uncapped.
A page's **display blocks** (heading/body/
image, each static or a reaction-filled slot) render ahead of its inputs, a
**review** page shows a generic readback of the values entered on the pages before it (a choice
field is a line of text naming its picks; in a Flow without the data endpoint, a field that takes several picks
or is drawn as chips and a field whose list comes with the send are instead drawn as their own control again,
disabled, when a choice's name differs from its value, as is the longest list of named choices on a page that would
pass the 100 components Meta takes counting those inside an `If`, and WhatsApp keeps the first picks there when the person goes
back and picks others; a review of more than Meta's 50 components on a
screen is refused before anything is sent; every other field is a line of text, and a boolean reads back
as the sender's `true_label` / `false_label`, else _Yes_ / _No_, baked into the Flow; one
drawn as radio buttons and left unpicked reads back empty; a field its `visibleWhen` kept hidden is not on the page, unless its conditions would pass those 100),
and a field with
a `visibleWhen` predicate is shown/hidden by client-side `If`s — one per value
when it is shown for several of a controlling field's values (a single `If`
condition cannot test membership), each under a per-case name made from the value's position in
the list, so a value in any language or script works. A field hides with its controlling field,
whichever page that field is on. The controlling field cannot be a multiple-choice field or a chip
grid: its value is a list, which WhatsApp cannot compare, and the form is refused before anything is
sent. A form with a field drawn per case is endpoint-driven (below): each case rides the data exchange as its own plain
reference and the data endpoint keeps the value of the case whose condition holds
under the field's own name, so the shape check, the next screen and the completed
answer see the one value the person entered. One Flow is
published per distinct answer schema (its date bound values aside) and data endpoint, named on the WABA by a hash
of both and cached under the sending number's messaging account (WABA); when the cache has no entry the
channel first looks the Flow up on the WABA by that name and reuses a published one
(a stale draft under the name is deleted), and only otherwise creates and publishes it. The
completed form returns as an `nfm_reply`, its values coerced to the schema's
types before the answer object is handed to the platform. A completed form whose flow token
names **no pending ask** of the pair — the ask was withdrawn, lapsed or already
answered, or the token is another ask's — is still the participant's message: it
enters the conversation as a fresh turn whose text is the submitted values rendered
readably (one `label: value` line per value; a form that carried only its token reads
`{}`), with the values as the turn's `form` (keyed as the Flow submitted them) and the
question's id the token carried under the `flow_token` entry parameter (see **Inbound entry
parameters** below).
A completed form whose response the channel cannot read (no `response_json`, or one
that is not a JSON object) is logged at warning and the participant gets one
`unreadable` rejection notice (the route's `reply_texts.rejected_unreadable`, else the
built-in text) with a rejection event of kind `form`; a redelivery sends no second
notice.
When the platform **refuses**
a form answer (a schema rule the Flow could not enforce, e.g. a
minimum or pattern), a completed Flow has no re-reply surface, so the channel
**re-sends a fresh Flow** for the same interaction: same flow token, the cached
flow id, and a body that repeats the question with the route's `answer_rejected` text, its
`{reason}` the platform's error line, which names the failing field (`no_reason_retry` when
there is none). This is **bounded** — after a fixed number of rejections the channel stops
re-sending, tells the participant once, in the route's `answer_rejected_final` text
(`no_reason_final` where nothing gives a reason), and lets the ask time out on its own
deadline. A route text that could pass Meta's message cap with its reason filled in refuses the
form ask before anything is sent. The platform
validates the answer schema against this subset when the question is asked —
before the question is stored — so an out-of-subset schema (nested objects,
arrays of non-strings, unions, unknown types) never reaches this send; the Flow
mapping rejects one defensively too.
Correlation is fully out-of-band: any reply (typed, tapped, or
a submitted form) from the recipient resolves the `(phone_number_id, wa_id)`
pair's pending question, so one question can be pending per pair at a time; a
second concurrent one is rejected loudly.

### Forms that react or are shape-checked while open

A form whose ask names a reaction handler and declares reaction triggers (a
field change, a page advance, or the submission) — or any form (an ask or an
ask-less notification) carrying a field shape the Flow's own controls cannot
check, such as `format: email` or a number bound, or a field drawn as several
per-case controls (a `visibleWhen` shown for several values) — publishes as an
**endpoint-driven Flow**: its footers and reacting controls fire encrypted
`data_exchange` requests to this plugin's Flow **data endpoint**
(`{public base URL}/api/channels/whatsapp/flow-data`), which decrypts them, runs
the platform's one form-shape check on the screen (refusing a broken shape on the
screen with the field's sentence), then calls the platform's one reaction
chokepoint for a declared trigger, and returns the resulting form update (set
or cleared values, replaced choice lists, per-field errors, or a computed display slot) back
to the open Flow — the plugin only translates the vendor wire to and from those
two seams and holds no logic of its own. A reaction that fails or times out
surfaces as the route's `form_update_failed` text on the Flow and a loud server log, never a
stale value. Every text the endpoint shows is the conversation's own: the route's `reply_texts`
in the person's language, else the built-in one. Under a field it shows a `control_*` text, which this
plugin declares and a route may set like any other; one over 30 characters refuses an
endpoint-driven form before anything is sent. An **endpoint-driven form cannot publish or be served without its key
material**, so the delivery refuses loudly (it never silently falls back to a
static flow) when it is missing.

The data endpoint needs one RSA key pair for the deployment:

1. Generate an RSA-2048 key pair (PKCS#8 PEM).
2. Set the private key as the secret `CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY` (and, if
   the PEM is encrypted, `CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY_PASSPHRASE`). It
   never leaves the environment; a fork configures its own.
3. Connect the numbers, or reconnect those already connected: each connect derives the public
   key and registers it on the number (**Connecting a number** above). Reconnect again after a
   key rotation.
4. Ensure the endpoint is publicly reachable and healthy (Meta `ping`s it). Its address is
   built from `TAI_PUBLIC_BASE_URL`.

The data endpoint authenticates each request with `X-Hub-Signature-256` over the
raw body (the same app secret as the webhook; a mismatch is HTTP 432), decrypts
the AES-128-GCM payload with the private key (an undecryptable body is 421), and
answers a step of a form that is no longer open (answered, expired or withdrawn) with 427 and
the route's `question_unavailable` text, which WhatsApp shows the person.

An agent notification (`notify_user`) advertises the full capability set —
`supports_media_notifications`, `supports_location_notifications`,
`supports_template_notifications`, `supports_interactive_notifications`, and
`supports_form_notifications` — so a notification may carry the full outbound
vocabulary:

- **Media** — each file item sends as its own native message: an `image`,
  `document` (with `caption`/`filename`), `video` (with `caption`), or `audio`
  (voice/clip; the Cloud API audio object carries no caption/filename); a `link`
  item is appended to the body text as a `label: url` line.
- **Options** (`list[Option]`, a typed union, never bare strings) — a
  `ReplyOption` renders as a native reply **button** (or a **list** row past the
  button caps / for a described option), sending its **authored `id`** on the
  wire when set (echoed back on tap) else a minted index; a tap enters the
  conversation as a visitor message. A lone `LinkOption` renders as a `cta_url`
  interactive (one URL button); mixed reply+link or multiple links append the
  link(s) to the body as `label: url` lines (WhatsApp has no multi-URL button).
- **Sections** (`list[OptionSection]`) — a multi-section interactive **list**,
  each row carrying an optional **description** secondary line; past ten rows across all
  the sections, numbered text.
- **Header + footer** — a media `header` (image/video/document) rides the interactive
  header of reply buttons and of a `cta_url`, and leads a list or numbered text as its own
  message, since neither takes a media header (an `audio` header is always its own message, ahead of the interactive one);
  a text `footer` rides the interactive footer. Both require options/sections.
- **Location** (`LocationElement`) — a native location message (a pin with an
  optional name/address); with an ask-less form it goes after the media and before the form.
- **Template** — for a send outside the 24-hour window, a pre-approved
  `ChannelTemplate` by name: its `header_media` (image/video/document),
  `body_parameters` (positional body-text fills), and `buttons` (per-button
  quick-reply `payload` / url suffix) map onto the template-message components.
- **Ask-less form** (`schema`) — an in-chat WhatsApp Flow (see below).

`template`, a choice surface, and `schema` are mutually exclusive on one
notification; `options` and `sections` are mutually exclusive with each other;
media and location may combine with a choice surface.

An **ask-less form** notification renders exactly like a form ask — any media
first, then any location, then a WhatsApp Flow whose body is the message — but stores **no
correlation**: the flow token names the sending number, the person, the answer
schema's hash and a random part, where an ask's names the question, and the inbound webhook
routes an `nfm_reply` by the token's kind _before_ any pending-question lookup, so a submission
enters the conversation as a structured participant message (rendered `label: value`
text plus the structured copy) and can never answer — or disturb — a question
pending on the same pair. The answer schema is cached durably under the schema
hash, beside the published-flow cache; a reply carries only the hash, so a
lost cache entry cannot be repopulated from it — the reply then degrades to its
raw (uncoerced) values, and is still accepted. Like every freeform send, a form
notification delivers only inside Meta's 24-hour customer-service window — out
of window the send fails loudly (error 131047), synchronously or as a `failed`
status; it is never silently downgraded to a template.

A `confirm` or `external` question arrives as a tappable link and is answered in
the browser via the callback door — no WhatsApp reply is expected or matched, and
it never consumes the pair.

## Inbound entry parameters

The channel forwards a set of opaque **entry parameters** beside what the participant sent.
On a message that enters the conversation **bridge** as a fresh turn they ride verbatim to a
`tool` target's payload under its own `params` key (`payload["params"]`); on a reply that
answers a pending question they reach the asker beside the answer. The platform
attaches **no meaning and no trust**; a channel-agnostic consumer opts into
whichever keys it understands. This is the channel's public inbound contract:

| `params` key           | Set when                                                                                                                                                                                                                  | Value                                                                                                                                                                   |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `reply_id`             | An interactive reply button / list row is tapped                                                                                                                                                                          | The wire id the outbound carried (`button_reply.id` / `list_reply.id`): bound to the question for a question's option, the authored or minted `id` for a notification's |
| `reply_description`    | The tapped item is a **list row** that carried a secondary description line                                                                                                                                               | `list_reply.description`                                                                                                                                                |
| `flow_token`           | A completed Flow (`nfm_reply`) is submitted but is **not** an answer to a pending ask (no ask, or a withdrawn / lapsed / already-answered / other ask's token); the submitted values ride as the turn text and its `form` | The question's id, which the Flow's token carried (a token this channel did not make, as it is)                                                                         |
| `button_payload`       | A **template quick-reply** button is tapped (a `button`-type message)                                                                                                                                                     | The developer-defined `button.payload` behind the visible `button.text`                                                                                                 |
| `referral_source_url`  | The message enters via **click-to-WhatsApp / QR** (`referral`)                                                                                                                                                            | `referral.source_url`                                                                                                                                                   |
| `referral_source_id`   | "                                                                                                                                                                                                                         | `referral.source_id`                                                                                                                                                    |
| `referral_source_type` | "                                                                                                                                                                                                                         | `referral.source_type` (e.g. `ad`, `post`)                                                                                                                              |
| `referral_ctwa_clid`   | "                                                                                                                                                                                                                         | `referral.ctwa_clid` (the click-to-WhatsApp click id)                                                                                                                   |
| `referral_headline`    | " (when present)                                                                                                                                                                                                          | `referral.headline`                                                                                                                                                     |
| `referral_body`        | " (when present)                                                                                                                                                                                                          | `referral.body`                                                                                                                                                         |
| `media_kind`           | An inbound **media** message (image/document/audio/video/sticker)                                                                                                                                                         | The wire type                                                                                                                                                           |
| `media_id`             | "                                                                                                                                                                                                                         | The **served** media id the bytes were ingested to (see the inbound media note below)                                                                                   |
| `media_mime_type`      | "                                                                                                                                                                                                                         | The ingested media's sniffed-and-agreed mime type                                                                                                                       |
| `media_sha256`         | "                                                                                                                                                                                                                         | The ingested media's `sha256` (content integrity)                                                                                                                       |
| `media_size`           | "                                                                                                                                                                                                                         | The ingested media's actual byte size                                                                                                                                   |
| `media_filename`       | An inbound **document**                                                                                                                                                                                                   | The sanitised `document.filename`                                                                                                                                       |
| `media_voice`          | An inbound **audio** that is a voice note                                                                                                                                                                                 | `"true"` (`audio.voice`)                                                                                                                                                |
| `sticker_animated`     | An animated **sticker**                                                                                                                                                                                                   | `"true"` (`sticker.animated`)                                                                                                                                           |
| `contacts_count`       | An inbound **contacts** message                                                                                                                                                                                           | The number of shared contact cards                                                                                                                                      |
| `contacts`             | "                                                                                                                                                                                                                         | The raw `contacts` array as compact JSON (dropped when over the per-value cap; `contacts_count` still rides)                                                            |

Participant **media** and **location** and **contacts** bridge
as turns. The caption of a media message becomes the
turn text (a faithful `[image]` / `[document: file]` / `[voice message]` / …
placeholder when caption-less); an inbound **location** lands as a typed
`LocationElement` on the turn's `location` (a machine-consumable field, not a
param), with the place name/coordinates as the text. A **reaction** carries no entry
parameter: the channel hands it to `conversations.accept_reaction`, and it reaches the
target as a conversation event of kind `reaction`.

A message sent as a **reply** to an earlier one carries Meta's `context.id` (the
quoted message's `wamid`). The channel passes it to `conversations.accept` as
`reply_to_medium_message_id` — never as an entry parameter — and the platform resolves
it into the turn's typed `reply_to` (`{message_id, status, text}`). An interactive tap,
a template quick-reply and a completed Flow carry the `context.id` of the message that
held the buttons or the Flow. When the reply answers a pending question, the ladder's
`InboundBridge` carries the same id, so the asker receives the resolved `reply_to`
beside the unchanged answer, and the entry parameters the reply carried as `params` (a tap's
`reply_id` and `reply_description`, a quick-reply's `button_payload`, the `referral_*` keys;
`null` when it carried none). A reaction is not a reply.

> **Inbound media.** WhatsApp inbound media arrives as a Graph media **id**; the
> channel looks up the object's short-lived, Bearer-authenticated lookaside URL,
> streams the bytes, and ingests them through the platform's `app.media.ingest_media`
> chokepoint, which caps, sniffs, stores, and mints a served
> `{MEDIA_ROUTE_PREFIX}{id}` reference. The bridged turn then carries **both** a typed
> `attachments` entry (a `MediaItem` at the served URL) and the parity `media_*` params
> off that one ingest. A **transient** fetch fault (a `5xx`, a timeout, a torn read)
> raises so the webhook `5xx`s and Meta redelivers (idempotent through the per-`wamid`
> claim); a **permanent** fault rejects with a participant notice — `too_large` (over
> its kind's cap, the number's own or else the operator's), `unsupported_type` (the
> sniffed content is not on its allowlist, likewise), or `could_not_receive` (the media is
> gone, the URL is guarded, or no store is configured) — and, when a caption rode with it, bridges the caption as a text-only
> turn so no message is lost. The Bearer rides the fetch calls only, never a log, param,
> or error string.

> **Stored form pictures.** A form image whose `src` is a stored-media reference
> (`/api/interactions/media/<id>`) is read through the platform's `app.media.read_media`, bounded
> to the 300 kB a form embeds, and embedded as base64 like a fetched link. An unknown,
> expired or not-yet-attached reference, or an unavailable media store, refuses the send;
> no refusal text names the id.

Values are transport-bounded (per the
platform's entry-param limits — count, key charset, value length, total size); an
individual value over the per-value cap is dropped (never truncated), and in the
rare case the aggregate still overflows a bound the whole set is dropped and the
message bridges or answers without it — a participant message is never lost to a params bound.

Meta inbound **error notices** (carried as an `errors[]` array) are logged at **warning**
with the detail and are never bridged as participant turns. An unsupported-message-type
notice (`code 131051`, content the participant sent that the channel cannot receive) and
a message type the channel has no handler for each get the one `unsupported_type` notice
and a rejection event; every other error code stays log-only, and so does a vendor
non-content notification (`system` / `request_welcome`), which gets no reply. An interactive message whose subtype the channel
has no reader for (anything but a reply button, a list row or a completed form) gets
the one `unsupported_type` notice, like an unknown message type; a participant message
whose text is blank (a reply with a blank title, a text with no body, a quick-reply
with no text) is not bridged and gets the one `unreadable` notice, with or without a
question pending (the question stays open); its rejection event names the kind `text`,
`button`, or `button_reply`/`list_reply`. Each notice is sent once per `wamid`. A
redelivery of a message already handled is acknowledged; one that arrives while the first
delivery of its `wamid` is still being handled is answered `503`, so Meta retries it once
that delivery has finished or failed.

## Addresses

A participant's address is what Meta names them by: their number, in digits with no `+`
(`from`, `wa_id`), or, where WhatsApp withholds the number, the **business-scoped user id** Meta
gives in its place (`from_user_id`: two letters, a period, then letters and digits,
`US.13491208655302741918`). The platform keeps it opaque, so a person Meta shows by number in one
message and by id in another has one conversation per address.

A send takes either as its recipient. A typed number is one address however it is written: `+`,
spaces, hyphens, dots and parentheses are ignored, so `+1 555-000-1111` is the person who writes
from `15550001111`. It goes to Meta as typed; without the `+`, Meta puts the sending number's own
country code in front. An id goes in Meta's `recipient` field, and Meta refuses it for an
authentication template with a one-tap, zero-tap or copy-code button (error 131062). The send's
outcome carries the address Meta's answer names, which may be a number spelled otherwise than the
one sent.

## Delivery statuses

WhatsApp reports delivery asynchronously: a send returns `2xx` with a `wamid`, and
a later `statuses` webhook carries `sent`/`delivered`/`read`/`failed`. The same
`POST` endpoint records those receipts through the interactions facet — `failed`
(e.g. a message outside the 24-hour session window, error 131047) marks the
answer failed loudly; `delivered` for every message of the answer confirms it, and
`read` counts as `delivered` (Meta sends no `delivered` for a message read at once);
`sent` only means Meta's servers took the message and is ignored.

Meta does not keep the order of a series of sends, so the channel declares that it
confirms delivery by receipt: the platform holds the next send to the same participant
until the previous one is reported `delivered` or `read`, at most
`CONVERSATIONS_DELIVERY_RECEIPT_WAIT_SECONDS` (then it sends with a `WARNING`). A
notification or question the channel sends as several messages (a header, the body, a
location, each media item) waits the same way between them; a `failed` receipt for the
previous message stops the rest and raises.

A `wamid` no conversation record owns is not a dead end: it may be a
**`notify_user` send** made outside any conversation route. The webhook then
resolves the `wamid` through the send-outcome receipt index and, on a hit, posts a
`delivery_receipt` event onto the send's originating monitoring trace, nested under
its send span — `ERROR` for a `failed` receipt (carrying the provider `errors`),
informational otherwise. The trace event annotates the originating trace and never
re-sends or fails the run. Only a genuine miss — neither the bridge
nor any such send owns the `wamid` — keeps the untracked-message log; either way the
status is acknowledged, never retried.

## Security

- Inbound requests authenticate via `X-Hub-Signature-256`:
  `sha256=` + hex(HMAC-SHA256(app_secret, raw body)), validated **fail-closed**
  with a constant-time compare **before the body is parsed**. A missing/empty app
  secret is an operator error that raises loudly (logged 500) — never a soft 401
  that reads like a bad signature.
- The GET verification handshake echoes `hub.challenge` only when
  `hub.verify_token` matches the configured token under a constant-time compare.
- Meta's signature scheme carries no timestamp, so a captured request validates
  forever; the `wamid` dedupe window (48h default) plus HTTPS are the replay
  guards.
- A number's access token and PIN are its connection's, kept sealed by the platform. The
  token, the app secret and the verify token are `SecretStr` in the plugin — never in a
  repr, log line, or traceback; the plaintext is read only where a call to Meta or the
  HMAC needs it.
- The sign-up page is public and carries no secret: the app id and the sign-up configuration
  id are public values.
- The unauthenticated webhook route bounds its body read (1 MiB → 413) before any
  signature work.

## Limits

| Limit                                                    | Consequence                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| -------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| One pending question per `(phone_number_id, wa_id)` pair | A second concurrent `ask` over this channel fails loudly with `PendingReplyExistsError` while the first is unanswered/unexpired. The pair is released at once when the platform withdraws the first question (a cancel, a route's `cancel_expr`, or an erase of its thread, route or person); nothing is sent to the participant                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| Freeform sends need the 24h window                       | A freeform send (question, reply, media) outside the human's 24-hour session window is rejected by Meta (error 131047), synchronously as a delivery error or asynchronously as a `failed` status. A template is the only send Meta accepts outside the window. The reported `turn.reply_window` is read once per tool turn, so a turn that runs past `closes_at` may still see `open`; a client message whose `timestamp` is missing or unreadable opens no window and logs a warning                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| Single send attempt per part                             | A transient Cloud API outage fails the send instead of retrying (no idempotency key → a blind retry risks double-messaging). A multi-part media send that fails on the Nth part raises naming the wamids already delivered                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| Form schema is a flat object subset                      | A `form` ask's answer schema is a top-level `object` whose properties are `string`, `string`+`enum`, an **array of strings** (a multiple-choice field), `boolean`, `integer`, or `number`. The platform enforces this subset at ask-time, so nested objects, arrays of non-strings, and `oneOf`/`anyOf` are refused before the question is stored; the Flow mapping refuses them defensively too, and additionally rejects a property named `flow_token` — Meta reserves that key on the Flow response, so a field of that name is unanswerable on this channel. An **endpoint-driven** form additionally reserves the property names `tai42_event`, `tai42_field`, and `tai42_page` (its data-exchange event markers), any name spelled like another field's screen-data carrier (`<field>__init`, `__ds`, `__err`, `__invalid`, `__required`, `__val`, `__min`, `__max`, `__unavailable`, `__days`, `__when_<n>`), and any name spelled like a display slot's screen-data key (`slot_<slot>`), and refuses a form where a per-case control's name (`<field>__<n>`) is spelled like a property, another field's control, a marker, a carrier or a slot key, or is drawn by two fields |
| Template audio header unsupported                        | A `ChannelTemplate` maps `header_media` (image/video/document), `body_parameters`, and quick-reply/url `buttons` onto the template-message components. An **audio** `header_media` has no Cloud API template representation and is refused loudly (`ChannelInputError`); an audio interactive **header** on a notification is instead sent as its own message ahead of the interactive                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| No timestamp in Meta's signature scheme                  | Replay of a captured request validates forever for that body; `wamid` dedupe (48h default window) + HTTPS are the guards (a Meta protocol property)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |

## Development

From `plugins/channel-whatsapp` of a source checkout, install the package with its dev tools into the
repository's one environment, `.venv` at its root, and run the gates:

```bash
uv sync --locked
uv run --no-sync pytest -m "not integration" --cov --cov-report=term-missing
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync pyright
```

The live integration suite (`pytest -m integration`) sends real messages via the
WhatsApp API from the number `WHATSAPP_LIVE_PHONE_NUMBER_ID` with the token
`WHATSAPP_LIVE_ACCESS_TOKEN`. The form tests also need `WHATSAPP_LIVE_WABA_ID`, and the
endpoint-driven one `TAI_PUBLIC_BASE_URL`; the plugin's own settings are read as
`CHANNEL_WHATSAPP_*`. Without a variable it needs, a test fails naming it.

## License

Apache-2.0. See `LICENSE` and `NOTICE`.

## Correlation surface

Inbound answers resolve through the platform's shared inbound-answer ladder: the plugin exposes
its correlation store over the contract's `CorrelationStore` port (reserve / peek / release) plus
a transport ack, and the platform claims the answer in-process and owns the retry-in-place and
bridge arms.
