"""The layout of a prepared environment under its mount.

The ``pip`` packages stand in a Python virtual environment and the ``npm`` packages under an npm prefix of
their own, side by side under the mount and outside the home, which a persistent session's home disk holds.
"""

from __future__ import annotations

import posixpath

from tai42_contract.sandbox import PreparedEnvironment, SandboxError


def materialisation_commands(definition: PreparedEnvironment, mount: str) -> list[list[str]]:
    """The commands, in order, that install ``definition``'s ``pip`` and ``npm`` packages under ``mount``.

    ``mount`` is the absolute path a session finds the environment at: a virtual environment holds its own path.
    The commands need ``python`` with its ``venv`` for ``pip`` packages and ``npm`` for ``npm`` ones; a definition
    with neither gives none, whatever its ``mount``. A ``mount`` that ``PATH`` cannot carry is refused where there
    are packages to install under it.
    """
    packages = definition.packages
    commands: list[list[str]] = []
    if packages.pip:
        commands.append(["python", "-m", "venv", _venv(mount)])
        commands.append([posixpath.join(_venv(mount), "bin", "pip"), "install", *packages.pip])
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
