"""A served reference of this deployment: the media id a url names on this platform, and the url of a media id."""

from __future__ import annotations

from tai42_contract.interactions import MEDIA_ID_RE, MEDIA_ROUTE_PREFIX

from tai42_skeleton.settings.public_base_url import normalise_public_base_url, public_base_url_settings


def deployment_media_id(url: str) -> str | None:
    """The media id ``url`` serves on this deployment, or ``None`` where it names no media of it.

    A served reference is the relative ``{MEDIA_ROUTE_PREFIX}{id}`` or the same path on the deployment's public
    base (``TAI_PUBLIC_BASE_URL``), its scheme and host compared as the base is normalised. Another host's served
    form, and any url while no public base is set but the relative form, names none.
    """
    head, prefix, media_id = url.rpartition(MEDIA_ROUTE_PREFIX)
    if not prefix or MEDIA_ID_RE.fullmatch(media_id) is None:
        return None
    if not head:
        return media_id
    base = public_base_url_settings().base_url
    if base is None:
        return None
    try:
        origin = normalise_public_base_url(head)
    except ValueError:
        # A head no public base could be (a query, userinfo, a non-web scheme) is no address of this deployment.
        return None
    return media_id if origin == base else None


def deployment_media_url(media_id: str) -> str:
    """The served reference of ``media_id``: the full link on the public base, or the path where none is set."""
    return f"{public_base_url_settings().base_url or ''}{MEDIA_ROUTE_PREFIX}{media_id}"


__all__ = ["deployment_media_id", "deployment_media_url"]
