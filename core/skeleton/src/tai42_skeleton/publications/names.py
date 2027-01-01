"""The names a publication may take: its own name under the publish domain, and a custom domain."""

from __future__ import annotations

import re
from typing import Final

from tai42_contract.urls import is_loopback_host

from tai42_skeleton.operations.errors import BadRequestError, ConflictError
from tai42_skeleton.publications.host_names import is_host_name
from tai42_skeleton.publications.publishing_read import publishing_facts

# A preview label is the name, two hyphens and eight characters, in the 63 of one DNS label.
_NAME_MAX_CHARS: Final = 53
_NAME: Final = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def check_name(name: str, *, field: str = "name") -> None:
    """Refuse a publication's name, given in the body's ``field``.

    ``BadRequestError`` for one that breaks the name rule, ``ConflictError`` for one whose address is the
    platform's own host.
    """
    if len(name) > _NAME_MAX_CHARS or _NAME.fullmatch(name) is None:
        raise BadRequestError(
            f"a name is lower-case letters, digits and hyphens, no two in a row, at most {_NAME_MAX_CHARS}, "
            "a letter or digit first and last",
            extra={"field": field},
        )
    facts = publishing_facts()
    host = f"{name}.{facts.domain}"
    if host == facts.platform_host:
        raise ConflictError(f"{host} is the platform's own address", extra={"field": field})


def can_be_custom_domain(host: str) -> bool:
    """Whether ``host`` can be a custom domain at all: a host name that is not this machine's own."""
    return is_host_name(host) and not is_loopback_host(host)


def _refused_domain(text: str) -> BadRequestError:
    return BadRequestError(text, extra={"field": "domain"})


def check_custom_domain(domain: str) -> str:
    """The custom domain ``domain`` in lower case.

    ``BadRequestError`` for one that is no host name, is a loopback host, is the platform's own host, or is the
    publish domain or under it.
    """
    host = domain.lower()
    if not can_be_custom_domain(domain):
        if is_host_name(domain):
            raise _refused_domain(f"{host} is this machine's own name; a custom domain is one others can reach.")
        raise _refused_domain(f"{domain} is not a host name.")
    facts = publishing_facts()
    if host == facts.platform_host:
        raise _refused_domain(f"{host} is the platform's own address.")
    if host == facts.domain or host.endswith(f".{facts.domain}"):
        raise _refused_domain(f"{host} is the publish domain or under it; a custom domain is a domain of your own.")
    return host


__all__ = ["can_be_custom_domain", "check_custom_domain", "check_name"]
