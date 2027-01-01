# tai42-storage-local

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

Local-filesystem storage backend for the TAI ecosystem. It implements the
`tai42_contract.storage.Storage` contract over a directory tree on the local disk,
serving both text and binary content, and registers itself as the active storage
provider when its package is imported.

## The TAI ecosystem

TAI is an open-source runtime for MCP tools, agents, and workflows. A `Storage`
backend answers the question of _where content physically lives_ — a template, a
document, or a media file loaded by `id`. This package is the local-filesystem
implementation; siblings back the same contract with S3 (`tai42-storage-s3`) and
GitHub (`tai42-storage-github`). The ecosystem is open-ended: any package can back
the same contract, so this repo is this provider's own full doc home, and the
documentation site covers the platform-level story:

- Storage & resources concept: https://docs.tai42.ai/concepts/storage-and-resources
- The storage provider (section of the storage & resources concept): https://docs.tai42.ai/concepts/storage-and-resources#the-storage-provider
- Plugin catalog: https://docs.tai42.ai/plugins

## Install

Requires **Python 3.13+**. Install from PyPI into the environment that runs the
server:

```bash
uv add tai42-storage-local
```

Or from source — clone this repo and add it as an editable dependency; the
`tai42-*` dependencies resolve in-tree from the workspace.

```bash
git clone https://github.com/tai42ai/tai42   # next to your app checkout
cd /path/to/your/app
uv add --editable ../tai42/plugins/storage-local
```

## Discovery

A backend is activated by a manifest, not an entry point. Name this package in the
manifest's `storage_module` field; the runtime imports it, and the
`@tai42_app.storage.register_storage` decorator fires as an import side-effect to
register `LocalStorage` as the active provider:

```yaml
storage_module: tai42_storage_local
```

There is no auto-discovery — importing the package _is_ the registration.

## Configuration

Settings are read from the environment (or a `.env` file) with the
`STORAGE_LOCAL_` prefix:

| Variable                    | Default  | Description                                                                                                                                                                                                                                    |
| --------------------------- | -------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `STORAGE_LOCAL_ROOT_PATH`   | required | The base directory every stored path resolves under; every call that reaches the store refuses until it is set.                                                                                                                                |
| `STORAGE_LOCAL_CREATE_DIRS` | `true`   | Make missing parent directories on write and remove the ones a delete empties. Off, the store makes and removes no directory a key needs: the operator makes every such directory; the store's own directory of partial uploads stays its own. |

The root has no default: until `STORAGE_LOCAL_ROOT_PATH` is set, every call that
reaches the store (`list` included) raises `NotConfiguredError` naming the setting, so
a forgotten setting never reads as an empty store; a root that is set but does not
exist lists as empty. A relative root resolves against the process working directory
(`STORAGE_LOCAL_ROOT_PATH=./templates`); a container sets the absolute path it mounts.

## Contract surface

`LocalStorage` implements the full ten-method `Storage` contract:

- **Text:** `load` (raises `FileNotFoundError` when missing), `list`, `upload`,
  `delete`. `list(directory)` walks only that directory's subtree; a
  directory that does not exist answers `[]`.
- **Set delete:** `delete_objects` is the contract's default, `delete` per path
  with an already-absent file taken as deleted.
- **Binary/media:** `load_bytes` / `upload_bytes` read and write raw bytes
  directly (no encoding); `load_object` answers the bytes with the content type
  inferred from the path suffix, in one file read.
- **Metadata and bounded reads:** `stat` answers the file's size from `os.stat`
  and infers the content type from the path suffix, since the local filesystem
  stores no content-type metadata; `load_range` seeks to `start` and reads at most
  `length` bytes.
- **Missing objects:** every read and `delete` raise `FileNotFoundError` for a path
  that names no file — a missing path, a directory, or a path under a file.
- **Whole uploads:** an upload is written to a new file under the store's own
  directory `.tai42-storage-local-partial` beneath the root, then renamed over its
  object in one step, so a reader sees the object as it stood or the new one entire.
  A rename cannot cross filesystems, so the whole tree under the root must be one
  filesystem, with no folder in it a separate mount.

Every path is resolved under the configured root and rejected if it escapes it (a
path-boundary check, not a string prefix), and removing the storage root is refused.
A path under `.tai42-storage-local-partial` is refused the same way, and the listing
never shows that directory.

## Development

From `plugins/storage-local` of a source checkout, install the package with its dev tools into the
repository's one environment, `.venv` at its root, and run the gates:

```bash
uv sync --locked
uv run --no-sync pytest --cov --cov-report=term-missing
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync pyright
```

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
