# tai42-storage-s3

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

An S3 `Storage` backend for the TAI ecosystem. It stores text, binary, and media
content in an S3 bucket, implementing the full `tai42_contract.storage.Storage`
surface — the four text methods (`load` / `list` / `upload` / `delete`) and the set
delete `delete_objects`, plus the metadata read `stat`, the bounded read `load_range` and the
binary/media methods (`load_bytes` / `upload_bytes` / `load_object`). S3 stores bytes
natively, so the binary methods are true reads/writes rather than the text bridge.

## The TAI ecosystem

TAI is an open-source runtime for MCP tools, agents, and workflows. A `Storage`
backend is "where content physically lives" — a pluggable provider the runtime's
`ResourceManager` loads and renders content over. This package is one such
provider (S3); siblings back the same contract with GitHub or the local
filesystem. The ecosystem is open-ended: any package can back the same contract,
so this repo is this provider's own full doc home, and the documentation site
covers the platform-level story:

- Storage & resources concept: https://docs.tai42.ai/concepts/storage-and-resources
- The storage provider (section of the storage & resources concept): https://docs.tai42.ai/concepts/storage-and-resources#the-storage-provider
- Plugin catalog: https://docs.tai42.ai/plugins

Its only tai-* dependencies are `tai42-contract` (the `Storage` ABC, `ObjectStat`,
`assert_not_root`, and the `tai42_app` handle) and `tai42-kit` (`PooledClient`,
`TaiBaseSettings`, and the settings cache). Beyond those it depends on its S3
driver (`aioboto3`, `botocore`) and `pydantic` / `pydantic-settings`.

## Install

Requires **Python 3.13+**. Install from PyPI into the environment that runs the
server:

```bash
uv add tai42-storage-s3
```

Or from source — clone this repo and add it as an editable dependency; the
`tai42-*` dependencies resolve in-tree from the workspace.

```bash
git clone https://github.com/tai42ai/tai42   # next to your app checkout
cd /path/to/your/app
uv add --editable ../tai42/plugins/storage-s3
```

## Discovery

The skeleton discovers this backend by **importing its package** — importing
`tai42_storage_s3` fires the `@tai42_app.storage.register_storage` decorator on
`S3Storage` as a side-effect (there is no entry-point). Name the package in your
manifest's `storage_module` field so the runtime imports it at startup:

```yaml
storage_module: tai42_storage_s3
```

## Configuration

Settings are read from the `STORAGE_S3_` environment group (see
`S3Settings`):

| Env var                                   | Default     | Purpose                                                                                                                                                                                                                                                                                               |
| ----------------------------------------- | ----------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `STORAGE_S3_BUCKET`                       | —           | Target bucket (required)                                                                                                                                                                                                                                                                              |
| `STORAGE_S3_ENDPOINT`                     | —           | Custom endpoint (e.g. MinIO); scheme inferred from `SECURE` if omitted                                                                                                                                                                                                                                |
| `STORAGE_S3_ACCESS_KEY`                   | —           | AWS access key id                                                                                                                                                                                                                                                                                     |
| `STORAGE_S3_SECRET_KEY`                   | —           | AWS secret access key                                                                                                                                                                                                                                                                                 |
| `STORAGE_S3_SECURE`                       | `true`      | Use HTTPS                                                                                                                                                                                                                                                                                             |
| `STORAGE_S3_REGION`                       | `us-east-1` | AWS region                                                                                                                                                                                                                                                                                            |
| `STORAGE_S3_VERIFY_SSL`                   | `true`      | Verify TLS certificates                                                                                                                                                                                                                                                                               |
| `STORAGE_S3_CONNECT_TIMEOUT`              | `5`         | Connect timeout (seconds)                                                                                                                                                                                                                                                                             |
| `STORAGE_S3_READ_TIMEOUT`                 | `30`        | Read timeout (seconds)                                                                                                                                                                                                                                                                                |
| `STORAGE_S3_ADDRESSING_STYLE`             | `auto`      | `path` / `virtual` / `auto`                                                                                                                                                                                                                                                                           |
| `STORAGE_S3_REQUEST_CHECKSUM_CALCULATION` | —           | `when_supported` / `when_required`                                                                                                                                                                                                                                                                    |
| `STORAGE_S3_CHECKSUM_ALGORITHM`           | —           | `CRC32` / `CRC32C` / `SHA1` / `SHA256` / `CRC64NVME` — the request-body checksum on `delete_objects` (which the S3 API requires one on) for a store that refuses the CRC32 default; uploads are optional and follow `STORAGE_S3_REQUEST_CHECKSUM_CALCULATION` (CRC32C/CRC64NVME need `botocore[crt]`) |

## Content-type behavior

- `upload` (text) stores `ContentType: text/plain; charset=utf-8`.
- `upload_bytes` stores the parametrized `content_type` as the object's
  `ContentType`; when it is `None`, the type the path suffix gives (`logo.png` is
  `image/png`), and none where the suffix gives none.
- `stat` returns the object's stored `ContentType` and its `ContentLength` (as
  `size`) via `head_object`. `stat` on a text object reports
  `text/plain; charset=utf-8`.
- A missing object raises `FileNotFoundError`. A `head_object` 404 does not say
  whether the key or the bucket is missing, so on one `stat` and `delete` ask the
  bucket with one `head_bucket` more; a missing bucket raises the store's own error.
- A key the store refuses (over 1024 bytes on S3, a name over 255 bytes on MinIO)
  raises `ValueError` naming the key and the store's reason. A `head_object` refused
  with a 400 carries no reason, so the key is asked once more with `get_object`, whose
  answer does; any other reason raises the store's own error.
- `load_object` is one `get_object`: it answers the bytes with the object's stored
  `ContentType`, so a caller wanting both makes no `head_object` call.
- `list(directory)` lists only the keys under `<directory>/` (a `Prefix` on
  `list_objects_v2`); the upload path-conflict check lists the same way.
  A key ending in `/`, the marker a console makes for an empty folder, is no object:
  it is not listed, and its name is free for a file.
- `delete_objects(paths)` sends one `delete_objects` request per 1000 keys, with no
  listing and no per-key `head_object`; S3 answers an absent key as deleted, and a
  response naming `Errors` raises `RuntimeError`.
- `load_range` is one `get_object` with a `Range: bytes=start-end` header: it
  answers fewer bytes at the object's end and `b""` at or past it (S3's
  `InvalidRange`), raises `FileNotFoundError` for a missing object, and sends no
  request for a zero length.

## Development

From `plugins/storage-s3` of a source checkout, install the package with its dev tools into the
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
