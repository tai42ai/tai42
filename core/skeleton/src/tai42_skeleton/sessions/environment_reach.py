"""A template's environment within its kind, the acting person's environment reach and the deployment's images.

An environment is set only where it names an image or a package; one that sets nothing needs no
reach. The kind, the person's reach and the images are read at each call.
"""

from __future__ import annotations

from tai42_contract.sessions import TemplateEnvironment
from tai42_kit.sandbox.settings import sandbox_settings

from tai42_skeleton.access_control.user import acting_principal
from tai42_skeleton.operations.errors import BadRequestError, OperationFailedError
from tai42_skeleton.operations.limits import NO_PRINCIPAL_ACTS, effective_limits
from tai42_skeleton.sessions.kind_registry import kind_takes_custom_image

_BASE_REACH_REFUSAL = "your environment reach is the base image only; packages or an image are not yours to set"


def _sets_anything(environment: TemplateEnvironment) -> bool:
    packages = environment.packages
    named_package = packages is not None and bool(packages.apt or packages.pip or packages.npm)
    return environment.image is not None or named_package


async def refuse_environment_beyond_reach(kind: str, environment: TemplateEnvironment) -> None:
    """Return where the acting person may set ``environment`` on a template of ``kind``; raise where they may not.

    Raises :class:`BadRequestError` naming ``environment`` as ``field`` where an image is named and
    the kind takes no custom image, :class:`OperationFailedError` where an environment is set and no
    principal acts, and :class:`BadRequestError` naming ``environment`` as ``field`` where the
    person's reach is ``base`` or the image is not one of the deployment's images.
    """
    if not _sets_anything(environment):
        return
    if environment.image is not None and not kind_takes_custom_image(kind):
        raise BadRequestError(f"kind {kind} takes no custom image", extra={"field": "environment"})
    principal_id = acting_principal()
    if principal_id is None:
        raise OperationFailedError(NO_PRINCIPAL_ACTS)
    if (await effective_limits(principal_id)).values.environment_reach == "base":
        raise BadRequestError(_BASE_REACH_REFUSAL, extra={"field": "environment"})
    image = environment.image
    images = sandbox_settings().images
    if image is not None and image not in images:
        allowed = ", ".join(images) if images else "none is set"
        raise BadRequestError(
            f"image {image} is not one of the deployment's allowed images ({allowed})",
            extra={"field": "environment"},
        )


__all__ = ["refuse_environment_beyond_reach"]
