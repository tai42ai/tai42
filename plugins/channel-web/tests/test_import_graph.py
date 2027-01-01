"""The import roots the shipped ``tai42_channel_web`` may reach.

The HTTP surface, the shared platform substrate, their dependency closure and the standard library.
"""

from __future__ import annotations

from pathlib import Path

import check_import_graph as import_graph
import pytest

# The shipped package and the public first-party packages it may import.
PACKAGE = "tai42_channel_web"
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
        # jsonschema and its closure (attr/attrs/referencing/rpds) reach the graph
        # through tai42_kit.utils.data, the package that exports the form-text renderer.
        "attr",
        "attrs",
        # tai42_kit's jq caches.
        "cachetools",
        "click",
        "cryptography",
        "dotenv",
        "filetype",
        "httpx",
        "idna",
        # jsonschema's optional format checkers (jsonpointer, rfc3339_validator and its six), which
        # it imports where they are installed: the test-only skeleton's closure installs them.
        "jsonpointer",
        "jsonschema",
        "jsonschema_specifications",
        # redis<6 imports PyJWT eagerly at import time.
        "jwt",
        "opentelemetry",
        # tai42_kit's compute pool, which runs the kit's jq evaluation in worker processes.
        "pebble",
        "pydantic",
        "pydantic_core",
        "pydantic_settings",
        "pygments",
        "python_multipart",
        "redis",
        "referencing",
        "rfc3339_validator",
        "rich",
        "rpds",
        # ruamel (YAML) reaches the graph through tai42_kit.utils.data.
        "ruamel",
        "six",
        # anyio imports sniffio where it is installed: the test-only skeleton's closure installs it.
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
