# tai42-identity-redis

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

The Redis-backed **api-key identity provider** for the TAI ecosystem — an
installable plugin that registers itself as the `"redis"` identity provider and
resolves an inbound api key to an authenticated identity.

Importing the package registers the provider in `tai42-kit`'s module-level
identity-provider registry (`tai42_kit.access_control.registry`,
`register_identity_provider("redis", ...)`), with no
`tai42_app` handle involved — so it registers in any process that imports it,
including ones that never `start()`. A deployment selects it by including
`redis` in the access-control `auth_providers` list.

Its only tai-* dependencies are `tai42-contract` (the identity ABCs) and
`tai42-kit` (the registry it registers through, the Redis client, the hash typing
seams, and the api-key hash). It **never** imports the skeleton — the plugin is
contract-facing, and the repository's layers contract refuses the import.

## The TAI ecosystem

TAI is an open-source runtime for MCP tools, agents, and workflows. An identity
provider is how the runtime answers "who is this caller?": it resolves an
inbound credential to an authenticated identity, and access control decides what
that identity may do. This package is one such provider (api keys over Redis);
any package can back the same contract, so this repo is this provider's own full
doc home, and the documentation site covers the platform-level story:

- Access-control concept: https://docs.tai42.ai/concepts/access-control
- Resolving a credential across identity providers (section of the access-control concept): https://docs.tai42.ai/concepts/access-control#resolving-a-credential-across-providers
- Plugin catalog: https://docs.tai42.ai/plugins

## What it stores

The provider owns the whole api-key **identity record** in its own plain-Redis
storage, every key of it under `TAI_IDENTITY_KEY_PREFIX` (default `ac:`):

- `<prefix>key:{sha256(raw)}` — a Redis hash `{"user_id", "owner_user_id",
"description"}` (the identity a raw key resolves to). Every api key belongs to a
  principal, so every record carries the `owner_user_id` owner claim.
- `<prefix>management:key:{user_id}` — the `user_id -> hash` reverse lookup, so a user
  id resolves to its stored hash for revoke/edit without a scan.

Key material is never stored — only the SHA-256 hash of the raw key.

Deployments that share one Redis each need their own prefix. A changed prefix names another
key store: the keys made under the old one stop validating, and their policies read as
orphaned until each key is re-minted, which gives it a new value to hand to its holder.
Setting the old prefix back brings the old values back, those of keys revoked in between
among them: revoke these again.

## Surface

The provider implements `tai42_contract.access_control.identity.ApiKeyIdentityProvider`:

| Method                                              | Does                                                                                                                                                                                                                                                                                                                                                                                       |
| --------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `validate_token(token)`                             | Reads `<prefix>key:{hash}` and returns the `AuthIdentity`, or `None` for an unknown token. A backend error fails closed by **raising**; a resolved record carrying no owner claim is an invariant breach and is refused loudly (fail-closed), never resolved.                                                                                                                              |
| `provision(user_id, description, *, owner_user_id)` | Mints a raw `sk-…` key, writes the identity record + reverse lookup in one transaction, and returns the **raw** key (surfaced once). `owner_user_id` is **required** — every api key belongs to a principal — and is stored on the record as the owner claim, so `validate_token` surfaces it for per-request attenuation. A `None`/empty owner is a `ValueError` raised before any write. |
| `revoke(user_id)`                                   | Deletes the identity record + reverse lookup; `False` if the user is unknown.                                                                                                                                                                                                                                                                                                              |
| `update_description(user_id, description)`          | Rewrites the record's `description`; `False` if the user is unknown. A present record carrying no owner claim is refused loudly.                                                                                                                                                                                                                                                           |
| `has_identity(user_id)`                             | Reads that user's record alone and returns whether it is stored. A present record carrying no owner claim is refused loudly.                                                                                                                                                                                                                                                               |
| `list_identities()`                                 | SCANs the records of its own prefix and returns every stored `(user_id, description)`; an enumerated record carrying no owner claim is an invariant breach and is refused loudly.                                                                                                                                                                                                          |
| `healthcheck()`                                     | Probes the provider's OWN Redis storage; raises loudly if the record store is unreachable or broken.                                                                                                                                                                                                                                                                                       |

## Requirements

Requires **Python 3.13+** and any plain Redis — no modules required. The identity
records are plain Redis hashes, so `redis`, `valkey`, or any module-less
`redis-server` works. An unreachable or broken store is caught loudly by
`healthcheck()` at startup rather than failing per-request.

## Install

Requires **Python 3.13+**. Install from PyPI into the environment that runs the
server:

```bash
uv add tai42-identity-redis
```

Or from source — clone this repo and add it as an editable dependency; the
`tai42-*` dependencies resolve in-tree from the workspace.

```bash
git clone https://github.com/tai42ai/tai42   # next to your app checkout
cd /path/to/your/app
uv add --editable ../tai42/plugins/identity-redis
```

## Development

From `plugins/identity-redis` of a source checkout, install the package with its dev tools into the
repository's one environment, `.venv` at its root, and run the gates:

```bash
uv sync --locked --extra dev
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync pyright
uv run --no-sync pytest --cov --cov-report=term-missing
```

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
