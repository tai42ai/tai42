"""The import roots the shipped ``tai42_sandbox_local`` may reach.

The shared platform substrate, its dependency closure and the standard library -- no third-party
runtime root of its own, since the direct/host provider drives the host with the standard library.
"""

from __future__ import annotations

from pathlib import Path

import check_import_graph as import_graph
import pytest

# The shipped package and the public first-party packages it may import.
PACKAGE = "tai42_sandbox_local"
ALLOWED_FIRST_PARTY = frozenset({PACKAGE, "tai42_contract", "tai42_kit"})

# Every third-party root the shipped graph pulls in — the declared runtime
# dependencies (pydantic / pydantic-settings) plus their resolved closure, and
# anyio, which tai42-kit's sandbox substrate imports for its shielded waits. The
# provider adds NO third-party root of its own (it uses only the standard library
# for host subprocesses and filesystem work).
ALLOWED_THIRD_PARTY = frozenset(
    {
        "annotated_types",
        "anyio",
        "dotenv",
        "pydantic",
        "pydantic_core",
        "pydantic_settings",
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
