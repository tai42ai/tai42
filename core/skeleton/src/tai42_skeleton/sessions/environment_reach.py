"""A template's environment within its kind, a person's environment reach and the deployment's images: the refusals.

The template's save doors read them against the acting person's reach, the open seam against the
opener's reach as it is now. An environment is set only where it names an image or a package; one
that sets nothing needs no reach.
"""

from __future__ import annotations

from tai42_contract.sessions import TemplateEnvironment
from tai42_kit.sandbox.settings import sandbox_settings

from tai42_skeleton.operations.limits.defaults import EnvironmentReach
from tai42_skeleton.sessions.kind_registry import kind_takes_custom_image

_BASE_REACH_REFUSAL = "your environment reach is the base image only; packages or an image are not yours to set"


def environment_sets_anything(environment: TemplateEnvironment) -> bool:
    """Whether ``environment`` names an image or a package."""
    packages = environment.packages
    named_package = packages is not None and bool(packages.apt or packages.pip or packages.npm)
    return environment.image is not None or named_package


def environment_refusal(kind: str, environment: TemplateEnvironment, reach: EnvironmentReach) -> str | None:
    """Why ``environment`` is refused on a template of ``kind`` to a person of ``reach``, or ``None`` where it is not.

    The kind is read first, then the reach, then the deployment's images.
    """
    if not environment_sets_anything(environment):
        return None
    image = environment.image
    if image is not None and not kind_takes_custom_image(kind):
        return f"kind {kind} takes no custom image"
    if reach == "base":
        return _BASE_REACH_REFUSAL
    images = sandbox_settings().images
    if image is not None and image not in images:
        allowed = ", ".join(images) if images else "none is set"
        return f"image {image} is not one of the deployment's allowed images ({allowed})"
    return None


__all__ = ["environment_refusal", "environment_sets_anything"]
