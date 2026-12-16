"""The layout of a prepared environment under its mount.

The ``pip`` packages stand in a Python virtual environment and the ``npm`` packages under an npm prefix of
their own, side by side under the mount and outside the home, which a persistent session's home disk holds.
The virtual environment adds to the ``python3`` that makes it: every package that ``python3`` imports stays
importable, an installed one first.
"""

from __future__ import annotations

import posixpath

from tai42_contract.sandbox import PreparedEnvironment, SandboxError

# Run by the ``python3`` that made the virtual environment its one argument names. ``venv`` layers on the base
# interpreter alone, so where that ``python3`` is itself a virtual environment its own site directories are added by
# a ``.pth`` file; for a system interpreter the file is empty. ``posix_prefix`` is the layout ``venv`` makes, under a
# name every supported Python has.
_BASE_PTH = (
    "import os, pathlib, site, sys, sysconfig; "
    "own = site.getsitepackages([sys.prefix]) if sys.prefix != sys.base_prefix else []; "
    "lines = [f'import site; site.addsitedir({directory!a})\\n' for directory in own if os.path.isdir(directory)]; "
    "bases = dict.fromkeys(('base', 'platbase'), sys.argv[1]); "
    "target = pathlib.Path(sysconfig.get_path('purelib', 'posix_prefix', bases), 'base.pth'); "
    "target.write_text(''.join(lines))"
)


def materialisation_commands(definition: PreparedEnvironment, mount: str) -> list[list[str]]:
    """The commands, in order, that install ``definition``'s ``pip`` and ``npm`` packages under ``mount``.

    ``mount`` is the absolute path a session finds the environment at: a virtual environment holds its own path.
    The commands need ``python3`` with its ``venv`` for ``pip`` packages and ``npm`` for ``npm`` ones; a definition
    with neither gives none, whatever its ``mount``. A ``mount`` that ``PATH`` cannot carry is refused where there
    are packages to install under it.
    """
    packages = definition.packages
    commands: list[list[str]] = []
    if packages.pip:
        commands.append(["python3", "-m", "venv", "--system-site-packages", _venv(mount)])
        # Before the install, so ``pip`` resolves the packages against those a session imports. ``-s`` leaves out
        # the user site of whoever runs the commands: a session has another home, so it imports nothing from there.
        commands.append(["python3", "-c", _BASE_PTH, _venv(mount)])
        python, pip = (posixpath.join(_venv(mount), "bin", name) for name in ("python3", "pip"))
        commands.append([python, "-s", pip, "install", *packages.pip])
    if packages.npm:
        # Without ``-g`` npm makes no ``bin`` directory under the prefix.
        commands.append(["npm", "install", "-g", "--prefix", _npm_prefix(mount), *packages.npm])
    if commands:
        _check_path_carries(mount)
    return commands


def path_entries(mount: str) -> tuple[str, ...]:
    """The directories under ``mount`` that hold the commands of the installed packages, in ``PATH``'s order.

    A ``mount`` that ``PATH`` cannot carry is refused.
    """
    _check_path_carries(mount)
    return (posixpath.join(_venv(mount), "bin"), posixpath.join(_npm_prefix(mount), "bin"))


def _check_path_carries(mount: str) -> None:
    if ":" in mount:
        raise SandboxError(
            f"a prepared environment cannot be mounted at {mount}: PATH separates its entries by ':', "
            "so no command installed there would be found"
        )


def _venv(mount: str) -> str:
    return posixpath.join(mount, "venv")


def _npm_prefix(mount: str) -> str:
    return posixpath.join(mount, "node")
