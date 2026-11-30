# iota fixture connector

Descriptor-only marketplace fixture: an `mcp-server` item shipping an OAuth
connector (one `oauth` way, its sign-in declared). Ships no package: the
`tai-plugin.yml.tmpl` is rendered per stack (the `{{IDP_BASE_URL}}` token resolves
to the harness OAuth/MCP stub, `{{NAME}}`/`{{VERSION}}`/`{{SCOPES}}` to the
seeded listing's identity) and the rendered bytes are served by the github-API
stub at the release tag, digested `source='spec'` by the registry.

Two versions publish: `0.1.0` (one scope) and `0.2.0` (adds a scope). The install
takes no env; the connector's vendor app is set in the marketplace after it.
