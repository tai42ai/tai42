"""Whether publishing is on, under which domain, and the addresses it gives."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

from tai42_kit.db import component_binding, component_store_configured, database_password_env

from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.db.not_configured import not_configured_message
from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.publications.host_names import is_ip_literal
from tai42_skeleton.publications.settings import PUBLICATIONS_DOMAIN_SETTING, publications_settings
from tai42_skeleton.settings.public_base_url import PUBLIC_BASE_URL_SETTING, platform_address

PUBLISHING_NOT_CONFIGURED_CODE: Final = "publishing-not-configured"
#: What parts a preview label's name from its preview characters; no publication's name holds it.
PREVIEW_MARK: Final = "--"


@dataclass(frozen=True)
class PublishingFacts:
    """The publish domain in force, where it comes from, and what every address takes from the public base URL."""

    domain: str
    source: Literal["setting", "platform_host"]
    scheme: str
    port: int | None
    platform_host: str


@dataclass(frozen=True)
class _PublishingOff:
    """Why publishing is off: the setting that turns it on, and the refusal's text."""

    setting: str
    text: str


def _publishing() -> PublishingFacts | _PublishingOff:
    platform = platform_address()
    if platform is None:
        return _PublishingOff(PUBLIC_BASE_URL_SETTING, f"publishing requires {PUBLIC_BASE_URL_SETTING} to be set")
    own_domain = publications_settings().domain
    domain = own_domain or platform.host
    if is_ip_literal(domain):
        return _PublishingOff(
            PUBLICATIONS_DOMAIN_SETTING,
            f"publishing needs a domain name: {domain} is an address; set {PUBLICATIONS_DOMAIN_SETTING}",
        )
    if not component_store_configured(SKELETON_COMPONENT):
        return _PublishingOff(
            database_password_env(component_binding(SKELETON_COMPONENT)), not_configured_message("publication store")
        )
    return PublishingFacts(
        domain=domain,
        source="setting" if own_domain else "platform_host",
        scheme=platform.scheme,
        port=platform.port,
        platform_host=platform.host,
    )


def publishing_configured() -> bool:
    """Whether the deployment publishes.

    Its public base URL is set, the publish domain in force is a name and the publications' store is configured.
    """
    return isinstance(_publishing(), PublishingFacts)


def publishing_setting() -> str:
    """The env var publishing waits for while it is off, the public base URL's while it is on."""
    publishing = _publishing()
    return publishing.setting if isinstance(publishing, _PublishingOff) else PUBLIC_BASE_URL_SETTING


def publishing_facts() -> PublishingFacts:
    """The publishing facts in force; ``NotSupportedError`` naming the cure while publishing is off."""
    publishing = _publishing()
    if isinstance(publishing, _PublishingOff):
        raise NotSupportedError(publishing.text, extra={"code": PUBLISHING_NOT_CONFIGURED_CODE})
    return publishing


def require_publishing() -> None:
    """Refuse with the named 501 ``publishing-not-configured`` while publishing is off."""
    publishing_facts()


def address_of(name: str) -> str:
    """The full URL of the publication ``name``."""
    return _url_under_the_domain(name)


def preview_address_of(name: str, preview: str) -> str:
    """The full URL of the version of ``name`` whose preview characters are ``preview``."""
    return _url_under_the_domain(f"{name}{PREVIEW_MARK}{preview}")


def _url_under_the_domain(label: str) -> str:
    facts = publishing_facts()
    port = "" if facts.port is None else f":{facts.port}"
    return f"{facts.scheme}://{label}.{facts.domain}{port}"


__all__ = [
    "PREVIEW_MARK",
    "PUBLISHING_NOT_CONFIGURED_CODE",
    "PublishingFacts",
    "address_of",
    "preview_address_of",
    "publishing_configured",
    "publishing_facts",
    "publishing_setting",
    "require_publishing",
]
