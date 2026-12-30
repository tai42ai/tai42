# connector-github

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

The GitHub OAuth connector provider for the TAI ecosystem — one connection against
GitHub's hosted MCP server (`https://api.githubcopilot.com/mcp/`), each sub-service
serving the tools of its MCP toolsets.

This is a **descriptor-only** plugin: it ships no Python package. `tai-plugin.yml`
declares one `mcp-server` item, `github`, that ships the connector `github` and serves its
sub-services. Installing the listing records the connector, and the server mounts each
sub-service from it, served with the acting user's own connection. Nothing is pip-installed
and no `mcp` entry is written.

## What it declares

- **Item** `github` — an `mcp-server` item shipping the connector `github` (category `dev-tools`), with one
  `oauth` way, `signin`.
- **OAuth endpoints** — GitHub's `authorize` / `token` pair; no revoke endpoint.
  Register a **GitHub App** with "Expire user authorization tokens" ENABLED so the
  token response carries a `refresh_token`.
- **Vendor app** — the connector's OAuth client, set by an administrator with
  `tai connectors vendor-app set github` once the item is installed; nothing is read from the
  environment.
- **Sub-services** — `repos`, `issues`, `pull_requests`, `actions`, `discussions`,
  `code_security`, `secret_protection`, `dependabot`, `notifications`, `orgs`, `users`
  and `gists`, each selecting the GitHub MCP toolset of its name through the
  `X-MCP-Toolsets` header; `orgs` selects `context` too, which holds the team tools.

## Install

See `docs/index.mdx`. In short:

```bash
tai marketplace install tai42/connector-github
```

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
