"""The import roots the shipped ``tai42_channel_telegram`` may reach.

The HTTP surface, the shared platform substrate, their dependency closure and the standard library.
"""

from __future__ import annotations

from pathlib import Path

import check_import_graph as import_graph
import pytest

# The shipped package and the public first-party packages it may import.
PACKAGE = "tai42_channel_telegram"
ALLOWED_FIRST_PARTY = frozenset({PACKAGE, "tai42_contract", "tai42_kit"})

# Every third-party root the shipped graph pulls in -- declared deps plus their
# closure. Compiled extensions appear under their registered top-level name
# (``_cffi_backend`` from ``cffi``; ``_openssl`` from ``cryptography``'s Rust
# binding). Add a root here only for a genuine dependency, never to pass the test.
ALLOWED_THIRD_PARTY = frozenset(
    {
        "_cffi_backend",
        "_openssl",
        "annotated_types",
        "anyio",
        # jsonschema and its closure (attr/attrs/referencing/rpds), the jq caches (cachetools), the
        # compute pool (pebble) and YAML (ruamel) reach the graph through tai42_kit.interactions,
        # the package that exports the media caps.
        "attr",
        "attrs",
        "cachetools",
        # certifi/h11/httpcore/sniffio are the httpx backend closure the media fetches
        # (``open_media_stream``, ``fetch_media``) pull in eagerly at import.
        "certifi",
        "click",
        "cryptography",
        "dotenv",
        "filetype",
        "h11",
        "httpcore",
        "httpx",
        "idna",
        "jsonschema",
        "jsonschema_specifications",
        # redis<6 imports PyJWT eagerly at import time.
        "jwt",
        "opentelemetry",
        "pebble",
        "pydantic",
        "pydantic_core",
        "pydantic_settings",
        "pygments",
        "python_multipart",
        "redis",
        "referencing",
        "rich",
        "rpds",
        "ruamel",
        "sniffio",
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
