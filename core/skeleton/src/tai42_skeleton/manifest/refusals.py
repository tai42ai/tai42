"""The one reader of the configured manifest, and the one error an unreadable or invalid manifest is refused with.

The error's text is the manifest's name beside the kit's rendering of the refusal read against the manifest as
written, beside the line and column its YAML breaks at, or beside the fault of a value its YAML tag does not take.
It never holds a value an ``!ENV`` marker gave.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

import yaml
from pydantic import ValidationError
from ruamel.yaml.error import MarkedYAMLError as PreservedMarkedYAMLError
from ruamel.yaml.error import YAMLError as PreservedYAMLError
from tai42_contract.config.manager import ConfigManager
from tai42_contract.errors import CallerFacingError
from tai42_kit.model_refusals import refusals_text
from tai42_kit.utils.data import ManifestShapeError, ManifestTagError

from tai42_skeleton.manifest import Manifest


class InvalidManifestError(ValueError, CallerFacingError):
    """A manifest that cannot be read or is not valid.

    Its text names the manifest and what refuses it: the kit's rendering of its refused fields, the line and column
    its YAML breaks at, or the value its YAML tag does not take.
    """


def manifest_target(config_manager: ConfigManager) -> str:
    """The manifest ``config_manager`` reads, named by its path where it is a file."""
    from tai42_skeleton.config.file_manager import FileConfigManager

    path = config_manager.manifest_path if isinstance(config_manager, FileConfigManager) else None
    return f"the configured manifest at {path}" if path else "the configured manifest"


def manifest_refusal(target: str, exc: ValidationError, written: Mapping[str, Any] | list[Any]) -> str:
    """The refusal of the manifest ``target``, on one line: each refused field and the rule it breaks.

    ``written`` is the refused manifest with its ``!ENV`` markers kept; ``exc`` refused its resolved view.
    """
    return f"{target} is not a valid manifest: {refusals_text(Manifest, exc, given=written, markers=True)}"


def _yaml_refusal(target: str, exc: yaml.YAMLError | PreservedYAMLError) -> str:
    """The refusal of the text of the manifest ``target``, naming where it breaks; the parser's own words quote it."""
    mark = exc.problem_mark if isinstance(exc, (yaml.MarkedYAMLError, PreservedMarkedYAMLError)) else None
    place = "" if mark is None else f" at line {mark.line + 1}, column {mark.column + 1}"
    return f"{target} is not valid YAML{place}"


def _read_or_refuse[T](target: str, read: Callable[[], T]) -> T:
    """``read`` of the manifest ``target``; a YAML fault or a tag's fault is a :class:`InvalidManifestError`."""
    try:
        return read()
    except (yaml.YAMLError, PreservedYAMLError) as exc:
        raise InvalidManifestError(_yaml_refusal(target, exc)) from None
    except ManifestTagError as exc:
        raise InvalidManifestError(f"{target} holds {exc}") from None


def parse_manifest_text[T](parse: Callable[[str], T], text: str, target: str) -> T:
    """``parse`` of the text of the manifest ``target``; its fault is a :class:`InvalidManifestError`."""
    try:
        return _read_or_refuse(target, lambda: parse(text))
    except InvalidManifestError:
        raise
    except ManifestShapeError:
        raise InvalidManifestError(f"{target} is not a mapping") from None
    except Exception as exc:
        raise InvalidManifestError(f"{target} holds {ManifestTagError(exc)}") from None


def read_configured_manifest(config_manager: ConfigManager) -> Manifest:
    """The configured manifest, read in its resolved view and validated.

    A manifest that cannot be read or is not valid is a :class:`InvalidManifestError`; a missing one is the
    manager's ``FileNotFoundError``.
    """
    target = manifest_target(config_manager)
    resolved = _read_or_refuse(target, config_manager.read_manifest)
    try:
        return Manifest.model_validate(resolved)
    except ValidationError as exc:
        refused = exc
    # Read outside the handler: a fault of this read would carry the refusal, which quotes the values, as its context.
    written = read_configured_manifest_as_written(config_manager)
    raise InvalidManifestError(manifest_refusal(target, refused, written))


def read_configured_manifest_as_written(config_manager: ConfigManager) -> Mapping[str, Any] | list[Any]:
    """The configured manifest with its ``!ENV`` markers kept; an empty list where the document is no mapping.

    Text that is not YAML is a :class:`InvalidManifestError`; a missing manifest is the manager's
    ``FileNotFoundError``.
    """
    try:
        return _read_or_refuse(manifest_target(config_manager), config_manager.read_manifest_preserved)
    except TypeError:
        return []
