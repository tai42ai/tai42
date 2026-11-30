# kappa fixture connector

Descriptor-only marketplace fixture: an `mcp-server` item shipping a connector
whose one `form` way needs no sign-in. Ships no
package: the `tai-plugin.yml.tmpl` is rendered per stack (the `{{PYTHON}}` token
resolves to the SUT interpreter that launches the managed stdio MCP server) and
the rendered bytes are served by the github-API stub at the release tag, digested
`source='spec'` by the registry.

Installing it requires NO env; the `form` way's two fields are supplied by the
person at connect time and placed in the managed server's stdio env.
