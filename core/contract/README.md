# tai42-contract

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

Pure interface contracts for the TAI ecosystem: the protocols, ABCs, pydantic
models, and enums every other package builds against. At runtime this package
imports nothing but `pydantic` and the time zone names of `tzdata`, and its behaviour is limited to a narrow
whitelisted surface — the `tai42_app` forwarding handle, model-level
validators/normalizers, the bind/read/reset accessors of the ambient run context
variables, and the storage path guard;
everything else is a pydantic model, Protocol, ABC, or
enum. Logic over this vocabulary that plugins, engines and the server share
lives in `tai42-kit`: park adoption and the chained-call fire
(`tai42_kit.interactions.park_adoption`), the park marker builder and reader
(`park_marker`), the driver registry (`park_drivers`), the delivery, growth,
give-up and kill over who waits for a step (`park_wait`), what a chained call
waits for (`park_waited`), the failed-outcome
text (`outcome_text`), and the inbound-media turn shaping and entry-params policy
(`tai42_kit.conversations.inbound_media`, `tai42_kit.conversations.entry_params`). Vendor types (fastmcp, starlette, mcp) appear only inside
`TYPE_CHECKING` blocks, so they are never loaded when the code runs.

## Position in the ecosystem

TAI is an open-source runtime for MCP tools, agents, and workflows — the server
that hosts a capability and supplies the operational layer around it (manifest
loading, access control, OAuth connectors, background execution, monitoring,
storage, and human-in-the-loop steps). Everything plugs in against the
interfaces this package defines.

Four packages; each depends only on the ones to its left:

```
                     tai42-kit  <--.
                   /  (helpers)     \
tai42-contract  <-+                  +--  tai42-skeleton
  (interfaces)     \                /    (the server)
                     tai42-cli  <--'
               (the remote client)
```

`tai42-contract` is the leaf: it depends on no other tai-* package, so anything —
the skeleton, the CLI, a plugin, a helper — can import it without pulling in an
implementation.

## Install

Requires **Python 3.13+**. Install from PyPI into the environment that runs the
server. Usually pulled in transitively via `tai42-kit` / `tai42-skeleton`, but it
installs directly too:

```bash
uv add tai42-contract
```

Or from source — clone this repo and add it as an editable dependency:

```bash
git clone https://github.com/tai42ai/tai42   # next to your app checkout
cd /path/to/your/app
uv add --editable ../tai42/core/contract
```

## Development

From `core/contract` of a source checkout, install the package with its dev tools into the
repository's one environment, `.venv` at its root, and run the gates:

```bash
uv sync --locked --extra dev   # runtime + tooling + vendor libs (for pyright)
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync pyright
uv run --no-sync pytest --cov --cov-report=term-missing                           # self-contained contract tests
```

## Documentation

The whole platform — concepts, guides, and the generated reference — lives in
the unified documentation site:

- Layering & the contract/kit/cli/skeleton split: https://docs.tai42.ai/concepts/layering
- Python SDK reference (this package's public API): https://docs.tai42.ai/reference/python-sdk

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
