"""The import roots the shipped ``tai42_accounts_postgres`` may reach.

Its declared dependency closure and the standard library.
"""

from __future__ import annotations

from pathlib import Path

import check_import_graph as import_graph
import pytest

# The shipped package and the public first-party packages it may import.
PACKAGE = "tai42_accounts_postgres"
ALLOWED_FIRST_PARTY = frozenset({PACKAGE, "tai42_contract", "tai42_kit"})

# Every third-party root the shipped graph pulls in — declared runtime dependencies
# plus their resolved closure. Compiled extensions appear under the bare top-level
# name they register (``_cffi_backend``, ``_argon2_cffi_bindings``, ``_ffi``,
# ``_openssl`` from ``cryptography``'s Rust binding).
ALLOWED_THIRD_PARTY = frozenset(
    {
        "_argon2_cffi_bindings",
        "_cffi_backend",
        "_ffi",
        "_openssl",
        "annotated_types",
        "anyio",
        "argon2",
        "attr",
        "attrs",
        # tai42_kit's jq caches.
        "cachetools",
        "cryptography",
        "dotenv",
        "idna",
        "jsonschema",
        "jsonschema_specifications",
        # redis<6 imports PyJWT eagerly at import time.
        "jwt",
        # The kit Postgres client's json/jsonb read loader (``tai42-kit[postgres]``).
        "meteorjson",
        "opentelemetry",
        # tai42_kit's compute pool, which runs the kit's jq evaluation in worker processes.
        "pebble",
        "psycopg",
        "psycopg_binary",
        "psycopg_pool",
        "pydantic",
        "pydantic_core",
        "pydantic_settings",
        "python_multipart",
        "redis",
        "referencing",
        "rpds",
        "ruamel",
        "starlette",
        "typing_extensions",
        "typing_inspection",
    }
)


@pytest.mark.scoped_install
def test_shipped_package_imports_only_allowlisted_roots() -> None:
    offenders = import_graph.runtime_import_offenders(PACKAGE, ALLOWED_FIRST_PARTY | ALLOWED_THIRD_PARTY)
    assert offenders == [], f"non-allowlisted roots in the {PACKAGE} module graph: {offenders}"


def test_shipped_sources_name_only_allowlisted_roots() -> None:
    source_root = import_graph.package_source_root(Path(__file__).resolve().parents[1], PACKAGE)
    offenders = import_graph.static_import_offenders(source_root, ALLOWED_FIRST_PARTY | ALLOWED_THIRD_PARTY)
    assert offenders == {}, f"non-allowlisted import roots in the {PACKAGE} sources: {offenders}"
