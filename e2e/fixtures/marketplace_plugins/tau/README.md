# tau fixture listing

Descriptor-only marketplace fixture of two `mcp-server` items: one ships a
connector of several sub-services, one is an `mcp` entry. Installing it takes the
connector's name, one name per sub-service and the entry's title. Ships no
package: the `tai-plugin.yml.tmpl` is rendered per stack (`{{PYTHON}}` resolves to
the interpreter that launches the managed stdio MCP server) and the rendered bytes
are served by the github-API stub at the release tag, digested `source='spec'` by
the registry.

Two versions publish: `0.1.0` and `0.2.0`, which adds a sub-service.
