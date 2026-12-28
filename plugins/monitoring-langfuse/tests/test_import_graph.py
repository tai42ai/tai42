"""The import roots the shipped ``tai42_monitoring_langfuse`` may reach: those on its allowlist."""

from __future__ import annotations

from pathlib import Path

import check_import_graph as import_graph
import pytest

# The shipped package and the public first-party packages it may import.
PACKAGE = "tai42_monitoring_langfuse"
ALLOWED_FIRST_PARTY = frozenset({PACKAGE, "tai42_contract", "tai42_kit"})

# Third-party roots the shipped graph pulls in: declared runtime deps plus their
# resolved closure. Compiled extensions appear under their registered top-level
# name (e.g. ``_cffi_backend`` from ``cffi``, ``_openssl`` from ``cryptography``).
ALLOWED_THIRD_PARTY = frozenset(
    {
        "annotated_types",
        "anyio",
        "certifi",
        "charset_normalizer",
        "click",
        "distro",
        "dotenv",
        "google",
        "httpx",
        "idna",
        "jsonpatch",
        "jsonpointer",
        "langchain",
        "langchain_core",
        "langgraph",
        "langsmith",
        "meteorjson",
        "opentelemetry",
        "ormsgpack",
        "packaging",
        "pydantic",
        "pydantic_core",
        "pydantic_settings",
        "pygments",
        "requests",
        "requests_toolbelt",
        "rich",
        "sniffio",
        "typing_extensions",
        "typing_inspection",
        "urllib3",
        "uuid_utils",
        "xxhash",
        "zstandard",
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
