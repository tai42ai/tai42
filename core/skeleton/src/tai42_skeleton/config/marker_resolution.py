"""The resolved view of a document's ``!ENV`` markers under the settings env in force.

A change is judged under the env it would leave, resolved as the process that holds that env resolves
its manifest, so what is judged is what the process will run on.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from tai42_kit.settings import settings_env
from tai42_kit.utils.data import dump_manifest
from tai42_kit.utils.data.env_marker_resolution import resolve_markers

from tai42_skeleton.manifest.refusals import parse_manifest_text

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ruamel.yaml.comments import CommentedMap


def resolved_document(document: Mapping[str, Any], target: str) -> dict[str, Any]:
    """``document`` with its ``!ENV`` markers resolved against the settings env in force, structure otherwise intact.

    A value its YAML tag does not take is an
    :class:`~tai42_skeleton.manifest.refusals.InvalidManifestError` that names ``target``, never the value.
    """
    text = dump_manifest(cast("CommentedMap", document))
    resolved = parse_manifest_text(lambda held: resolve_markers(held, settings_env()), text, target)
    return cast("dict[str, Any]", resolved or {})
