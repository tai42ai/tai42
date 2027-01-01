"""The one canonical form and validator for a subject's locale — a BCP 47 language tag.

The platform's rendering layer resolves text against the tag.
Kept dependency-free (no ``babel`` in the contract layer) so every wire model that
carries a locale — a :class:`~tai42_contract.conversations.Person`, the ambient
:class:`~tai42_contract.states.SubjectCandidates` — validates and canonicalizes it
through this ONE seam. The canonical form lowercases the language subtag, uppercases a
two-letter region and titlecases a four-letter script, so ``He-il`` and ``he-IL`` store
identically and the render layer's fallback chain is built from a single spelling. A tag's
extensions and private part (``-u-hc-h12``, ``-x-private``) are left out of it: they play
no part in choosing a text's language. :func:`locale_fallback_chain` spells a canonical tag's
fallbacks, most specific first.

A locale is ALWAYS explicit: ``None`` means the door supplied none (never a silent
default to any language); a present value must be a well-formed tag or the boundary
rejects it loudly.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping

logger = logging.getLogger(__name__)

# A pragmatic BCP 47 subset: a 2-3 letter primary language subtag, then any number of
# 2-8 alnum subtags (script, region, variant), then any extensions (a one-character subtag
# and what it introduces) and a private part (``x`` and what it introduces). It admits every
# tag the platform ships and rejects free text, an empty subtag (a stray ``-``), an overrun
# subtag or a one-character subtag that introduces nothing.
_LANGTAG_RE = re.compile(
    r"(?P<language>[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*)"
    r"(-[A-WYZa-wyz0-9](-[A-Za-z0-9]{2,8})+)*"
    r"(-[Xx](-[A-Za-z0-9]{1,8})+)?"
)


class InvalidLocaleError(ValueError):
    """A supplied locale is not a well-formed BCP 47 language tag."""


def canonical_locale(tag: str) -> str:
    """Return the canonical BCP 47 spelling of ``tag``, or raise :class:`InvalidLocaleError` when malformed.

    Canonicalization lowercases the language, uppercases a 2-letter region and titlecases a
    4-letter script, and leaves out the extensions and the private part. A blank or malformed
    tag raises — the boundary never stores an unusable locale.
    """
    match = _LANGTAG_RE.fullmatch(tag.strip())
    if match is None:
        raise InvalidLocaleError(f"{tag!r} is not a well-formed BCP 47 language tag")
    parts = match["language"].split("-")
    out = [parts[0].lower()]
    for sub in parts[1:]:
        if len(sub) == 2 and sub.isalpha():
            out.append(sub.upper())
        elif len(sub) == 4 and sub.isalpha():
            out.append(sub.title())
        else:
            out.append(sub.lower())
    return "-".join(out)


def locale_fallback_chain(tag: str) -> tuple[str, ...]:
    """Return the canonical ``tag`` and each shorter form of it, most specific first.

    ``zh-Hant-TW`` yields ``zh-Hant-TW``, ``zh-Hant``, ``zh``.
    """
    subtags = tag.split("-")
    return tuple("-".join(subtags[:length]) for length in range(len(subtags), 0, -1))


def normalize_optional_locale(tag: str | None) -> str | None:
    """Canonicalize ``tag`` when present; pass ``None`` through unchanged.

    ``None`` is the explicit "no locale supplied" marker every carrier stores rather than a silent default.
    """
    if tag is None:
        return None
    return canonical_locale(tag)


def accept_language_locale(headers: Mapping[str, str]) -> str | None:
    """The canonical locale a browser asks for first, off the ``accept-language`` header of its request.

    An absent header, a wildcard (``*``) and a malformed range, which is logged, name no locale: ``None``,
    so the request still runs.
    """
    top = headers.get("accept-language", "").split(",", 1)[0].split(";", 1)[0].strip()
    if not top or top == "*":
        return None
    try:
        return canonical_locale(top)
    except InvalidLocaleError:
        logger.warning("dropping the malformed Accept-Language %r", top)
        return None
