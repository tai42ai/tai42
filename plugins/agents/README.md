# tai42-agents

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

The long-running agent kinds of the platform, each the engine of a session.

The package provides one agent kind, `claude_code` (`tai42_agents.claude_code`): Claude Code
running inside a session, the real `claude` binary over the Agent SDK, with the platform's tools,
your skills, commands and subagents. Its module registers the kind through the `tai42_app` handle
from `tai42_contract.app` (`tai42_app.agent_kinds.register`) when the host imports it, and the
host imports it because the manifest's `agent-kind` item names it. Its only tai-* dependencies are
`tai42-contract` (the `AgentKind` plug point and the `tai42_app` handle) and `tai42-kit` (the
settings machinery and the sandbox support). It **never** imports the skeleton — tai42-agents is
contract-facing.

## The TAI ecosystem

TAI is an open-source runtime for MCP tools, agents, and workflows. This repo is the kind's
reference doc home (`src/tai42_agents/docs/index.mdx`); the documentation site covers using it
and the platform-level story:

- Agents concept: https://docs.tai42.ai/concepts/agents
- Plugin catalog: https://docs.tai42.ai/plugins

## Install

Requires **Python 3.13+**. Install from PyPI into the environment that runs the
server:

```bash
uv add tai42-agents
```

Or from source — clone this repo and add it as an editable dependency; the
`tai42-*` dependencies resolve in-tree from the workspace.

```bash
git clone https://github.com/tai42ai/tai42   # next to your app checkout
cd /path/to/your/app
uv add --editable ../tai42/plugins/agents
```

The kind runs its engine inside a session's sandbox, so a deployment needs a registered sandbox
provider, e.g. `tai marketplace install tai42/sandbox-docker`.

## Import rule

The shipped `tai42_agents` package imports `tai42-contract`, `tai42-kit`, `pydantic` and
`pydantic-settings` — the declared dependencies **and their resolved dependency closure** — plus
the standard library. It never imports `tai42-skeleton`, which sits a layer above, and never
reaches for a package that is not a dependency of the shipped wheel. The rule is
enforced twice: the layers contract in the repository root's `pyproject.toml`
fails lint on a skeleton import, and an import-graph test asserts every root in
the module graph is on the allowlist — once by importing every shipped module in
a fresh subprocess and inspecting `sys.modules`, and once by parsing every
shipped source file, so an import nested in a function body, a class body, or a
`TYPE_CHECKING` block is caught too.

The sources under `claude_code/engine` run inside the sandbox session, where
`tai42_agents` is not installed. They import the standard library,
`claude_agent_sdk`, its requirement `mcp`, and each other, by relative imports
that stay in their directory; the parsing half of the test holds them to that, and the
importing half reaches one only where a server module imports it.

## Development

From `plugins/agents` of a source checkout, install the package with its dev tools into the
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
