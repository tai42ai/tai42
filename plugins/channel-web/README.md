# tai42-channel-web

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

A **public web chat** channel plugin for the TAI ecosystem. It hosts a standalone
chat page for anonymous visitors, delivers an `ask` question into the page the
visitor is looking at, and bridges their reply back into the interactions store — so
an agent can talk to whoever opens the page, not only to people who already have an
account. It implements the `tai42_contract.channels.Channel` protocol and registers
under the name `"web"`. Unlike the vendor channels (WhatsApp, Telegram, Slack) it
carries **no vendor secret and needs no provider account**: the plugin is both the
chat surface and the transport, and a visitor's only credential is the session
cookie the page mints for them.

## The TAI ecosystem

TAI is an open-source runtime for MCP tools, agents, and workflows. A `Channel` is
"how a question reaches a human" — a pluggable deliverer the runtime resolves by
name when `ask` is called with `channel=...`. This package is one such
deliverer (public web chat); siblings back the same contract with WhatsApp,
Telegram, or Slack. This repo is this plugin's own full doc home, and the
documentation site covers the platform-level story:

- Interactions concept: https://docs.tai42.ai/concepts/interactions
- For channel authors (section of the interactions concept): https://docs.tai42.ai/concepts/interactions#for-channel-authors
- Plugin catalog: https://docs.tai42.ai/plugins

Its only tai-* dependencies are `tai42-contract` (the `Channel` protocol,
`ChannelDelivery`, `ChannelDeliveryError`, and the `tai42_app` handle) and
`tai42-kit[redis]` (`RedisClient`, `TaiBaseSettings`, and the settings cache). Beyond
those it depends on `starlette` and `pydantic` / `pydantic-settings`.

## Install

Requires **Python 3.13+**. Install from PyPI into the environment that runs the
server:

```bash
uv add tai42-channel-web
```

Or from source — clone this repo and add it as an editable dependency; the
`tai42-*` dependencies resolve in-tree from the workspace.

```bash
git clone https://github.com/tai42ai/tai42   # next to your app checkout
cd /path/to/your/app
uv add --editable ../tai42/plugins/channel-web
```

## Discovery

The runtime discovers the channel through the manifest's `channel_modules` key:

```yaml
channel_modules: ['tai42_channel_web.register']
```

At app load the runtime imports `register.py`, which fires the registrations as its
import side-effect: the `"web"` channel on `tai42_app.channels`, and — via the
`routes` import — the public `/api/channels/web` routes on `tai42_app.http`. A bare
`import tai42_channel_web` registers **nothing** — the package is library-safe; only
the register module carries the side-effect. The plugin contributes the entry-gate
and settings panels to a web route's drill-in in the Studio (studio-plugin item `web`); its
visitor surface is the public chat page it serves itself.

## The chat page

Create a web route (`channel: web`) with an identity, then send visitors to:

```
https://<your deployment>/api/channels/web/chat/<identity>
```

The page is served for any identity — a name with no web route behind it surfaces
as a friendly "this chat is not available" on the visitor's first message rather
than as a dead URL. The page itself is a plugin-rendered HTML shell around a built
bundle that ships inside the wheel (`src/tai42_channel_web/public/`); an unbuilt
bundle is a loud `500` naming the build step, never a blank page.

## Invite links

An invite link is the chat page URL with a `?tai_pair=<code>` query parameter carrying
a conversation pair code (`LINK-` followed by 8 `[A-Z0-9]` characters):

```
https://<your deployment>/api/channels/web/chat/<identity>?tai_pair=LINK-ABCD1234
```

On load the page submits that code **once**, as the visitor's first message —
exactly as if they had typed it, so the conversation bridge's intercept redeems it
— and then strips the `tai_pair` parameter from the URL, so a reload or a re-shared
link never resubmits it. Only a value that FULLY matches the code shape is acted
on; any other `tai_pair` value is ignored entirely — never submitted, never stripped,
never reflected back into the page — and the rest of the URL is left intact.
Because the session cookie is already minted by the navigation that served the
page, an invite re-pairs a returning visitor in a single load — the counterpart to
the cookie-bound identity in [Limits](#limits): a visitor who cleared cookies is a
new person until an invite (or a typed code) links them again.

## Link parameters

The chat page URL may carry arbitrary query parameters, and the platform captures
them with the visitor's session and delivers them to the turn. A route whose target
is a **tool** receives them on its payload under a `params` key — strings,
jq-reachable as `.params.<name>`:

```
https://<your deployment>/api/channels/web/chat/<identity>?topic=onboarding&ref=abc
```

- The parameters are captured on the navigation that serves the page and stored on
  the visitor's session registration; every later message's turn carries them, so a
  route's `start_expr` can read `.params.topic`.
- Bounds — a violation is refused as an HTML page, HTTP `400`, carrying
  `link_params_invalid` in its `<meta name="tai42-refusal-code">` and naming the
  first bound it broke: at most **16** parameters; each key matches
  `^[A-Za-z0-9_-]{1,64}$`; each value is at most **512** characters; the whole set
  serializes to at most **2048** bytes.
- Reserved names `tai_pair` (invite links) and `tai_entry` (the entry gate) are seen by
  the duplicate-key check (repeating one is refused too), then stripped, then the
  remaining bounds run — and they are never stored or delivered.
- A later navigation carrying non-empty params **replaces** the stored set (same
  session, same visitor id); a navigation with no params leaves the stored set
  untouched; a `session/rotate` mints a clean session with no params.
- Parameter values never appear in any log line.
- The `params` key is present on the payload **only** when the entry carried
  parameters, and is never merged into the payload root.

The platform never splices params into prompt text — that would be an injection
channel. They reach a turn only on the payload a route's `start_expr` reads, as
`.params.<name>`, on every target kind: a **tool** target's arguments, or an **agent**
or **session** target's input, are what that program builds from them. With no
`start_expr`, an agent or session turn reads the default input — the turn's messages and the
thread's missed lines as `unseen` — and never sees them.

When the visitor answers a pending question, the asker receives the session's params beside
the answer. The widget has no reply action, so a visitor message never quotes an earlier one
(the message door passes `reply_to_medium_message_id=None`).

### Params carry no trust

A link parameter is **transport, nothing more**. The platform carries, nests, caps,
and never logs it, but attaches **no** trust: no signature, no expiry, no
interpretation. A param is text anyone can put in a URL. A tool that must _trust_ a
value issues its **own** secret token, delivers it in the link, and checks it in its
**own** store — where expiry, single-use, and revocation live — from the tool the
route dispatches (gated in `start_expr` before the tool runs, or inside the tool
itself). The platform never verifies a param on the tool's behalf.

## Entry gate

A web route can be **gated**: the chat page is served only to a navigation that
carries a live entry code on `?tai_entry=<code>`. An ungated route is byte-identical
to an ungated deployment — the gate is opt-in per identity.

```
https://<your deployment>/api/channels/web/chat/<identity>?tai_entry=<code>
```

In the Studio, the entry-gate panel on a web route's drill-in reads and changes the
gate and mints and revokes codes. It shows only where the deployment lists
`tai42_channel_web` under `studio_plugins` (a marketplace install adds it); the gate
doors work by API and CLI either way.

Entry codes are **operator-minted**, multi-use, optionally expiring, revocable, and
**hashed at rest** — only a code's SHA-256 is stored; the raw code exists in flight
only, in the mint response and the visitor's URL. A code is
`secrets.token_urlsafe(16)`.

- The gate is checked **only where a session would be minted**: the page-door mint
  path and `session/rotate`. An existing valid session for the identity is admitted
  without a code — a session is an already-granted capability. Code expiry and
  revocation gate new entries; an admitted session lapses by its TTL.
- A missing, unknown, expired, or revoked code — or a throttled client — is refused
  with **one** HTML page, HTTP `403`, one wording, carrying `entry_refused` in its
  `<meta name="tai42-refusal-code">`. The five cases are indistinguishable: the gate
  is **no oracle** for whether a code exists.
- The navigation guard runs **before** the gate check, so a non-navigation is
  refused as `not_a_navigation` regardless of any code it presents — no response ever
  differs by code validity.
- Guessing is throttled per client bucket: `entry_attempts_per_window` wrong codes per
  `entry_throttle_window_seconds`, and at the cap every code is refused until the window
  passes. A right code counts nothing.
- Every page-door HTML response — the chat page and the refusal pages alike — carries
  `Referrer-Policy: no-referrer`, so a capability URL never leaks through the
  `Referer` header.

`session/rotate` on a gated identity requires the code too: its body takes an
optional `entry_code`, and a missing or dead one is refused `403` with an
`entry_refused` JSON error. The page bundle sends the URL's `tai_entry` value on
rotate when one is present.

### The gate admits a bearer, not a person

The gate says only **"someone holding a live code"** — never **who**. Forwarding the
link forwards entry: anyone who receives the URL enters. It is not identity; identity
remains the pairing's or the tool's own.

Revocation cuts new entries only. A visitor already admitted keeps their session for
the chat's `session_ttl_seconds` from the time they last opened the page; the operator has
no act that ends it sooner, and the visitor's own new conversation replaces it.

### Managing the gate

Four **authed** management doors administer a route's gate. Unlike the public visitor
routes below, these require the platform API key:

- `GET /api/channels/web/gates/{identity}` — the gate's state:
  `{"data": {"enabled": bool, "codes": [{"code_id": <sha256hex>, "label": str|null, "created_at": <iso>, "expires_at": <iso|null>}]}}`.
  Codes are listed by their hash; a raw code is never re-readable.
- `PUT /api/channels/web/gates/{identity}` — turn the gate on or off; body
  `{"enabled": bool}` → `{"data": {"enabled": bool}}`.
- `POST /api/channels/web/gates/{identity}/codes` — mint a code; body
  `{"label": str|null, "expires_at": <iso|null>}` →
  `{"data": {"code": <raw>, "code_id": <sha256hex>, "expires_at": <iso|null>}}`.
  The raw `code` is returned **once**, here, and never again.
- `DELETE /api/channels/web/gates/{identity}/codes/{code_id}` — revoke a code by its
  hash → `{"data": {"status": "revoked"}}`; an unknown id is a `404` envelope error.

The gate's flag and its codes are the `channel_web_gates` backup section; a restored route
comes back gated as it was. The section is
`{"version": 1, "gates": {identity: {"enabled": bool, "codes": [{"code_id", "label", "created_at", "expires_at"}]}}}`,
one entry per identity with the flag set or a live code; it holds no secret, since a code's
id is its hash. An import validates the whole section before it writes anything, then stores
each identity's flag and its codes, each code with the lifetime its `expires_at` leaves; a
code already past it is not written and is counted under `expired`. An identity whose gate
is already set — the flag or any code — is left as it is under the import mode `skip`, the
default, and counted under `skipped_existing`; under `overwrite` its flag and codes are
replaced.

## Reply texts

Every sentence a visitor reads that no sender wrote is a reply with a code. The conversation
route's `reply_texts` sets a code's text per language; a code it leaves unset draws its built-in
text. The channel declares its own codes in `reply_texts.py`, and
`tai conversations reply-codes --door channel:web` lists every code a web chat can draw.

| Moment                                           | Reply                                                                                                                                                                                                                                                                                                              |
| ------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| A request of the page is refused                 | `session_ended` (401), `wrong_site` (403), `not_listening` (404), `busy` (429, 503), `not_switched_on` (501), `too_long` (413), `not_sent` (400, 422), `failed` (any other status), `attachment_gone` and `entry_refused`; `{subject}` is `subject_message`, `subject_answer`, `subject_form` or `subject_request` |
| A request reaches no server                      | `network_error`                                                                                                                                                                                                                                                                                                    |
| An answer is refused                             | `answer_rejected`, or `answer_rejected_final` once no retry is left; `{reason}` is the one the door gives                                                                                                                                                                                                          |
| A question has ended                             | `question_unavailable`, `question_already_answered`, `question_closed`, `question_expired`                                                                                                                                                                                                                         |
| A form could not update itself                   | `form_update_failed`                                                                                                                                                                                                                                                                                               |
| A field's value does not fit                     | the `field_*` reply of the fault; the field's own `required` or `invalid` wording comes first                                                                                                                                                                                                                      |
| A form or question that cannot be drawn          | `form_malformed`                                                                                                                                                                                                                                                                                                   |
| A file is refused, fails or waits                | the `upload_*` replies and `attachments_limit`                                                                                                                                                                                                                                                                     |
| The conversation or a part of it cannot be shown | `unreachable`, `partly_unavailable`, `message_unavailable`                                                                                                                                                                                                                                                         |
| The message field is full                        | `message_too_long`                                                                                                                                                                                                                                                                                                 |
| The chat link opens a refusal page               | the `page_*_heading` and `page_*_text` pair of the refusal                                                                                                                                                                                                                                                         |

The chat page door resolves the replies once per load and hands them to the widget as the `#root`
element's `data-words`, so an open page draws a changed text after a reload. A visitor with a
session reads them in the conversation's language; before a session, the browser's
`Accept-Language` picks it. The `<title>` of the chat page is one of the
[chat's own settings](#a-chats-own-settings), and the page served with no store is
`CHANNEL_WEB_STORE_OFF_TITLE` / `CHANNEL_WEB_STORE_OFF_TEXT`.

## A chat's own settings

A web route can set its own value of these settings, keyed by its identity like the gate:
`page_title`, `session_ttl_seconds`, `transcript_ttl_seconds`, `transcript_max_entries`,
`max_answer_retries` and `max_attachments_per_message`, each the member of `WebSettings` of
that name, and `media`, the byte caps and accepted types of its visitors' uploads, each the
`MEDIA_INGEST_*` setting of that name. Each keeps its setting's constraints. A set
value wins, above or below the installation's; a member left unset has the installation's
value (see [Configuration](#configuration)). A chat that sets its `document_mime_allowlist` and leaves
`document_none_sniff_mime_allowlist` unset has the installation's types of the second that are on its own list.

Three **authed** doors manage a route's settings (the Studio's **Settings** panel on a web
route's drill-in drives them):

- `GET /api/channels/web/settings/{identity}` — the set members alone, `{"data": {...}}`;
  `404` when none are set.
- `PUT /api/channels/web/settings/{identity}` — replace the whole settings object with the
  body and answer what is now stored. A refused body is a `422` naming every
  refusal, each at its declared member path and never with the value sent
  (`invalid request body: <member>: <reason>; …`), and so are media lists that break a rule of the media settings beside
  the installation's; a body that sets nothing is refused too, and `DELETE` goes back to the
  installation's values.
- `DELETE /api/channels/web/settings/{identity}` — clear them →
  `{"data": {"status": "cleared"}}`; `404` when none are set.

The settings are part of the platform backup as the `channel_web_settings` section
(`{"version": 1, "settings": {identity: settings}}`), and an import validates
the whole section before it writes anything. Settings already set are left as they are under
the import mode `skip`, the default, and replaced under `overwrite`.

## Configuration

Settings are read from the `CHANNEL_WEB_` environment group (see `WebSettings` /
`WebRedisSettings`). They are the installation's values; a chat may set
[its own](#a-chats-own-settings) of some. There are no credentials:

| Env var                                     | Required                                                            | Meaning                                                                                                                                                                                      |
| ------------------------------------------- | ------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `CHANNEL_WEB_REDIS_URL`                     | yes                                                                 | The plugin-owned Redis store: the chats, and each route's [entry gate](#entry-gate), entry codes and own settings. Clearing it opens every gated page. Falls back to `TAI_DEFAULT_REDIS_URL` |
| `CHANNEL_WEB_REDIS_MAX_CONNECTIONS` …       | no                                                                  | The rest of the kit `RedisConnectionSettings` fields, same names under this prefix                                                                                                           |
| `CHANNEL_WEB_PAGE_TITLE`                    | no (`Chat`)                                                         | The chat page's `<title>`                                                                                                                                                                    |
| `CHANNEL_WEB_STORE_OFF_TITLE`               | no (`Chat is unavailable`)                                          | The heading of the page the chat page door serves while no store is configured                                                                                                               |
| `CHANNEL_WEB_STORE_OFF_TEXT`                | no (`This chat is not switched on. Please contact the site owner.`) | The sentence of that page                                                                                                                                                                    |
| `CHANNEL_WEB_SESSION_TTL_SECONDS`           | no (2592000)                                                        | Lifetime of the session cookie, set when the page loads, and of its server-side registration, renewed by every door that resolves it.                                                        |
| `CHANNEL_WEB_SESSION_PENDING_TTL_SECONDS`   | no (600)                                                            | Lifetime a _freshly minted_ registration gets until its cookie first comes back; then it is promoted to the full TTL                                                                         |
| `CHANNEL_WEB_SESSION_COOKIE_SECURE`         | no (true)                                                           | `Secure` on that cookie, and with it the cookie's name and `Path` (see [Sessions](#sessions)); set false ONLY for a plain-http dev/e2e origin                                                |
| `CHANNEL_WEB_MAX_BODY_BYTES`                | no (65536)                                                          | Bounded-read cap on the JSON POST doors; over-cap is a `413`                                                                                                                                 |
| `CHANNEL_WEB_MAX_ATTACHMENTS_PER_MESSAGE`   | no (10)                                                             | Most attachments one visitor message may carry; over is a `422`. The size limits are the `MEDIA_INGEST_*` settings, or the [chat's own](#a-chats-own-settings)                               |
| `CHANNEL_WEB_MAX_STREAMS_PER_VISITOR`       | no (4)                                                              | Concurrent SSE streams one visitor may hold; over is a `503`                                                                                                                                 |
| `CHANNEL_WEB_MAX_STREAMS_TOTAL`             | no (500)                                                            | Concurrent SSE streams this process may hold, across all visitors                                                                                                                            |
| `CHANNEL_WEB_MAX_ANSWER_RETRIES`            | no (5)                                                              | How many times a visitor may re-answer one question after an answer that was refused or failed                                                                                               |
| `CHANNEL_WEB_TRANSCRIPT_MAX_ENTRIES`        | no (1000)                                                           | Exact XADD `MAXLEN` cap on a conversation's replay stream                                                                                                                                    |
| `CHANNEL_WEB_TRANSCRIPT_TTL_SECONDS`        | no (2592000)                                                        | Idle-transcript TTL, refreshed on every append                                                                                                                                               |
| `CHANNEL_WEB_BACKLOG_BATCH_ENTRIES`         | no (200)                                                            | Transcript entries read per page when a stream replays its backlog                                                                                                                           |
| `CHANNEL_WEB_KEEPALIVE_SECONDS`             | no (15)                                                             | SSE keepalive cadence and the live-tail block window. The page counts a stream silent for three of these as lost and reconnects.                                                             |
| `CHANNEL_WEB_BLOCKING_GRACE_SECONDS`        | no (5.0)                                                            | Grace added to the tail's outer `wait_for`; a stalled Redis XREAD then raises loudly                                                                                                         |
| `CHANNEL_WEB_ENTRY_ATTEMPTS_PER_WINDOW`     | no (10)                                                             | [Entry gate](#entry-gate): wrong entry codes one client bucket may present per throttle window; at the cap every code is refused until the window passes                                     |
| `CHANNEL_WEB_ENTRY_THROTTLE_WINDOW_SECONDS` | no (300)                                                            | [Entry gate](#entry-gate): the throttle window, seconds                                                                                                                                      |

Flood control on these public routes is the app-level rate limiter's; the plugin
declares the budgets on its routes. The chat doors (page, assets, stream, session
rotate, messages, message reactions, forms, answer, react) charge the `channels_web`
family at 120 requests a minute and 30 per 10 s; the upload door charges `channels_web_uploads` at
20 and 5. The families are declared, so they hold whatever mount base the plugin is
installed under. An operator tunes either field by field
(`TAI_RATE_LIMIT_FAMILIES__CHANNELS_WEB__LIMIT` / `__BURST` / `__ENABLED`, and the
same under `CHANNELS_WEB_UPLOADS`), callers are bucketed with
`TAI_RATE_LIMIT_TRUSTED_PROXIES` behind a reverse proxy, and the operator's ingress
bounds what reaches the platform at all. What the plugin bounds is the one
resource it owns — the dedicated store connection an open SSE stream pins, capped
per visitor and per process — and it reads no client address to do it.

## Sessions

A visitor is anonymous, and their session is **two** ids, minted and registered
together when they open the chat page:

- a **secret token** (`secrets.token_urlsafe`, ≥128 bits) in the visitor session
  cookie — `HttpOnly`, `SameSite=Lax`. This is the bearer capability and nothing
  else;
- a **visitor id**, a separate opaque non-secret id the token is registered against
  server-side (`channel:web:session:{token}` in the plugin's Redis). **That** is the
  conversation address (`client_address`), the transcript key, and what an
  `ask` names as its recipient.

`SESSION_COOKIE_SECURE` decides the cookie's name, `Path` and `Secure` flag
together, because a browser honours the `__Host-` prefix only on a cookie that is
`Secure`, at `Path=/`, and carries no `Domain` — and in exchange no sibling host of
this origin can plant or overwrite it. So a Secure deployment (the default) mints
`__Host-tai_web_session.<id>` at `/`, and a plain-http one (dev / e2e), which can satisfy
none of the three conditions, mints the bare `tai_web_session.<id>` scoped to
`/api/channels/web`, where the page, its assets and the chat doors all live. `<id>` is the
chat's own: the first sixteen hex characters of the SHA-256 of its identity, so each chat
has its own cookie. The two forms are never accepted interchangeably: the mode decides one,
and a cookie under the other is not this deployment's.

Every door reads the cookie of the chat its request names — the page and the upload by
their path, the stream by its query, every other door by the `identity` of its body — and
resolves it through the registration. The conversation address is the registered visitor id — never the
cookie value, and never a body or query value. A token with
no registration behind it is not a session: an invented cookie opens no conversation
(so it cannot mint a fresh address past the bridge's per-address turn caps), and a
planted one is replaced rather than adopted when the page loads. Resolving a session
renews the registration's TTL; the cookie's `Max-Age` is set when the page loads. A
visitor with no session gets `401` + `"code": "session_missing"`, which the page answers by
re-opening the chat URL.

A session is a capability on **one web route**. The registration records the
identity it was minted on, and a door presented with it on any other identity
refuses exactly as it refuses an unknown token — the same `401` +
`"code": "session_missing"`, so no session can be probed for which route it belongs
to. One browser holding sessions for two routes therefore holds two separate
conversations: a mint, a page load or a new conversation in one chat writes that chat's
cookie alone.

A _freshly minted_ registration only lives `SESSION_PENDING_TTL_SECONDS`; the first
time its cookie comes back it is promoted to the chat's full `session_ttl_seconds`. A
cookie-less GET loop therefore leaves minute-lived keys behind, not one full-length
registration per request. Minting is guarded once more: the page mints only for a
top-level navigation (`Sec-Fetch-Dest: document`, tolerating browsers that omit it),
so a cross-site subresource cannot overwrite a live visitor's cookie.

`POST /api/channels/web/session/rotate` deletes that chat's old registration and mints a
fresh token + visitor id for the web route its body names — the page's "new
conversation". The old token can never address the old conversation again; that
transcript is untouched and ages out on its own TTL.

## Doors

Every route here is public (`authed=False`); the visitor's session cookie is the only
credential, and no door takes a conversation address from a body or query value.
Every door that names an identity serves it only when the caller's session was
minted on that same web route, and answers a foreign one exactly as it answers an
unknown token. A door that takes a JSON body checks its shape before it looks for the
session, so a malformed one is answered `400`, `413` or `422` whether or not there is a
session. The upload door names its chat in its path and looks for the session before it
reads the body.

- `GET /api/channels/web/chat/{identity}` — the chat page: the HTML shell plus the
  built bundle's hashed `<link>`/`<script>` tags. Mints and registers a session for
  this route whenever the cookie resolves to none, or to one minted on another route
  — a navigation only, else `403` + `"code": "not_a_navigation"`. On a gated route
  the mint additionally requires a live entry code (see [Entry gate](#entry-gate)),
  and the query string's [link parameters](#link-parameters) are captured with the
  session. Carries a strict CSP (`default-src 'none'`,
  `script-src 'self'`, `connect-src 'self'`, `font-src 'self'`,
  `img-src 'self' data: https:` for agent-sent media-card images and
  `media-src 'self' https:` for their native `<video>`/`<audio>` players, no framing,
  no inline script; `style-src` admits `'unsafe-inline'` because the bundled
  design-system overlays inject a `<style>` element for their scroll lock).

  This door is reached by **navigating** to it, so it never answers JSON: every
  refusal — `403 not_a_navigation`, `403 entry_refused` (a gated route with no live
  code, or a throttled client), `400 link_params_invalid` (params over a bound),
  `501` with no store configured, `500` with no usable bundle — is a minimal HTML
  page, with the status unchanged, and the machine-readable code carried in a
  `<meta name="tai42-refusal-code">` by every refusal that has one. The `500` has
  none: it is a server fault with no JSON counterpart and nothing the page could do
  differently for. Every response from this door — the chat page and the refusal
  pages alike — carries `Referrer-Policy: no-referrer`, so a capability URL in the
  query string never leaks through the `Referer` header. Those pages link, run and
  style nothing, under their own
  `default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'`.

- `GET /api/channels/web/assets/{file}` — one file of that bundle. Only names listed
  in the build manifest's integrity map are served (exact-name lookup, explicit
  content-type map, `immutable` caching); anything else is a `404`.
- `POST /api/channels/web/messages` — body `{identity, text}`, optionally
  `client_message_id` → `{message_id, visitor_id}`, `visitor_id` the conversation the
  message entered. The message is bridged through
  `conversations.accept` (channel `"web"`, `our_identity = identity`,
  `client_address = <visitor id>`) and, on success, appended to the visitor's
  transcript so their own stream replays it. The `message_id` in the reply is the id
  the visitor's own `chat.message` frame carries on their stream, so a page that
  drew the message optimistically can match the two. An identity the caller's session
  was not minted on → `401`; unroutable identity → `404`; blank text or a body that
  is not valid JSON → `400`; a missing or unusable identity, an over-long text or a malformed
  `client_message_id` → `422`; an over-cap body → `413`; a full thread queue →
  `503`.

  `client_message_id` is the page's **retry key**: an opaque
  `^[A-Za-z0-9_-]{8,64}$` string the browser keeps for one composed message. A POST
  that succeeded server-side but whose response never arrived is re-sent with the
  same key; the door derives the bridge's `provider_message_id` from that key _and_
  the conversation it goes into (`identity` + the caller's own visitor id), and the
  bridge — idempotent on `(channel, provider_message_id)` — returns the first
  attempt's `message_id` rather than starting a second turn. Omit it and every POST
  mints a fresh id, so every POST is its own turn. Scoping to the whole conversation
  is what stops one visitor from reaching into another's dedup space _and_ one web
  route's turn from answering a message sent to a different one (the bridge dedups
  identity-blind); neither half is the caller's to choose. The key is echoed back on
  the visitor's own transcript frame as `client_message_id`, so a page that lost a
  response can retire the optimistic bubble it drew when the replay arrives; the
  field is absent from every frame whose sender sent no key. That frame also carries
  `medium_message_id`, the id a reaction put on the visitor's message names it by.

- `POST /api/channels/web/messages/{message_id}/reaction` — body `{identity, emoji,
removed}` → `{reacted: true, visitor_id}`, `visitor_id` the conversation the reaction
  entered; the visitor puts an emoji on a message of their own conversation, or takes it
  off. `message_id` is the `id` of the agent's entry on the
  stream. The door mints an `event_id` for each POST and hands the reaction to
  `conversations.accept_reaction`, which runs it as a conversation event of kind
  `reaction`, never as a message; once that returned, a `chat.message_reaction` frame is
  appended to the visitor's transcript, so a refused reaction never shows. An emoji is taken
  as it comes: any non-blank text. Unroutable identity, or a conversation with no message
  yet → `404` (a reaction starts none); a body that is not valid JSON → `400`; an `identity`,
  `emoji` or `removed` that is missing or unusable, a blank emoji among them → `422`; an over-cap
  body → `413`; reactions over the route's hourly limit, or a full thread queue → `503`. Reactions
  are counted apart from messages, on the same network client bucket. A form's mid-form
  reaction is another door (`/questions/{interaction_id}/react`, below).
- `GET /api/channels/web/stream?identity=<id>` — the SSE feed of the session's own
  conversation, keyed by `(identity, visitor id)`: the transcript backlog, a
  `chat.backlog_done` marker, then a live tail of `chat.message` / `chat.media` /
  `chat.form` / `chat.question` / `chat.answered` / `chat.settled` /
  `chat.message_reaction` / `chat.working` frames with keepalive comments; a transcript
  entry that cannot be read is sent as a `chat.unavailable` placeholder in its place. The
  response names the conversation it streams in `X-Tai-Visitor-Id` and its keepalive cadence
  in `X-Tai-Keepalive-Seconds`; a page whose send or reaction entered another
  conversation than its stream's reopens the stream there. A missing or unusable `identity`
  → `400`; an `identity` the caller's session was not minted on → `401`; past a
  concurrent-stream cap → `503`, whose message names which ceiling was hit (this
  session's or the whole server's).
- `POST /api/channels/web/questions/{interaction_id}/answer` — body `{identity, answer}` →
  `{status: "answered"}`. The answer is one FINITE scalar (a `text` / `confirm` /
  `select` answer) or a JSON object (a `form` answer, bounded by its serialized UTF-8
  size — at most 32 KiB — rather than the scalar character cap): `400` for a body that
  is not valid JSON or carries no `answer`, `413` over the body cap, `422` for a missing or
  unusable identity or a value that is neither scalar nor object, an over-long string, a non-finite
  number, or a form object over its byte cap or carrying a non-finite number
  (`Infinity`/`NaN` would persist an unparseable transcript frame). The platform's claim
  stays authoritative on the answer's format and schema match. The
  pending record must belong to the caller's own conversation — both its web route identity
  and its address (a foreign one is reported as not found, never as
  "exists, but not yours"); the answer is then claimed in-process, in the deployment that
  holds the question (`tai42_app.channels.claim_answer`), and a `chat.answered` frame
  appended on success. No request goes to the interactions callback door, whose rate limit
  counts only the outside holders of a question's link. For a question asked as sensitive,
  the `chat.answered` frame records that the question was answered and carries no
  answer. An answer that loses to another end → `409`, no `chat.answered` frame (the
  recorded answer is not this visitor's) and a `chat.settled` frame for that end, its
  `"code"` naming it: `already_answered` (answered elsewhere) or `question_closed`
  (withdrawn, or no longer taking an answer); one whose deadline passed before it landed →
  `409` with `"code": "question_expired"` and no frame (the card lapses on its own clock). A
  question the caller may not act on — unknown, ended, or another conversation's — is the
  question doors' one not-found, `404` with `"code": "question_gone"`, which tells no cause.
  An answer that does not fit the question → `400` with `"code": "answer_refused"`, and
  the record is put back so the visitor can re-answer — up to the chat's `max_answer_retries`
  re-answers after an answer that was refused or failed; past that the door answers `400`
  with `"code": "answer_retries_spent"` before claiming anything, and the question stays
  until it ends or expires. Both carry `"reason"`: an `answer_refused` the claim's own
  sentence, which the widget fills into `answer_rejected` as `{reason}`, an
  `answer_retries_spent` the conversation's `no_reason_final`, filled into
  `answer_rejected_final`. An answer whose submit check failed to run, or whose claim
  raised, puts the record back and answers `500`. A question that ended while its answer was
  refused or failed answers the `409` of that end instead. Before the claim, the record's stored
  callback URL, which carries the question's ticket, is pinned against the platform's
  callback prefix (`tai42_app.interactions.callback_url_prefix()`); a record outside
  it, or a deployment with no `TAI_PUBLIC_BASE_URL`, is refused — an `ERROR`
  log names the interaction, reason and host (never the URL), the record is
  not put back, nothing is claimed, and the door answers `500`. The session's link
  params ride the answer and an over-bound set is refused `422` before the claim.
- `POST /api/channels/web/questions/{interaction_id}/react` — body
  `{identity, event, values}` → the form update; a mid-form reaction of an open form
  question, made in-process (`tai42_app.channels.react`). The record must belong to the
  caller's own conversation, its stored callback URL is pinned as the answer door pins it,
  and it is read, never claimed: a reaction leaves the question open. A body with
  no `event` or no `values` → `400`; a missing or unusable identity, an `event` that is not
  an object with a non-blank `kind`, `values` that are not an object, or either over the
  form answer's bound → `422`. A question that is no longer open is
  the question doors' one not-found (`question_gone`); an event or values the form does not
  take answer `400` with the platform's own sentence as `"error"` and again as `"reason"`,
  which the widget fills into `form_update_failed`; a failed handler answers `500` with no
  `"reason"`, and the widget draws `form_update_failed` without one.
- `POST /api/channels/web/forms/{token}` — body `{identity, values}`, optionally
  `client_message_id` → `{message_id, visitor_id}`, `visitor_id` the conversation the
  message entered; submit an ask-less form card (a `chat.form`
  transcript entry). The token names the card's stored record — key
  `channel:web:form:{token}`, holding the transcript pair, the form's schema, its
  prompt and its time zone, written by `notify` with a TTL of the chat's transcript TTL, so a card is
  submittable exactly as long as it can replay. The record must belong to the
  caller's own conversation; a foreign, expired and never-minted token all answer
  ONE uniform `404` (no oracle). `values` must be a non-empty JSON object passing
  the same transport bound as a form answer (finite numbers, at most 32 KiB
  serialized) and is **never validated against the form's schema** — participant-shaped
  data, bridged as the turn's structured `form` with each time in one spelling (`09:30`, a
  `date-time` with its offset), every other value as it came, while the door renders the
  `label: value` text every consumer sees from the STORED schema's titles
  (server-trusted labels; client values are untrusted data). The record is READ,
  never claimed: a form may be submitted repeatedly, each submission its own participant
  message — the same settle model as the option chips. `client_message_id` is the
  messages door's retry key, same derivation, same echo. Refusals map as the
  messages door's: `401` no/foreign session, `400` unparseable JSON, `413` over the
  body cap, `422` a missing or unusable identity, malformed values or retry key, `404` unroutable
  identity, `503` full thread queue.
- `POST /api/channels/web/session/rotate` — body `{identity}`, optionally
  `entry_code` → `{status: "rotated"}`; unregisters the old session of the web route the
  body names and sets a freshly minted cookie bound to that route, with no link
  parameters. No session is required to rotate — anyone may open any route's chat
  page and be minted one there. On a [gated](#entry-gate) identity a rotate carrying
  a missing or dead `entry_code` is refused `403` + `"code": "entry_refused"`.

Every door but the assets door needs the store, and answers `501` +
`"code": "web_transcript_store_off"` when none is configured — without one there is
nowhere to register a session, so nothing downstream can work.

Success bodies are `{"data": {...}}`; failures are `{"error": "<message>"}`, plus a
`"code"` on the ones a caller must tell apart from the status alone:
`session_missing` (401), `origin_mismatch` (403), `not_a_navigation` (403),
`entry_refused` (403, the rotate door on a gated identity), `answer_refused` and
`answer_retries_spent` (400, the answer door), `already_answered`, `question_closed` and
`question_expired` (409, the answer door), `question_gone` (404, the answer and form
reaction doors) and `web_transcript_store_off` (501). The chat page door is the exception — its caller is
a browser navigation, so it answers those refusals as HTML pages (above).

The gate's and the settings' management doors are authed, and listed under
[Managing the gate](#managing-the-gate) and [A chat's own settings](#a-chats-own-settings).

## How a delivery is addressed

`ChannelDelivery` carries no sender identity, so a web `ask` names its target
as `recipient = "<identity>:<visitor-id>"` — the channel splits it back into the
transcript pair (on the LAST colon: a visitor id is urlsafe-minted and therefore
colon-free) and stores both in the pending-question record so the later
`chat.answered` frame lands on the same stream. A `notify` takes either shape: the
conversation bridge sets `sender_identity` (the web route identity) and a bare
visitor-id `recipient`; `notify_user` never sets `sender_identity` (that field is
the bridge's), so its `recipient` carries the same `"<identity>:<visitor-id>"`
composite a delivery uses. A composite that is not of that shape raises
`ChannelDeliveryError`. All five answer formats (`text` / `confirm` / `select` /
`form` / `external`) are delivered as transcript entries the page renders as widgets;
the `form` entry carries the interaction's answer schema, which the page renders as a
schema-driven form widget (the visitor's answer posts back as a JSON object through
this plugin's own answer door) — a field's **second line** (its schema `description`)
drawn as a hint under the field, and a per-send option's **second line** (its
`description`) shown with the option; a `format: date-time` field is the browser's own
date and time picker and answers with the browser's offset — and only the `external` entry carries the
interaction's `callback_url`, because only its widget opens one. A `notify` also carries
the full rich-card vocabulary, appended as one `chat.media` entry the page renders as a card:
media items rendered by kind (an `image` inline, a `document` as a download card labelled by
its `filename`, a `video`/`audio` as a native player, a `link` as a safe outbound anchor,
each optionally captioned); a flat interactive option list
(at most 10) of typed **reply** chips (a tap sends the reply's text as an ordinary visitor
message, and its authored `id`, when set, rides the send as `params.reply_id`; an optional
`description` is a secondary line) and **link** actions (a button-styled anchor that opens the
url in a new tab and submits nothing); the sectioned alternative `sections` (titled groups of
reply rows); a media `header` above the body and a muted `footer` beneath it; and a `location`
rendered as a map-pin element (readable coordinates/name/address + an OpenStreetMap link built
from the coordinates alone — no external tiles, CSP-safe). The channel declares
`supports_media_notifications`, `supports_interactive_notifications`,
`supports_location_notifications` and `supports_form_notifications` — it renders everything.
A `notify` carrying a `schema` (an **ask-less form**) lands as one `chat.form` entry: the
message is the form's prompt, the schema is the fillable widget (media and a location may ride
the same card; options/sections are impossible beside a schema by contract), and the frame
carries a server-minted submission token —
`uuid4().hex`, stored under `channel:web:form:{token}` for the chat's transcript TTL — naming
the form door the submission posts back through. Unlike a question the card has no
deadline and no answered state: it settles like the option chips — a local "Sent" badge
for the page session, fillable again on a backlog replay, resubmittable at will (each
submission is its own participant message), inert on a locked session, and an expired token's
`404` renders as an inline "no longer available" line. A picture this deployment serves
reaches the page as its served reference and is drawn under the root the page was served at.
A template notification is refused loudly — a template is a vendor construct this channel does not send.

The channel declares `supports_message_reactions`. Its `react_to_message` puts an emoji on the
visitor's own message: it resolves the pair as a `notify` does and appends one
`chat.message_reaction` frame, `{id, ts, message_id, direction, emoji, removed}`, with
`direction` `out` and `message_id` the message's `medium_message_id`. A visitor's own reaction is
the same frame with `direction` `in`. The page draws the emoji on each message from these
frames, in order; one whose message it does not hold draws nothing.

## Security

- The cookie token's unguessability IS the capability: holding the cookie is holding
  the conversation. It is minted from a CSPRNG at ≥128 bits, kept `HttpOnly` (page
  script never reads it), and accepted back only in the minted alphabet and length —
  and then only when a server-side registration stands behind it.
- The token and the address are different ids. The address is what the bridge, the
  transcript keys, and the operator plane publish, so reading one grants nothing;
  the token is never published anywhere.
- The conversation `client_address` is always the registered visitor id, never a
  client-supplied value — one visitor's stream can only ever be their own
  conversation, and a question is answerable only from the conversation it was asked
  in.
- A session is bound to the web route it was minted on, and every door refuses a
  session presented on another route exactly as it refuses an unknown token. A
  stolen cookie is therefore good for one route only, and the refusal never says
  which one it is good for.
- On a Secure deployment the cookie carries the `__Host-` prefix, so no sibling host
  sharing this registrable domain can plant or overwrite a visitor's session.
- CSRF posture: two independent legs, each of which refuses a cross-site POST on its
  own — `SameSite=Lax` withholds the session cookie from it (the door then resolves
  no session and answers `401`), and an `Origin` check on every POST door refuses the
  mismatched origin a browser attaches to every cross-site POST (`403`). The JSON
  body is not a third leg: a cross-site form can post a JSON-shaped body with
  `enctype="text/plain"`, and no door checks `Content-Type`.
  Behind a proxy the `Origin` check compares
  against `X-Forwarded-Proto` / `X-Forwarded-Host` when they are set. Those headers
  are read with no trusted-proxy check; a browser can only attach them on a
  preflighted cross-origin fetch,
  which these doors — returning no CORS headers — refuse at the preflight. The mint
  path additionally requires a top-level navigation, so a cross-site subresource
  cannot overwrite a live session cookie.
- Every door that takes a JSON body reads it bounded (`MAX_BODY_BYTES`, actual bytes,
  never a declared `Content-Length`) and refuses an over-cap one with `413`,
  never a truncation. An `ask` callback ticket never reaches the browser except
  for the `external` widget that must open it.
- The page's CSP admits scripts, stylesheets, fonts, and connections from its own
  origin only, forbids framing, and the assets door serves only integrity-listed
  files with an explicit content-type (never `text/html`). Its `img-src` admits `https:`
  so a media card renders an agent-sent image from an absolute https source; an `http:`
  image is refused, matching the contract's https-only rule. A picture this deployment
  serves reaches the page as its served reference and is drawn under the root the page was
  served at, which `'self'` admits. Inline STYLE is admitted (the bundled overlays inject
  one `<style>` element for their scroll lock); inline script is not, so an injected string still has no way to run.
- Rendering a remote card image makes the visitor's browser fetch it, which reveals the
  visitor's IP address and request timing to the image host (the page sends no `Referer`).
- The transcript is a plugin-owned Redis stream with a bounded `MAXLEN` and a
  refreshed TTL; the durable record of a turn lives in the conversation bridge.
- Every transcript frame is `json.dumps`'d, so a newline or `data:` sequence in a
  message body cannot inject an extra SSE frame.
- Flood control is **not** this plugin's. Abuse control on these public routes belongs
  to the platform's public-route rate limiter, which throttles the whole
  `/api/channels/web/*` family per caller ahead of them, and to the operator's ingress.
  What the plugin bounds is the one resource it owns: an open SSE stream pins a
  dedicated store connection for its whole life, so the stream door caps concurrent
  streams per visitor and per process (a loud `503` over either). Behind those, the
  conversation bridge's per-address turn cap bounds LLM spend — and because a visitor
  mints and rotates their own visitor id, the doors that start a turn key that cap on the
  request's network client bucket (the same value the public-route limiter derives), not
  on the resettable visitor id.
- An answer that did not land — refused or failed — puts the question back, however often,
  so every end still reaches the card; the visitor may re-answer it only
  the chat's `max_answer_retries` times, checked before the claim. What the visitor is told of a
  refusal is the platform's own sentence, and of an answer that lost to another end this
  plugin's own line keyed by its code (`already_answered`, `question_closed`,
  `question_expired`).

## Limits

| Limit                        | Consequence                                                                                                                                                                                                                                                                                                                                                                                                              |
| ---------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| No default recipient         | A web ask must name its target; a recipientless `deliver`/`notify` raises `ChannelDeliveryError`                                                                                                                                                                                                                                                                                                                         |
| Media cards + option lists   | A `notify` carries text + media items, each optionally captioned — an image inline (an absolute https source, or a picture this deployment serves), an outbound link — and a tappable option list (at most 10 options), as one `chat.media` card; a link item is a safe card link element, not folded body text; a template notification is refused loudly (a template is a vendor construct this channel does not send) |
| Bounded replay               | The transcript keeps the chat's `transcript_max_entries` newest entries; older ones are trimmed (the bridge holds the durable record)                                                                                                                                                                                                                                                                                    |
| Single claim attempt         | An answer whose claim failed restores the pending question so the visitor can retry; the door never blind-retries the claim                                                                                                                                                                                                                                                                                              |
| Bounded re-answering         | One question may be re-answered at most the chat's `max_answer_retries` times; after that the door refuses its answers before the claim, and the question stays until it ends or expires                                                                                                                                                                                                                                 |
| Cookie-bound conversation    | A visitor who clears cookies (or opens another browser) starts a new conversation; there is no account to resume from — an invite link (`?tai_pair=`) re-pairs them in one load                                                                                                                                                                                                                                          |
| Invite links                 | The chat URL accepts `?tai_pair=<LINK-code>`; the page submits it once as the first message and strips it. A `tai_pair` value that is not a well-formed code is ignored                                                                                                                                                                                                                                                  |
| Link parameters              | The chat URL's query params are captured and delivered to a **tool** target under `params` (jq-reachable); over a bound (16 / key 64 / value 512 / 2KB) is a refused page. `tai_pair`/`tai_entry` are reserved. The platform attaches no trust — a tool checks its own token in its own store                                                                                                                            |
| Entry gate                   | A route can require a live `?tai_entry=` code to serve its page; refusal is uniform (no oracle) and guess-throttled. The gate admits a code-**bearer**, not a person; revocation cuts new entries only                                                                                                                                                                                                                   |
| One route per session        | A session serves the web route it was minted on; a visitor who opens a second route's chat page holds a second, separate conversation                                                                                                                                                                                                                                                                                    |
| No plugin-side flood control | Abuse control on these public routes is the platform limiter's and the operator's ingress; the plugin caps only concurrent SSE streams                                                                                                                                                                                                                                                                                   |
| Store required               | Every door but the assets door refuses `501` without `CHANNEL_WEB_REDIS_URL` — a session cannot be registered, so nothing downstream can work                                                                                                                                                                                                                                                                            |
| Per-process stream cap       | `MAX_STREAMS_TOTAL` is counted per worker, so a multi-worker deployment admits that many streams per worker                                                                                                                                                                                                                                                                                                              |

## Development

```bash
uv sync --locked
uv run --no-sync pytest --cov --cov-report=term-missing
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync pyright
```

### The chat page front-end

The page's source lives in `public-src/` (React + `@tai42/studio-sdk`, TypeScript).
`pnpm build` regenerates `src/tai42_channel_web/public/` — the content-hashed
bundle, its stylesheet, its webfonts, and `public-manifest.json` — and that output
is **committed**, because the wheel ships it and the doors serve it. The bundle is
SELF-CONTAINED: React and the design system are compiled in, so the page needs no
import map and loads nothing from anywhere else.

```bash
pnpm install
pnpm build         # regenerates src/tai42_channel_web/public/
pnpm typecheck
pnpm test         # vitest + v8 coverage thresholds
pnpm format:check
```

`tests/test_public_dist.py` re-hashes the committed bundle against its manifest, so
a bundle whose bytes and declared SRI digests have drifted apart fails before it can
ship a page the browser refuses to load. Freshness — a source edit that was never
rebuilt — is CI's job: it rebuilds `src/tai42_channel_web/public/` and diffs the
result against the commit.

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
