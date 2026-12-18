# connector-google

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

The **Google Workspace** OAuth connector provider for the TAI ecosystem — Gmail,
Calendar, Drive, Docs, Sheets, Slides, Chat, and People over Google's hosted
Workspace MCP servers.

This is a **descriptor-only** plugin: it ships no Python package. `tai-plugin.yml`
declares one `mcp-server` item, `google`, that ships the connector `google` and serves its
sub-services; installing the listing records the connector and mounts one managed entry per
sub-service, each served with the acting user's own connection. Nothing is pip-installed.

## The TAI ecosystem

TAI is an open-source runtime for MCP tools, agents, and workflows. A connector
provider describes how the runtime connects a third-party service — OAuth
endpoints, scopes, and the MCP servers that expose it as tools. This listing is
one such provider (Google); a sibling backs the same contract for Atlassian
(`tai42/connector-atlassian`).

- Connectors concept: https://docs.tai42.ai/concepts/connectors
- Plugin catalog: https://docs.tai42.ai/plugins

## What it declares

- **Item** `google` — an `mcp-server` item shipping the connector `google` (category `communication`), with one
  `oauth` way, `signin`.
- **OAuth endpoints** — Google's authorize / token / revoke URLs, plus
  `access_type=offline` + `prompt=consent` (a refresh token on first consent) and
  `include_granted_scopes=true` (incremental authorization).
- **Vendor app** — the connector's OAuth client, set by an administrator in the
  marketplace once the item is installed; nothing is read from the environment.
- **Sub-services** — `gmail`, `calendar`, `drive`, `docs`, `sheets`, `slides`,
  `chat`, `people`, each an HTTP MCP server on Google's hosted Workspace MCP
  endpoints, with per-product scopes. Drive stays scoped to `drive.readonly` +
  `drive.file` — never the full `drive` scope.

Google's hosted Workspace MCP servers are in **Developer Preview**; see
`docs/index.mdx` for the operator setup (own OAuth client, Developer Preview
Program enrollment, redirect URI).

## Install

```bash
tai marketplace install tai42/connector-google
```

See `docs/index.mdx` for the full setup, the vendor app,
and the per-service scope table.

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
