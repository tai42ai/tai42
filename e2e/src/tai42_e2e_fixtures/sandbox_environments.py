"""The prepared environments of the fake sandbox provider: one directory each under its root.

An environment is ``.prepared/<cache key>``, the key's colon written as a dash: its definition, and one command per
``pip`` and ``npm`` package in the directory the kit's layout puts that list's commands in, the directory then being
the environment's mount. The workspace-key charset forbids a leading dot, so no disk is ever named like the control
directory.
"""

from __future__ import annotations

import os
from pathlib import Path

from tai42_contract.sandbox import PreparedEnvironment, SandboxError
from tai42_kit.sandbox import ReadyEnvironment
from tai42_kit.sandbox.environment import path_entries

from tai42_e2e_fixtures.sandbox_disks import make_dir, remove_tree

_PREPARED_SUBDIR = ".prepared"
_DEFINITION = "definition.json"

# A package's command: found by its bare name, it succeeds.
_PACKAGE_COMMAND = "#!/bin/sh\nexit 0\n"


def prepared_dir(root: str, cache_key: str) -> str:
    """The directory the environment of ``cache_key`` is materialised in under the provider's ``root``."""
    return os.path.join(root, _PREPARED_SUBDIR, cache_key.replace(":", "-", 1))


def prepared_cache_keys(root: str) -> list[str]:
    """The cache key of every environment directory standing under ``root``, one still being prepared among them."""
    parent = os.path.join(root, _PREPARED_SUBDIR)
    try:
        return [name.replace("-", ":", 1) for name in sorted(os.listdir(parent))]
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise SandboxError(f"the prepared environments in {parent!r} cannot be read: {exc}") from exc


def make_prepared(root: str, environment: PreparedEnvironment, cache_key: str) -> ReadyEnvironment:
    """Materialise ``environment`` over whatever stands under ``cache_key``; one it half-made it removes.

    The directory is the mount of a definition naming packages; one naming none is used as given, with no mount.
    """
    target = prepared_dir(root, cache_key)
    remove_tree(target)
    try:
        make_dir(target)
        # The definition's own fields: its cache key is derived from them, never read back.
        definition = environment.model_dump_json(exclude={"cache_key"})
        Path(target, _DEFINITION).write_text(definition, encoding="utf-8")
        venv_bin, node_bin = path_entries(target)
        _write_commands(venv_bin, environment.packages.pip)
        _write_commands(node_bin, environment.packages.npm)
    except (OSError, SandboxError) as exc:
        failed = SandboxError(f"sandbox could not prepare {cache_key} in {target!r}: {exc}")
        try:
            remove_tree(target)
        except SandboxError as left:
            failed.add_note(str(left))
        raise failed from exc
    packages = environment.packages.pip or environment.packages.npm
    return ReadyEnvironment(mount=target if packages else None, provider_ref={"directory": target})


def _write_commands(directory: str, packages: list[str]) -> None:
    """Write in ``directory`` one executable command named after each of ``packages``."""
    if not packages:
        return
    make_dir(directory)
    for package in packages:
        command = Path(directory, package)
        command.write_text(_PACKAGE_COMMAND, encoding="utf-8")
        command.chmod(0o755)


def remove_prepared(root: str, cache_key: str) -> None:
    """Remove the directory of ``cache_key``; one not there is the removal done."""
    remove_tree(prepared_dir(root, cache_key))


def prepared_image(root: str, cache_key: str) -> str | None:
    """The image the environment prepared under ``cache_key`` was prepared from."""
    definition = Path(prepared_dir(root, cache_key), _DEFINITION)
    try:
        return PreparedEnvironment.model_validate_json(definition.read_text(encoding="utf-8")).image
    except OSError as exc:
        raise SandboxError(f"the prepared environment {cache_key} has no definition: {exc}") from exc


__all__ = ["make_prepared", "prepared_cache_keys", "prepared_dir", "prepared_image", "remove_prepared"]
