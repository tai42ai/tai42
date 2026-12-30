# upsilon fixture

Descriptor-only marketplace fixture: an `mcp-server` item that ships no connector
and uses the `kappa` one, which another listing ships. Ships no package: the
`tai-plugin.yml.tmpl` is rendered per stack (the `{{PYTHON}}` token resolves to the
SUT interpreter that launches the managed stdio MCP server) and the rendered bytes
are served by the github-API stub at the release tag, digested `source='spec'` by
the registry.
