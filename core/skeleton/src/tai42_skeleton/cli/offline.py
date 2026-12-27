"""Offline ``tai`` validators that need the server's own models — no server run.

``manifest validate`` and ``config lint`` load a manifest file and run it through
the in-repo :class:`Manifest` model, its ``!ENV`` markers resolved from the process
env and the stored settings as a boot resolves them. Neither checks a setting. These
validate the SERVER's config against the server's own types, so they live here (in the
server package) and are contributed to the ``tai`` command through the local command
group — the standalone client cannot run them.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

import typer


def _apply_stored_env() -> None:
    """Apply the stored settings to this process as a boot does; a store that cannot be applied is a usage error."""
    from tai42_skeleton.app.applied_env import apply_stored_env
    from tai42_skeleton.config import ConfigManagerFactory

    try:
        apply_stored_env(ConfigManagerFactory.create())
    except Exception as exc:
        raise typer.BadParameter(f"could not apply the stored settings: {exc}") from exc


def _parse_manifest(parse: Callable[[str], Any], text: str, target: str) -> Any:
    """``parse`` of the manifest ``text``; its fault is a usage error that holds nothing of the text."""
    from tai42_skeleton.manifest.refusals import InvalidManifestError, parse_manifest_text

    try:
        return parse_manifest_text(parse, text, target)
    except InvalidManifestError as exc:
        raise typer.BadParameter(str(exc), param_hint="FILE") from None


def validate_manifest_file(path: str | Path) -> None:
    """Validate a manifest file against the in-repo :class:`Manifest` model, OFFLINE.

    Applies the stored settings under the process env (:func:`_apply_stored_env`), loads the
    YAML (expanding ``!ENV`` tags exactly as the runtime read does), refuses
    any required ``!ENV`` marker left dangling against that env (so an offline
    validation catches the cold-boot phantom ``"N/A"``, naming each var + json-pointer),
    then runs ``Manifest.model_validate``, then refuses a ``tools`` row of an item that
    declares a connector and names none, the item read import-free from the installed
    packages' specs. Any failure is a usage error; one of the YAML or the model names the place,
    or each refused field and its rule — its kind alone where the rule's words could tell a value an
    ``!ENV`` marker gave — and never such a value. No server, database, or Redis is touched.
    """
    from pydantic import ValidationError
    from tai42_kit.db import MigrationDiscoveryError
    from tai42_kit.utils.data import load_manifest, parse_manifest_expanded

    from tai42_skeleton.config.boundary import refuse_dangling_env_markers
    from tai42_skeleton.db.discovery import manifest_plugin_specs
    from tai42_skeleton.manifest import Manifest
    from tai42_skeleton.manifest.refusals import manifest_refusal
    from tai42_skeleton.marketplace.environments.current_builds import process_search_path
    from tai42_skeleton.marketplace.errors import PluginsDirError
    from tai42_skeleton.marketplace.installed_packages import InstalledMetadataError, installed_packages
    from tai42_skeleton.marketplace.row_connectors import refuse_tools_rows_missing_their_connector

    _apply_stored_env()
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except FileNotFoundError as exc:
        raise typer.BadParameter(f"manifest file not found: {path}", param_hint="FILE") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise typer.BadParameter(f"could not read manifest YAML: {exc}", param_hint="FILE") from exc
    target = f"the manifest at {path}"
    raw = _parse_manifest(parse_manifest_expanded, text, target)
    if not isinstance(raw, dict):
        raise typer.BadParameter("manifest must be a YAML mapping", param_hint="FILE")
    # Scan the PRESERVED view (markers intact) so a dangling required marker is named
    # before the expanded projection silently carries an "N/A".
    preserved = _parse_manifest(load_manifest, text, target)
    try:
        refuse_dangling_env_markers(preserved, os.environ)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="FILE") from exc
    try:
        manifest = Manifest.model_validate(raw)
    except ValidationError as exc:
        raise typer.BadParameter(manifest_refusal(target, exc, preserved), param_hint="FILE") from None
    try:
        specs = manifest_plugin_specs(manifest, installed_packages(process_search_path()))
    except (MigrationDiscoveryError, InstalledMetadataError, PluginsDirError) as exc:
        raise typer.BadParameter(f"could not read the installed plugins: {exc}") from exc
    try:
        refuse_tools_rows_missing_their_connector(manifest, [spec for spec, _package_root in specs.values()])
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="FILE") from exc


def manifest_validate(
    file: Annotated[Path, typer.Argument(dir_okay=False, help="Path to a manifest.yml file.")],
) -> None:
    """Validate a manifest file against the Manifest model, OFFLINE (no server).

    Loads the YAML (expanding ``!ENV`` tags from the environment and the stored settings,
    as the server does) and runs ``Manifest.model_validate``. A broken manifest exits non-zero, naming
    each refused field and its rule — its kind alone where the rule's words could tell a value an
    ``!ENV`` marker gave — and never such a value; a valid one prints a confirmation.

    Example: ``tai manifest validate config/manifest.yml``
    """
    validate_manifest_file(file)
    typer.echo(f"Manifest {file} is valid.", err=True)


def config_lint(
    file: Annotated[
        str | None, typer.Argument(help="Manifest file to validate; defaults to $TAI_MANIFEST_PATH when set.")
    ] = None,
) -> None:
    """Lint a manifest file OFFLINE, the one the server is set to use by default.

    Validates the manifest file against the ``Manifest`` model (a broken manifest
    fails loudly, naming each refused field and its rule — its kind alone where the rule's words
    could tell a value an ``!ENV`` marker gave — and never such a value). It checks no settings.
    No server is started.

    Example: ``tai config lint config/manifest.yml``
    """
    from tai42_skeleton.settings.settings import CoreSettings

    manifest_path = file or CoreSettings().manifest_path
    if manifest_path is not None:
        validate_manifest_file(manifest_path)
        typer.echo(f"Manifest {manifest_path} is valid.", err=True)
    else:
        typer.echo("No manifest file given and TAI_MANIFEST_PATH is unset; skipping manifest shape check.", err=True)
