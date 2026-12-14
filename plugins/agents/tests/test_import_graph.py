"""Import-graph guard for the shipped package.

Two complementary walks assert the same rule: every import root reachable from
``tai42_agents`` on the server is on the allowlist. The rule (see the README): the shipped
package imports ``tai42-contract`` + ``tai42-kit`` + the agent runtime (deepagents /
langgraph / langchain-core / langchain / langchain-anthropic / pydantic) and their
dependency closure ONLY, plus the Python standard library. Anything else --
``tai42-skeleton`` (which sits a layer above and must never be pulled in) or any
package that is not a declared dependency of the shipped wheel -- is absent from
the allowlist and fails the test loudly.

The runtime walk imports ``tai42_agents`` and every submodule in a fresh
subprocess, then inspects ``sys.modules``. Running it in a subprocess that
imports ONLY ``tai42_agents`` means the assertion covers the SHIPPED package's
true import closure and never observes roots that a sibling test module or a
conftest pulled into this process's global ``sys.modules`` (e.g. a future
integration test that takes tai42-skeleton as a dev dependency). A submodule that
fails to import raises loudly and fails the test too.

The static walk parses every shipped source file and collects import roots at
ANY nesting depth. This is what catches an import that the runtime walk cannot
see: one placed inside a function body, a class body, or a ``TYPE_CHECKING``
block never executes on a plain package import, so it would leave no trace in
``sys.modules``. Both walks share one allowlist, so neither is a weaker gate.

The engine's sources, ``claude_code/engine/*.py``, are a graph of their own: they
run inside the sandbox session, where ``tai42_agents`` is not installed. The
static walk holds them to the standard library, ``claude_agent_sdk`` and ``mcp``, the
SDK's own requirement, and to their own directory, which a relative import must not
leave. Their directory has no ``__init__.py``, so the runtime walk imports an engine
module only where a server module does.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

# The shipped package and the public first-party packages it may import.
PACKAGE = "tai42_agents"
ALLOWED_FIRST_PARTY = frozenset({PACKAGE, "tai42_contract", "tai42_kit"})

# The agent runtime and its full dependency closure -- every third-party root
# the shipped ``tai42_agents`` graph pulls in. This mirrors the resolved runtime
# environment: adding a runtime dependency that brings a new root means adding
# that root here, but only when it is a genuine dependency of the shipped
# package -- the walks below are never widened just to make the test pass.
ALLOWED_THIRD_PARTY = frozenset(
    {
        "annotated_types",
        "anthropic",
        "anyio",
        "attr",
        "attrs",
        "beartype",
        "bracex",
        "cachetools",
        "certifi",
        "charset_normalizer",
        "click",
        "deepagents",
        "distro",
        "docstring_parser",
        "dotenv",
        "exceptiongroup",
        "filetype",
        "httpx",
        "httpx_sse",
        "idna",
        "jiter",
        "jsonpatch",
        "jsonpointer",
        "jsonschema",
        "jsonschema_specifications",
        "key_value",
        "langchain",
        "langchain_anthropic",
        "langchain_core",
        "langchain_protocol",
        "langgraph",
        "langgraph_sdk",
        "langsmith",
        "orjson",
        "ormsgpack",
        "packaging",
        # tai42_kit's compute pool, which runs the kit's jq evaluation in worker processes.
        "pebble",
        "platformdirs",
        "pydantic",
        "pydantic_core",
        "pydantic_settings",
        "pygments",
        "python_multipart",
        "referencing",
        "requests",
        "requests_toolbelt",
        "rfc3339_validator",
        "rich",
        "rpds",
        "ruamel",
        "six",
        "sniffio",
        "sse_starlette",
        "starlette",
        "tenacity",
        "typing_extensions",
        "typing_inspection",
        "urllib3",
        "uuid_utils",
        "uvicorn",
        "watchfiles",
        "wcmatch",
        "websockets",
        "xxhash",
        "yaml",
        "zstandard",
    }
)

# The engine's code, and the third-party roots the sandbox session installs for it: the SDK and its
# requirement ``mcp``.
ENGINE_DIRECTORY = Path("claude_code", "engine")
ENGINE_ALLOWED_THIRD_PARTY = frozenset({"claude_agent_sdk", "mcp"})

# The root a relative import out of the walked package is mapped to.
OUT_OF_PACKAGE = "<out of the package>"

# Interpreter, compiler, and virtual-env roots that land in ``sys.modules`` as
# ambient side effects of importing compiled extensions or running under a
# virtual environment. They are not dependency packages, and their exact names
# are build/platform/version specific (a mypyc module group is hash-named, the
# cython runtime carries its version, sysconfigdata carries the platform), so
# they are matched by shape, never by literal.
_ARTIFACT_ROOTS = frozenset({"__main__", "__mp_main__", "cython_runtime", "_virtualenv"})


def _is_runtime_artifact(root: str) -> bool:
    return root in _ARTIFACT_ROOTS or root.endswith("__mypyc") or root.startswith(("_cython_", "_sysconfigdata"))


def _allowed(root: str) -> bool:
    return (
        root in sys.stdlib_module_names
        or root in ALLOWED_FIRST_PARTY
        or root in ALLOWED_THIRD_PARTY
        or _is_runtime_artifact(root)
    )


def _allowed_in_engine(root: str) -> bool:
    return root in sys.stdlib_module_names or root in ENGINE_ALLOWED_THIRD_PARTY


# Program run in the subprocess: install a meta-path finder that simulates the
# shipped install (below), bind a stub app to the ``tai42_app`` handle (the agent
# modules register through ``tai42_app.agents.agent(name)`` or ``tai42_app.agent_kinds.register``
# at import time, so the handle must be bound first, exactly as the host binds it before importing a
# manifest module), import tai42_agents and every submodule, then print each
# imported root that is NOT on the allowlist.
#
# The finder makes the walk deterministic regardless of what the shared workspace
# venv holds: it blocks every non-stdlib, non-allowlisted root, so an OPTIONAL
# third-party integration inside a dependency (e.g. urllib3's ``import socks``,
# tenacity's tornado hook) degrades exactly as it would on a clean install -- its
# library swallows the ImportError -- instead of leaking a co-installed but
# undeclared package into the graph. A REQUIRED non-allowlisted import is not
# swallowed: the finder's ImportError propagates as an uncaught exception, so the
# submodule import crashes the walk (the pre-existing failed-import handling) and
# the non-zero exit names the root in the parent's failure.
_CHILD_PROGRAM = f"""
import importlib
import pkgutil
import sys

PACKAGE = {PACKAGE!r}
ALLOWED_FIRST_PARTY = {set(ALLOWED_FIRST_PARTY)!r}
ALLOWED_THIRD_PARTY = {set(ALLOWED_THIRD_PARTY)!r}
_ARTIFACT_ROOTS = {set(_ARTIFACT_ROOTS)!r}


def _is_runtime_artifact(root):
    return (
        root in _ARTIFACT_ROOTS
        or root.endswith("__mypyc")
        or root.startswith(("_cython_", "_sysconfigdata"))
    )


def _allowed(root):
    return (
        root in sys.stdlib_module_names
        or root in ALLOWED_FIRST_PARTY
        or root in ALLOWED_THIRD_PARTY
        or _is_runtime_artifact(root)
    )


class _CleanEnvFinder:
    # A non-stdlib, non-allowlisted root is treated as not installed, so importing
    # it raises like a clean shipped environment: an optional integration is caught
    # by its own library and degrades, a required import propagates and fails loudly.
    def find_spec(self, fullname, path=None, target=None):
        root = fullname.partition(".")[0]
        if _allowed(root):
            return None
        raise ModuleNotFoundError(
            root + " is not a dependency of the shipped {PACKAGE} wheel; "
            "blocked to simulate the clean install",
            name=fullname,
        )


sys.meta_path.insert(0, _CleanEnvFinder())

from tai42_contract.app import tai42_app


class _StubAgents:
    def agent(self, name, tags=None, meta=None):
        def decorator(agent_cls):
            return agent_cls

        return decorator


class _StubAgentKinds:
    def register(self, kind):
        pass


class _StubTools:
    def tool(self, *args, **kwargs):
        def decorator(func):
            return func

        if args and callable(args[0]):
            return decorator(args[0])
        return decorator


class _StubApp:
    agents = _StubAgents()
    agent_kinds = _StubAgentKinds()
    tools = _StubTools()


tai42_app.bind(_StubApp())

package = importlib.import_module(PACKAGE)
for module_info in pkgutil.walk_packages(package.__path__, prefix=package.__name__ + "."):
    importlib.import_module(module_info.name)

offenders = sorted(
    root for root in {{name.partition(".")[0] for name in sys.modules}} if not _allowed(root)
)
for name in offenders:
    print(name)
"""


def _source_root() -> Path:
    root = Path(__file__).resolve().parents[1] / "src" / PACKAGE
    assert root.is_dir(), f"shipped package source not found at {root}"
    return root


def _sources() -> tuple[list[Path], list[Path]]:
    """The shipped source files: the server's, and the engine's."""
    source_root = _source_root()
    engine = source_root / ENGINE_DIRECTORY
    paths = sorted(source_root.rglob("*.py"))
    return [path for path in paths if engine not in path.parents], [path for path in paths if engine in path.parents]


def _static_import_roots(paths: list[Path], package: Path) -> dict[str, set[str]]:
    """Map each import root in ``paths``, the files of ``package``, to the files that import it.

    Walks the full AST of every source file, so an import nested inside a
    function body, a class body, or a conditional block is collected exactly
    like a module-level one. A relative import within ``package`` carries no root
    to check; one that leaves it is its own root, ``OUT_OF_PACKAGE``.
    """
    roots: dict[str, set[str]] = {}
    assert paths, f"no source files to read under {package}"
    for path in paths:
        within = path.relative_to(package)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level > len(within.parts):
                    names = [OUT_OF_PACKAGE]
                else:
                    names = [node.module] if node.level == 0 and node.module else []
            else:
                continue
            for name in names:
                roots.setdefault(name.partition(".")[0], set()).add(str(within))
    return roots


@pytest.mark.scoped_install
def test_shipped_package_imports_only_allowlisted_roots() -> None:
    result = subprocess.run(
        [sys.executable, "-c", _CHILD_PROGRAM],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"importing the shipped tai42_agents graph failed:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )

    offenders = [line for line in result.stdout.splitlines() if line]
    assert offenders == [], f"non-allowlisted roots in the tai42_agents module graph: {offenders}"


def test_server_sources_name_only_allowlisted_roots() -> None:
    server, _ = _sources()
    offenders = {
        root: sorted(files)
        for root, files in _static_import_roots(server, _source_root()).items()
        if not _allowed(root)
    }
    assert offenders == {}, f"non-allowlisted import roots in the tai42_agents server sources: {offenders}"


def test_engine_sources_name_only_what_the_session_installs() -> None:
    _, engine = _sources()
    roots = _static_import_roots(engine, _source_root() / ENGINE_DIRECTORY)
    offenders = {root: sorted(files) for root, files in roots.items() if not _allowed_in_engine(root)}
    assert offenders == {}, f"import roots of the engine's sources that the sandbox session does not hold: {offenders}"


def test_the_static_walk_sees_a_relative_import_that_leaves_the_package(tmp_path: Path) -> None:
    (tmp_path / "inner").mkdir()
    (tmp_path / "top.py").write_text("from .inner import leaf\n\n\ndef late():\n    from ..outside import name\n")
    (tmp_path / "inner" / "leaf.py").write_text("from ..top import late\n")
    assert _static_import_roots(sorted(tmp_path.rglob("*.py")), tmp_path) == {OUT_OF_PACKAGE: {"top.py"}}
