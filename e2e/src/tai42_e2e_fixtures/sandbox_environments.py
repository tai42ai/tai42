"""The prepared environments of the fake sandbox provider: one directory each under its root.

An environment is ``.prepared/<cache key>``, the key's colon written as a dash: its definition, and the home a new
home is seeded from, which names the environment it came from. The workspace-key charset forbids a leading dot, so no
disk is ever named like the control directory.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from tai42_contract.sandbox import PreparedEnvironment, PreparedEnvironmentRef, SandboxError
from tai42_kit.sandbox import ReadyEnvironment

from tai42_e2e_fixtures.sandbox_disks import make_dir, remove_tree

_PREPARED_SUBDIR = ".prepared"
_DEFINITION = "definition.json"
_HOME = "home"
_HOME_MARK = ".prepared-environment"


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
    """Materialise ``environment`` over whatever stands under ``cache_key``; one it half-made it removes."""
    target = prepared_dir(root, cache_key)
    home = os.path.join(target, _HOME)
    remove_tree(target)
    try:
        make_dir(home)
        # The definition's own fields: its cache key is derived from them, never read back.
        definition = environment.model_dump_json(exclude={"cache_key"})
        Path(target, _DEFINITION).write_text(definition, encoding="utf-8")
        Path(home, _HOME_MARK).write_text(cache_key, encoding="utf-8")
    except (OSError, SandboxError) as exc:
        failed = SandboxError(f"sandbox could not prepare {cache_key} in {target!r}: {exc}")
        try:
            remove_tree(target)
        except SandboxError as left:
            failed.add_note(str(left))
        raise failed from exc
    return ReadyEnvironment(mount=None, provider_ref={"directory": target})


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


def make_home(root: str, home: str, prepared: PreparedEnvironmentRef | None) -> None:
    """Make the directory ``home``, seeded from the home of ``prepared`` where given; one standing is left as it is."""
    if os.path.isdir(home):
        return
    if prepared is None:
        make_dir(home)
        return
    source = os.path.join(prepared_dir(root, prepared.cache_key), _HOME)
    if not os.path.isdir(source):
        raise SandboxError(f"the prepared environment {prepared.cache_key} has no home at {source!r}")
    try:
        shutil.copytree(source, home)
    except OSError as exc:
        raise SandboxError(f"sandbox could not seed the home {home!r} from {source!r}: {exc}") from exc


__all__ = ["make_home", "make_prepared", "prepared_cache_keys", "prepared_dir", "prepared_image", "remove_prepared"]
