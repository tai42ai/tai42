# tai42-accounts-postgres

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

The Postgres-backed **accounts provider** for the TAI ecosystem — an installable
plugin that owns human user accounts, password login, sessions, and invites. It
registers itself as the `"accounts-postgres"` provider and mints/validates its own
`tai-sess-…` session tokens.

Importing the package registers the provider in `tai42-kit`'s module-level
accounts registry (`tai42_kit.accounts.registry`,
`register_accounts_provider("accounts-postgres", ...)`), which
ALSO lands the factory in the identity registry under the same name — an accounts
provider is the token answerer for its own sessions, so one registration keeps
sessions both mintable and validatable. No `tai42_app` handle is involved, so it
registers in any process that imports it. A deployment selects it by including
`accounts-postgres` in the access-control `auth_providers` list.

Its only tai-* dependencies are `tai42-contract` (the accounts ABC, the injected
admin-services and settings Protocols, and the login-method metadata models) and
`tai42-kit` (the registry it registers through, the Postgres and Redis clients and
the session/invite hash). It **never** imports the skeleton — the plugin is
contract-facing, and the repository's layers contract refuses the import.

## The TAI ecosystem

TAI is an open-source runtime for MCP tools, agents, and workflows. An accounts
provider owns human sign-in: it authenticates a person, mints the session token
their browser carries, and answers that token back as an identity on every later
call. This package is one such provider (Postgres-backed accounts with password
login, sessions, and invites); any package can back the same contract, so this
repo is this provider's own full doc home, and the documentation site covers the
platform-level story:

- Accounts concept: https://docs.tai42.ai/concepts/accounts
- Accounts and identity providers, one seam (section of the accounts concept): https://docs.tai42.ai/concepts/accounts#accounts-and-identity-are-two-kinds-one-seam
- Plugin catalog: https://docs.tai42.ai/plugins

## What it stores

Three plugin-owned tables in the platform database, created by the plugin's own
migration chain:

- `accounts_users` — one row per human user: the opaque, stable `user_id`
  (`usr-…`), the normalized email, the argon2id password hash (NULL until an
  invite is accepted), and the disabled flag. A role is not stored here: the
  platform's Members listing joins a member's role from the principal it holds,
  and an invitation's role is the one its principal holds, read through
  `AccountsAdminServices.principal_roles`.
- `accounts_sessions` — one row per live login: the SHA-256 hash of the
  `tai-sess-…` token (the raw token is never stored), with sliding-idle
  (`last_seen_at`) and absolute (`absolute_expires_at`) expiry.
- `accounts_invites` — one pending invite per user: the SHA-256 hash of the
  `tai-inv-…` token, its TTL, and its single-use consumption marker.

Rate-limit counters live in Redis, on the plugin's own connection
(`TAI_ACCOUNTS_REDIS_URL`, falling back to `TAI_DEFAULT_REDIS_URL`), namespaced per
deployment. With neither set, or that Redis unreachable, every password sign-in fails.

The plugin NEVER touches the skeleton's `access_control_policies` /
`access_control_routes` tables or any `ac:*` Redis key directly — all policy and
role writes go through the injected `AccountsAdminServices`
(`apply_role` / `remove_policy` / `set_user_disabled`), and role reads through its
`principal_roles`. The last-admin rule is the platform's: those services refuse a
change that would leave no enabled admin principal (any admin principal counts, not
only accounts), and the member actions surface the refusal as a `409`.

## HTTP surface

Public (`/api/login/*`, always-public prefix):

| Route                           | Does                                                                                                                                               |
| ------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /api/login/password`      | Verify email + password, mint a session. Failures-only throttling; uniform 401; argon2 verify on every attempt (503 load-shed under a hash flood). |
| `POST /api/login/invite/accept` | Consume an invite, set the first password, mint a session.                                                                                         |

Authed (`/api/auth/users*`, reserved prefix):

| Route                             | Does                                                      |
| --------------------------------- | --------------------------------------------------------- |
| `PUT /api/auth/users/me/password` | Change your own password; every OTHER session is revoked. |

**Self-service password route stays.** `PUT /api/auth/users/me/password` is
**self-service**, not member administration: it acts on the caller's OWN credential,
targets no member row, and is open to every signed-in user (carved out of the
admin fence with `self_service=True`). It is therefore NOT part of the generic
member-actions seam and is the one route this module still ships. Member
administration — inviting a user, sending a new login link, cancelling an
invitation, changing a member's role or access, and removing a member — is no
longer bespoke routes or a bespoke Studio page here: the provider **declares**
those actions (`member_actions`) and performs them (`invoke_member_action`)
through the platform's generic member-actions seam, which the Studio's own generic
Members page renders. The provider also declares its display name (`display_name`,
"Postgres"), which the Members page shows on each of its member and invitation
rows and beside each of its page actions. The one-time invite link a new invite
or a resend produces surfaces on that action's result.

Logout is NOT here — the skeleton owns the single `POST /api/auth/logout`
dispatcher; this plugin contributes `revoke_session`.

## Configuration

Behavior config and the sign-in limit's Redis connection are the plugin's own
`TAI_ACCOUNTS_*` namespace; the Postgres
connection resolves through the central database registry on the component's
binding (the plugin never reads skeleton config):

| Env var                                  | Default         | Meaning                                                                                                                                                                                        |
| ---------------------------------------- | --------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `TAI_DB_BINDING_TAI42_ACCOUNTS_POSTGRES` | `default`       | The named database in the central registry the plugin's tables live in. The bound database is declared under `TAI_DATABASE_<NAME>_PG_*`; the `default` binding is `TAI_DATABASE_DEFAULT_PG_*`. |
| `TAI_ACCOUNTS_SESSION_IDLE_SECONDS`      | `86400`         | Sliding-idle session expiry.                                                                                                                                                                   |
| `TAI_ACCOUNTS_SESSION_ABSOLUTE_SECONDS`  | `2592000`       | Absolute session cap from mint.                                                                                                                                                                |
| `TAI_ACCOUNTS_INVITE_TTL_SECONDS`        | `259200`        | Invite validity from mint.                                                                                                                                                                     |
| `TAI_ACCOUNTS_LOGIN_BACKOFF_THRESHOLD`   | `5`             | Consecutive per-account failures before a further one is answered with a wait.                                                                                                                 |
| `TAI_ACCOUNTS_LOGIN_BACKOFF_CAP_SECONDS` | `900`           | Longest per-account wait.                                                                                                                                                                      |
| `TAI_ACCOUNTS_LOGIN_IP_MAX_ATTEMPTS`     | `30`            | Per-IP failed attempts per window.                                                                                                                                                             |
| `TAI_ACCOUNTS_LOGIN_IP_WINDOW_SECONDS`   | `900`           | Per-IP fixed window.                                                                                                                                                                           |
| `TAI_ACCOUNTS_LOGIN_HASH_CONCURRENCY`    | `2 × CPU count` | Max concurrent argon2 verifies (load-shed above).                                                                                                                                              |
| `TAI_ACCOUNTS_LOGIN_HASH_WAIT_SECONDS`   | `2.0`           | Wait before a login sheds with 503 under hash saturation.                                                                                                                                      |
| `TAI_ACCOUNTS_REDIS_URL`                 | unset           | Redis of the sign-in limit's counters; falls back to `TAI_DEFAULT_REDIS_URL`. One of the two must be set.                                                                                      |
| `TAI_ACCOUNTS_REDIS_KEY_PREFIX`          | = `pg_db`       | Per-deployment Redis namespace (derived from `pg_db` when unset).                                                                                                                              |

**First owner.** The first owner is created by the platform's one-step setup door,
not by this plugin. That door creates the owner principal and, when this provider is
configured, attaches the owner's login through it (a password set now, or an invite
link the owner follows later). The provider implements the login-attachment seam and
ships no first-owner route of its own.

> **Shared Redis / shared `pg_db`:** two deployments that share one Redis AND one
> `pg_db` must set distinct `TAI_ACCOUNTS_REDIS_KEY_PREFIX` values, or they will
> cross-read each other's rate-limit counters.

> **Proxies:** the per-IP throttle keys on the platform's client resolver: the
> direct peer unless the deployment declares its proxies
> (`TAI_RATE_LIMIT_TRUSTED_PROXIES` / `TAI_RATE_LIMIT_TRUSTED_HOPS`), in which case
> the forwarded client; an IPv6 client counts by its `/64`. Behind a proxy with no
> declared trust, all callers collapse to one throttled address.

## Schema migrations + startup guard

The plugin ships an ordered SQL migration chain under `migrations/` and declares
it in `tai-plugin.yml` (`migrations: migrations`). The shared migration runner
applies it — run by the operator with `tai db migrate`, or automatically by the
marketplace install/upgrade flow once the package lands. Applied migrations are
recorded in the per-database `tai_schema_history` table under the component
`tai42-accounts-postgres`, on the DDL-privileged migrator identity.

```bash
tai db migrate     # apply every pending migration across all discovered components
tai db status      # per-component applied / pending / checksum verdicts
```

The platform's startup schema check covers this chain whenever a manifest loads
the plugin, on every boot and every reload. A pending migration refuses the start
naming `tai db migrate`; a changed migration file, or a database ahead of the
code, refuses it with its own advice. The check runs only
when the accounts store is configured (the database bound by
`TAI_DB_BINDING_TAI42_ACCOUNTS_POSTGRES` resolves a non-empty password). It NEVER
auto-applies.

The accounts kind requires access control ENABLED. The platform refuses to boot
while the provider is registered and `ACCESS_CONTROL_ENABLE=false` (the provider
would never be instantiated and its admin services never injected), rather than
serving a broken door.

## Deployment wiring

In the deployment manifest:

```yaml
lifecycle_modules: ['tai42_accounts_postgres'] # provider registration
routers_modules: ['tai42_accounts_postgres.routes_login', 'tai42_accounts_postgres.routes_users'] # login + self-service password
```

Member administration is the Studio's own generic Members page over the provider's
declared member actions, so the plugin ships no Studio bundle of its own.

and in access control (example alongside the api-key provider):

```
ACCESS_CONTROL_ENABLE=true
ACCESS_CONTROL_AUTH_PROVIDERS=["accounts-postgres","redis"]
```

## Security model

- **argon2id** password hashing (RFC 9106 library defaults).
- **Hashed at rest:** session and invite tokens are stored only as their SHA-256
  hash; the raw token appears exactly once, in the response that mints it.
- **Uniform login failure:** unknown email and wrong password return a
  byte-identical generic 401, and BOTH run a real argon2 verify (a dummy-hash
  verify on unknown email) so timing does not enumerate users.
- **Failures-only rate limiting:** a correct password is never blocked — only a
  failed attempt records against the per-account and per-IP counters (the per-IP
  dimension keys on the platform's client resolver under the declared proxy trust). The
  argon2 verify is additionally bounded by a concurrency semaphore that sheds
  with a 503 under a hash flood. Redis being down fails the throttle CLOSED.
- **No-email invites:** the plugin returns an origin-relative `login_path` for the
  admin to hand over; it never sends email and never fabricates an absolute URL.
- **Owner login attached at setup:** the platform setup door owns first-owner
  creation; this provider only attaches the owner's login (password or invite) to the
  already-created owner principal, never creating a second owner.

Invite and session tokens are **shown once** — the raw invite link appears only in
the result of the invite / resend member action, and the raw session token only in
the login response that mints it.

## Requirements

Requires **Python 3.13+**, a Postgres reachable through the database bound by
`TAI_DB_BINDING_TAI42_ACCOUNTS_POSTGRES` (default `TAI_DATABASE_DEFAULT_PG_*`),
and a Redis reachable through `TAI_ACCOUNTS_REDIS_URL` or, when that is unset,
`TAI_DEFAULT_REDIS_URL`. Apply the schema with
`tai db migrate` before first serve; an out-of-date schema is caught loudly at
boot.

## Install

Requires **Python 3.13+**. Install from PyPI into the environment that runs the
server:

```bash
uv add tai42-accounts-postgres
```

Or from source — clone this repo and add it as an editable dependency; the
`tai42-*` dependencies resolve in-tree from the workspace.

```bash
git clone https://github.com/tai42ai/tai42   # next to your app checkout
cd /path/to/your/app
uv add --editable ../tai42/plugins/accounts-postgres
```

## Development

From `plugins/accounts-postgres` of a source checkout, install the package with its dev tools into
the repository's one environment, `.venv` at its root, and run the gates:

```bash
uv sync --locked --extra dev
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync pyright
uv run --no-sync pytest --cov --cov-report=term-missing
```

Coverage is gated at 95% (`fail_under` in `pyproject.toml`). CI installs with
`uv sync --locked --python 3.13 --extra dev`, so a stale `uv.lock` fails there.

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
