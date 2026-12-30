"""The import roots the shipped ``tai42_backend_rq`` may reach.

The RQ stack, the shared platform substrate, their dependency closure and the standard library.
"""

from __future__ import annotations

from pathlib import Path

import check_import_graph as import_graph
import pytest

# The shipped package and the public first-party packages it may import.
PACKAGE = "tai42_backend_rq"
ALLOWED_FIRST_PARTY = frozenset({PACKAGE, "tai42_contract", "tai42_kit"})

# Every third-party root the shipped ``tai42_backend_rq`` graph pulls in — the
# declared runtime dependencies plus their resolved closure. Compiled extension
# modules are listed under the bare top-level name they register (e.g.
# ``_cffi_backend``, ``_openssl``). Add a root here only for a genuine dependency
# of the shipped package.
ALLOWED_THIRD_PARTY = frozenset(
    {
        "_cffi_backend",
        "_openssl",
        "annotated_types",
        "anyio",
        "attr",
        "attrs",
        # tai42_kit's jq caches.
        "cachetools",
        "certifi",
        "click",
        "croniter",
        "crontab",
        "cryptography",
        "dateutil",
        "dotenv",
        "fastmcp",
        "filetype",
        "gevent",
        "greenlet",
        "h11",
        "httpcore",
        "httpx",
        "idna",
        "jsonschema",
        "jsonschema_specifications",
        # redis<6 imports PyJWT eagerly at import time.
        "jwt",
        "makefun",
        # tai42_kit's compute pool, which runs the kit's jq evaluation in worker processes.
        "pebble",
        "pydantic",
        "pydantic_core",
        "pydantic_settings",
        "pygments",
        "redis",
        "referencing",
        "rich",
        "rpds",
        "rq",
        "rq_dashboard",
        "rq_scheduler",
        "ruamel",
        "six",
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
