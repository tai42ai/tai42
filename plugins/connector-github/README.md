# connector-github

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

The GitHub OAuth connector provider for the TAI ecosystem — one connection against
GitHub's hosted MCP server (`https://api.githubcopilot.com/mcp/`), one sub-service
per MCP toolset.

This is a **descriptor-only** plugin: it ships no Python package. `tai-plugin.yml`
declares one `mcp-server` item, `github`, that ships the connector `github` and serves its
sub-services; installing the listing records the connector and mounts one managed entry per
sub-service, each served with the acting user's own connection. Nothing is pip-installed.

## What it declares

- **Item** `github` — an `mcp-server` item shipping the connector `github` (category `dev-tools`), with one
  `oauth` way, `signin`.
- **OAuth endpoints** — GitHub's `authorize` / `token` pair; no revoke endpoint.
  Register a **GitHub App** with "Expire user authorization tokens" ENABLED so the
  token response carries a `refresh_token`.
- **Vendor app** — the connector's OAuth client, set by an administrator in the
  marketplace once the item is installed; nothing is read from the environment.
- **Sub-services** — one per GitHub MCP toolset (`repos`, `issues`,
  `pull_requests`, `actions`, `discussions`, `code_security`, `secret_protection`,
  `dependabot`, `notifications`, `orgs`, `users`, `gists`), each selecting its
  toolset through the `X-MCP-Toolsets` header.

## Install

See `docs/index.mdx`. In short:

```bash
tai marketplace install tai42/connector-github
```

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
