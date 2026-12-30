# connector-slack

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

The Slack OAuth connector provider for the TAI ecosystem — one connection against
Slack's hosted MCP server (`https://mcp.slack.com/mcp`).

This is a **descriptor-only** plugin: it ships no Python package. `tai-plugin.yml`
declares one `mcp-server` item, `slack`, that ships the connector `slack` and serves its
sub-services. Installing the listing records the connector, and the server mounts each
sub-service from it, served with the acting user's own connection. Nothing is pip-installed
and no `mcp` entry is written.

## What it declares

- **Item** `slack` — an `mcp-server` item shipping the connector `slack` (category `communication`), with one
  `oauth` way, `signin`.
- **OAuth endpoints** — Slack's USER-token `authorize` / `token` pair
  (`oauth/v2_user/authorize` and `api/oauth.v2.user.access`); no revoke endpoint.
- **Vendor app** — the connector's OAuth client, set by an administrator with
  `tai connectors vendor-app set slack` once the item is installed; nothing is read from the
  environment.
- **Sub-service** `slack` — Slack's hosted MCP server over Streamable HTTP, with
  the user-token scopes covering read and post across channels, DMs, and search.

## Install

See `docs/index.mdx`. In short:

```bash
tai marketplace install tai42/connector-slack
```

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
