# connector-atlassian

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

The **Atlassian** OAuth connector provider for the TAI ecosystem — Jira,
Confluence, and Compass over Atlassian's hosted Rovo MCP endpoint.

This is a **descriptor-only** plugin: it ships no Python package. `tai-plugin.yml`
declares one `mcp-server` item, `atlassian`, that ships the connector `atlassian` and serves its
sub-service. Installing the listing records the connector, and the server mounts the
sub-service from it, served with the acting user's own connection. Nothing is pip-installed
and no `mcp` entry is written.

## The TAI ecosystem

TAI is an open-source runtime for MCP tools, agents, and workflows. A connector
provider describes how the runtime connects a third-party service — OAuth
endpoints, scopes, and the MCP servers that expose it as tools. This listing is
one such provider (Atlassian); a sibling backs the same contract for Google
(`tai42/connector-google`).

- Connectors concept: https://docs.tai42.ai/concepts/connectors
- Plugin catalog: https://docs.tai42.ai/plugins

## Connector

| Field       | Value                                                                                    |
| ----------- | ---------------------------------------------------------------------------------------- |
| id          | `atlassian`                                                                              |
| item        | `atlassian` (`mcp-server`)                                                               |
| way         | `signin` (`oauth`)                                                                       |
| category    | `dev-tools`                                                                              |
| authorize   | `https://auth.atlassian.com/authorize`                                                   |
| token       | `https://auth.atlassian.com/oauth/token`                                                 |
| sub-service | `atlassian` (Jira, Confluence and Compass, on `https://mcp.atlassian.com/v1/mcp/authv2`) |

The operator provisions an Atlassian OAuth 2.0 (3LO) app and, once the item is installed, an
administrator sets it as the connector's vendor app with `tai connectors vendor-app set atlassian`.

## Install

```bash
tai marketplace install tai42/connector-atlassian
```

See `docs/index.mdx` for the full setup, the vendor app,
and the granular scopes of each product.

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
