"""The import-graph check of a shipped plugin package: every import root it reaches is on its allowlist.

Two walks judge the package against one allow rule. The runtime walk imports the package and
every submodule in a fresh interpreter and reads the roots left in ``sys.modules``; running it in
a subprocess that imports only the package keeps out every root the calling process holds. The
static walk parses every source file and collects import roots at any nesting depth, catching an
import in a function body, a class body or a ``TYPE_CHECKING`` block that a plain import never
runs. A root is allowed when it is in the standard library, on the allowlist, or an interpreter
artifact.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

# Interpreter/compiler/virtual-env roots that land in ``sys.modules`` as ambient side effects. Their
# exact names are build/platform/version specific (a mypyc module group is hash-named, the cython
# runtime carries its version, sysconfigdata carries the platform), so they are matched by shape,
# never by literal.
ARTIFACT_ROOTS = frozenset({"__main__", "__mp_main__", "cython_runtime", "_virtualenv"})

# The walk program: bind a stub app to the ``tai42_app`` handle (a plugin registers through
# it at import time, so it is bound first, as the host binds it), import the package and every
# submodule, then print every imported root. A submodule that fails to import exits non-zero.
_RUNTIME_WALK = """
import importlib
import pkgutil
import sys

from tai42_contract.app import tai42_app


class _StubApp:
    # Accepts every registration seam the plugin reaches for at import time:
    # attribute access yields another stub, a call with a single callable
    # argument behaves as a bare decorator, and any other call behaves as a
    # decorator factory.
    def __getattr__(self, name):
        return _StubApp()

    def __call__(self, *args, **kwargs):
        if len(args) == 1 and not kwargs and callable(args[0]):
            return args[0]
        return _StubApp()


tai42_app.bind(_StubApp())

package = importlib.import_module(sys.argv[1])
for module_info in pkgutil.walk_packages(package.__path__, prefix=package.__name__ + "."):
    importlib.import_module(module_info.name)

for root in sorted({name.partition(".")[0] for name in sys.modules}):
    print(root)
"""


class ImportWalkError(RuntimeError):
    """The runtime walk's interpreter exited non-zero: the walk program, or an import it made, failed."""


def is_runtime_artifact(root: str) -> bool:
    """Whether ``root`` is an interpreter, compiler or virtual-env root rather than a dependency."""
    return root in ARTIFACT_ROOTS or root.endswith("__mypyc") or root.startswith(("_cython_", "_sysconfigdata"))


def is_allowed_root(root: str, allowed: frozenset[str]) -> bool:
    """Whether ``root`` is in the standard library, in ``allowed``, or an interpreter artifact."""
    return root in sys.stdlib_module_names or root in allowed or is_runtime_artifact(root)


def package_source_root(member: Path, package: str) -> Path:
    """The source directory of ``package`` under the ``src`` layout of the workspace member ``member``."""
    root = member.joinpath("src", *package.split("."))
    if not root.is_dir():
        raise FileNotFoundError(f"shipped package source not found at {root}")
    return root


def static_import_roots(source_root: Path) -> dict[str, set[str]]:
    """Map each import root named in the sources under ``source_root`` to the files that name it.

    Walks the full AST of every source file, so an import nested inside a function body, a class
    body or a conditional block is collected exactly like a module-level one. Relative imports
    address the package itself and carry no root to check.
    """
    paths = sorted(source_root.rglob("*.py"))
    if not paths:
        raise FileNotFoundError(f"no source files found under {source_root}")
    roots: dict[str, set[str]] = {}
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module] if node.level == 0 and node.module else []
            else:
                continue
            for name in names:
                roots.setdefault(name.partition(".")[0], set()).add(str(path.relative_to(source_root)))
    return roots


def static_import_offenders(source_root: Path, allowed: frozenset[str]) -> dict[str, list[str]]:
    """Each root the sources under ``source_root`` name that is not allowed, with the files naming it."""
    return {
        root: sorted(files)
        for root, files in static_import_roots(source_root).items()
        if not is_allowed_root(root, allowed)
    }


def runtime_import_offenders(package: str, allowed: frozenset[str]) -> list[str]:
    """Each root importing ``package`` and every submodule loads that is not allowed, sorted.

    The walk runs under this interpreter, so it judges the environment the caller runs in. Raises
    :class:`ImportWalkError` with the walk's output when the walk exits non-zero.
    """
    result = subprocess.run(  # noqa: S603 fixed argv: this interpreter, the walk program, a package name
        [sys.executable, "-c", _RUNTIME_WALK, package],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise ImportWalkError(
            f"importing the shipped {package} graph failed:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return [root for root in result.stdout.splitlines() if root and not is_allowed_root(root, allowed)]
