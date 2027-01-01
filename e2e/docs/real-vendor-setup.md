# Real-vendor setup

Selecting a service with `TAI_E2E_REAL=<service>` swaps its mock for the live
vendor. Most of that is env-only — the harness fills the credentials from the
filled `REAL_E2E_CREDENTIALS.env`. But some vendors need a dashboard
registration the harness cannot perform: an inbound webhook, a redirect URI, an
org hook. This is the operator checklist for those — one section per real leg
that has a manual step, plus the outbound-only legs that have none.

Read `REAL_E2E_CREDENTIALS.env.example` alongside this file: it is the source of
truth for every template var named below. The loop is always template → dashboard
→ run.

## What real-select does to the mock legs

Not every seam is asserted the same way when it goes real. Many seams have a leg
that reads outbound traffic off an in-process stub (scripted `llm_stub`,
`FakeStripe`, `FakeTwilio`, `FakeWhatsApp`, `FakeSlack`, `FakeTelegram`,
`FixturePackageIndex`, the fixture connector client_ids). Each such test declares
the leg it is with `@pytest.mark.leg("mock", <seam>)` (a spec parametrized across
channels declares it per channel), and a real leg declares `leg("real", <seam>)`.
The harness checks every declared seam against the `TAI_E2E_REAL` vocabulary and
**leaves out of the run** each leg the selection does not run — a mock leg whose seam
is real, a real leg whose seam is not — so a mock leg never runs against a live
vendor it was never written to reach. Every run's summary states, per reason, how
many tests it left out. The real leg for these runs only where `TAI_E2E_REAL` names
the seam and its credentials are exported, never in the default CI run, the Claude
Code legs excepted: a step of the default CI run runs the tests marked
`claude_code_real` (the Claude Code legs of `claude_agent` and of `claude_gateway`)
wherever the run holds a vendor credential for them, selecting the seam of each
credential it holds; a leg whose seam it does not select is left out. The seams
whose mock legs are left out under real-select:

- `llm`, `embeddings` — scripted-stub determinism legs.
- `classifier` — the classify determinism leg against the stub's `/v1/systemone`.
- `stripe` — the `FakeStripe` mint / webhook / reconcile legs.
- `twilio`, `whatsapp`, `slack`, `telegram` — the channel **round-trip / notify /
  allowlist-delivery** legs (they wait for a send off the stub). Their real-safe
  negatives, which assert `sends_matching(...) == []`, stay in the run — a real
  send simply never lands. Only `test_callback_origin.py` is a real-aware origin
  unit test; it is not a stub-delivery leg.
- `connector-google`, `connector-atlassian`, `connector-slack`, `connector-github`
  — the launch-URL-shape legs that pin the fixture `client_id`.
- `claude_agent` — the Claude Code cases that script the model server.
- `marketplace-pypi` — leaves the **entire** marketplace suite out (opt-in behind
  `TAI_E2E_MARKETPLACE=1`): the shared `marketplace_service` fixture seeds a forged
  fixture catalog through the real seed+ingest pipeline, which can't resolve those
  packages from real pypi.org, so every module would false-fail at setup.
- `marketplace-github` — leaves out **only** the github-ingest / webhook leg
  (`test_webhook_ingest.py`); the pypi override stays set, so the pypi-sourced
  browse siblings still run.

While `TAI_E2E_REAL` is empty every mock leg runs and every real leg is left out.

What still carries **real assertions at the test layer** under its own seam: the
`storage-s3` / `storage-github` round-trips are axis-driven — the _same_ test runs
against the `*-real` backend (selected by `TAI_E2E_STORAGE`) rather than being
left out; and `langfuse` runs against the real Langfuse either way (self-hosted or
cloud) — no stub, no gate.

## 0. The public host — do this first

Real inbound webhooks arrive from the internet; loopback (as CI uses) cannot
receive them. Every dashboard URL below is relative to a single knob:

- `E2E_PUBLIC_BASE_URL` — a stable public **HTTPS** host with its own domain (a
  durable managed endpoint, not an ad-hoc tunnel), reverse-proxying to the e2e
  stack-under-test port. Real legs that need inbound refuse to start without it.
- Keep the filled `REAL_E2E_CREDENTIALS.env` **only** on the machine behind that
  host and run the real legs there (manually or from a scheduled job), never on
  pull requests.

Endpoint-origin settings the harness derives from `E2E_PUBLIC_BASE_URL` at wiring
time — leave the `[AUTO-DERIVED]` entry alone: `TAI_PUBLIC_BASE_URL`. Every URL
below is written `{E2E_PUBLIC_BASE_URL}/...`.

## Inbound-webhook vendors

Each of these needs a webhook registered in the vendor dashboard pointing at the
public host. No API automates the registration.

### slack — `TAI_E2E_REAL=slack`

- Dashboard: https://api.slack.com/apps → your app → **Event Subscriptions** →
  enable, Request URL = `{E2E_PUBLIC_BASE_URL}/api/channels/slack/inbound`, bot
  events `message.channels`, `message.groups`, `message.im`, `message.mpim`,
  `reaction_added`, `reaction_removed` and `tokens_revoked`;
  **Interactivity & Shortcuts** → enable, Request URL =
  `{E2E_PUBLIC_BASE_URL}/api/channels/slack/interactive`.
- Bot token scopes: `chat:write`, `users:read`, `files:read`, `reactions:read`,
  `reactions:write`, `channels:history`, `groups:history`, `im:history`,
  `mpim:history`. An app installed without one of them takes it by having it
  added and being installed again in the workspace.
- Template vars: `CHANNEL_SLACK_BOT_TOKEN` (xoxb-, installed with those scopes;
  the harness connects the bot with it), `CHANNEL_SLACK_SIGNING_SECRET`,
  `CHANNEL_SLACK_TEST_CHANNEL_ID` (C…, a test channel the bot is invited to —
  becomes the recipient allowlist).

### twilio — `TAI_E2E_REAL=twilio`

- Dashboard: https://console.twilio.com → your number → Messaging webhook =
  `{E2E_PUBLIC_BASE_URL}/api/channels/twilio/inbound` (one-time; the
  IncomingPhoneNumbers API can also set it).
- Template vars: `CHANNEL_TWILIO_ACCOUNT_SID`, `CHANNEL_TWILIO_AUTH_TOKEN`,
  `CHANNEL_TWILIO_FROM` (the harness connects the number with these three),
  `CHANNEL_TWILIO_TEST_TO`. To run over WhatsApp instead of SMS there is no
  separate leg: set `CHANNEL_TWILIO_FROM` to the sandbox sender
  `whatsapp:+14155238886` and `CHANNEL_TWILIO_TEST_TO` to the `whatsapp:`-prefixed
  phone that joined the sandbox.

### whatsapp — `TAI_E2E_REAL=whatsapp`

- Dashboard: https://developers.facebook.com → your Meta app → WhatsApp →
  Configuration → webhook subscribe, Callback URL =
  `{E2E_PUBLIC_BASE_URL}/api/channels/whatsapp/inbound`.
- The SUT must be publicly reachable **during** the subscribe: Meta fires a GET
  verify handshake against that URL and the stack must answer it before the
  subscription saves.
- Template vars the harness connects the number with: `CHANNEL_WHATSAPP_ACCESS_TOKEN`,
  `CHANNEL_WHATSAPP_PHONE_NUMBER_ID`, `CHANNEL_WHATSAPP_WABA_ID` (the WhatsApp
  Business Account the number belongs to), `CHANNEL_WHATSAPP_PIN` (its six-digit
  two-step verification PIN). Meta allows a number 10 registrations in 72 hours,
  and each run that connects it makes one per stack.
- Other template vars: `CHANNEL_WHATSAPP_APP_SECRET`,
  `CHANNEL_WHATSAPP_VERIFY_TOKEN` (operator-chosen shared secret — the same value
  you register in Meta's subscription; read verbatim by the plugin, NOT
  harness-generated), `CHANNEL_WHATSAPP_TEST_TO`.

### stripe (webhook leg) — `TAI_E2E_REAL=stripe`

- Dashboard: https://dashboard.stripe.com (TEST mode) → Developers → Webhooks →
  Add endpoint = `{E2E_PUBLIC_BASE_URL}/universal_webhook/<topic>` (topic name
  free but must match the topic the verifier + hook are wired to, e.g.
  `payments`); subscribe event `checkout.session.completed`; copy the endpoint
  Signing secret.
- Template vars: `STRIPE_SECRET_KEY` (sk_test_), `STRIPE_WEBHOOK_SECRET` (whsec_,
  the value the harness binds the topic's `secret_env` to).
- Outbound-only stripe (create/list + reconciler) needs **no** webhook — see
  below.

## OAuth redirect URIs

These legs open a real browser consent flow, so each vendor must whitelist a
redirect URI for the public origin. The harness derives the exact redirect URI
from `E2E_PUBLIC_BASE_URL` at wiring time; register that origin at the vendor.

### connector-google — `TAI_E2E_REAL=connector-google`

- Dashboard: https://console.cloud.google.com → enable Gmail/Calendar/Drive
  APIs, OAuth consent screen (External, add the test account as test user),
  Credentials → OAuth client ID (Web application) with the derived redirect URI.
- Template vars: `CONNECTORS_GOOGLE_CLIENT_ID`, `CONNECTORS_GOOGLE_CLIENT_SECRET`,
  `CONNECTORS_GOOGLE_TEST_ACCOUNT_EMAIL`.

### connector-atlassian — `TAI_E2E_REAL=connector-atlassian`

- Dashboard: https://developer.atlassian.com/console/myapps → OAuth 2.0 (3LO)
  app, Jira + Confluence scopes, callback URL = the derived redirect URI.
- Template vars: `CONNECTORS_ATLASSIAN_CLIENT_ID`,
  `CONNECTORS_ATLASSIAN_CLIENT_SECRET`, `CONNECTORS_ATLASSIAN_SITE_URL`,
  `CONNECTORS_ATLASSIAN_TEST_ACCOUNT_EMAIL`.

### connector-slack — `TAI_E2E_REAL=connector-slack`

- Dashboard: https://api.slack.com/apps → your app → **OAuth & Permissions**
  → user token scopes of the descriptor's `slack` sub-service, Redirect URL =
  the derived redirect URI.
- Template vars: `CONNECTORS_SLACK_CLIENT_ID`, `CONNECTORS_SLACK_CLIENT_SECRET`,
  `CONNECTORS_SLACK_TEST_ACCOUNT_EMAIL`.

### connector-github — `TAI_E2E_REAL=connector-github`

- Dashboard: https://github.com/settings/apps → a GitHub App with user-to-server
  token expiration on (it issues refresh tokens), or an OAuth App; callback URL =
  the derived redirect URI.
- Template vars: `CONNECTORS_GITHUB_CLIENT_ID`, `CONNECTORS_GITHUB_CLIENT_SECRET`,
  `CONNECTORS_GITHUB_TEST_ACCOUNT_EMAIL`.

### The vendor-connector leg — `tests/connections/test_vendor_connectors_real.py`

With `connector-atlassian`, `connector-slack` or `connector-github` selected, this
leg moves that vendor from its shipped descriptor to its discovered form on one
stack: an account connected under the shipped descriptor, the discovered
descriptor loaded into the manifest, a second account connected under it, the
vendor's named read tool called (Atlassian `getAccessibleAtlassianResources`,
whose site list must name `CONNECTORS_ATLASSIAN_SITE_URL`; GitHub `list_gists`;
each looked up under the name the platform serves it as, lower-cased with `-` as `_`:
`<vendor>__<tool>`, or `<vendor>_<sub-service>__<tool>` where the vendor's connector has
several sub-services),
a refresh of each account forced by moving its stored expiry into the past, and
both disconnected.

- Each sign-in is a person's browser consent with the test account. The leg
  prints the authorize address (run pytest with `-s` to see it; it is also
  written to `<basetemp>/consent/<alias>.url`) and waits for the connection,
  up to `TAI_E2E_CONSENT_TIMEOUT` seconds (default 900).
- The leg carries its own pytest bound, derived from that wait and the boot bound
  (`TAI_E2E_BOOT_TIMEOUT` + 2 × `TAI_E2E_CONSENT_TIMEOUT` + the binding waits and
  a margin for its other steps), so no `--timeout` flag is needed; past it the
  leg fails with pytest's own timeout error.
- Before the call, the leg records every tool the connection serves (name,
  title, annotations, required arguments) and checks that the named read tool
  is among them and requires no argument. A vendor with no read tool named yet
  (Slack) stops at that check after its first sign-in, with the listing in the
  evidence file and the entry to fill (`_READ_TOOL` in the leg) named in the
  failure.
- The vendor redirects the browser to `{E2E_PUBLIC_BASE_URL}/oauth-bridge.html`,
  which must forward to the stack under test; the prompt names the stack's own
  origin. A loopback `E2E_PUBLIC_BASE_URL` works when the vendor app's redirect
  is registered on `localhost` and the browser runs on, or tunnels to, the e2e
  host.
- Each step's outcome is written to `<basetemp>/vendor-proof/<vendor>.json`:
  statuses, granted scopes, the served tool listing, the tool called, the revoke
  outcome and wall times, never a token.
- Run one vendor per pytest process: each vendor app registers its own redirect
  origin.

## marketplace-github — `TAI_E2E_REAL=marketplace-github`

Only needed to exercise **live tag-push ingest**. Register a GitHub **org
webhook** pointing at the marketplace registry ingest endpoint so a real tag
push drives the registry.

- Template vars: `MP_GITHUB_TOKEN` (public-repo read, raises rate limits),
  `MP_GITHUB_WEBHOOK_SECRET` (AUTO).
- Without the live-ingest requirement, marketplace-github still runs outbound
  (real api.github.com reads) with no webhook.

## telegram — `TAI_E2E_REAL=telegram` — NO manual step

The plugin points the bot's webhook at `TAI_PUBLIC_BASE_URL` (auto-derived) with
`setWebhook` as the harness connects the bot. Nothing to register in any
dashboard. Template vars: `CHANNEL_TELEGRAM_BOT_TOKEN`,
`CHANNEL_TELEGRAM_WEBHOOK_SECRET` (AUTO), `CHANNEL_TELEGRAM_TEST_CHAT_ID`.

## Purely outbound — no public endpoint

These legs only make outbound calls to the vendor; they need credentials but no
dashboard registration and no inbound webhook. Set the vars and run.

| Service (`TAI_E2E_REAL=`) | Template vars                                                                                                                                                                                                                                                                                               |
| ------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `llm`                     | `REAL_E2E_LLM_PROVIDER` (default openai), the selected provider's key (e.g. `OPENAI_API_KEY` / `ANTHROPIC_API_KEY`), optional `REAL_E2E_LLM_MODEL`                                                                                                                                                          |
| `embeddings`              | `REAL_E2E_EMBEDDING_PROVIDER` (default openai; openai/mistral/google), that provider's key, optional `REAL_E2E_EMBEDDING_MODEL` (toggles independently of `llm`)                                                                                                                                            |
| `claude_agent`            | `ANTHROPIC_API_KEY` — the Claude Code legs that call Anthropic. The leg on the docker provider also needs `TAI_E2E_SANDBOX_DOCKER=1`, the compose file's `sandbox` engine up (`scripts/compose-up.sh sandbox sandbox-engine`) and `TAI_E2E_CLAUDE_BASE_IMAGE`, the engine image as `<name>@sha256:<digest>` |
| `claude_gateway`          | `OPENROUTER_API_KEY` — the Claude Code leg that reaches its model through the gateway (toggles independently of `claude_agent`)                                                                                                                                                                             |
| `langfuse`                | `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`                                                                                                                                                                                                                                               |
| `storage-s3`              | `STORAGE_S3_BUCKET`, `_REGION`, `_ACCESS_KEY`, `_SECRET_KEY`, `_ENDPOINT`, `_ADDRESSING_STYLE`, `_REQUEST_CHECKSUM_CALCULATION` — **also set `TAI_E2E_STORAGE=s3-real`**                                                                                                                                    |
| `storage-github`          | `STORAGE_GITHUB_USERNAME`, `_REPO`, `_BRANCH`, `_TOKEN` — **also set `TAI_E2E_STORAGE=github-real`**                                                                                                                                                                                                        |
| `marketplace-pypi`        | none — reads real pypi.org anonymously (toggles independently of `marketplace-github`)                                                                                                                                                                                                                      |
| `stripe` (outbound-only)  | `STRIPE_SECRET_KEY` — create/list + reconciler recover without the webhook                                                                                                                                                                                                                                  |

The two storage seams are **dual-knob**: `TAI_E2E_REAL=storage-s3` (or
`storage-github`) only enables the credential loud-fail; the storage axis
`TAI_E2E_STORAGE=s3-real` (or `github-real`) is what actually boots the real
backend. Naming the seam on `TAI_E2E_REAL` without setting the matching axis fails
loudly at collection (never a silent fall-back to the hermetic mock).

Notify-only channel sends (outbound `chat.postMessage` and friends) also need no
public endpoint — only the inbound legs above do.
