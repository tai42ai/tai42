"""The conversation's languages in a render: a template's variants, the stamped context key, ``list_format``.

A render is handed the languages to try, decided and in order. A stored template may carry a
variant per language at ``"{template_id}@{tag}"``; the render takes the first one stored, then the
bare id. The first language is stamped onto the render context under a reserved key, which the
``list_format`` filter reads.
"""

from collections.abc import Awaitable, Callable, Collection
from typing import Any, cast

from babel.core import Locale, UnknownLocaleError
from babel.lists import format_list
from jinja2 import pass_context
from tai42_contract.locale import InvalidLocaleError, canonical_locale
from tai42_contract.template import TemplateBodyError, TemplateNotFoundError

from tai42_skeleton.template.render_cache import CompiledTemplate

#: The reserved render-context key the rendering layer stamps the subject's locale onto,
#: read by :func:`list_format` — never a template author's variable (a collision raises).
LOCALE_CONTEXT_KEY = "_tai_locale"

#: The stored ids that start with one of some texts, at least one.
type StoredIdsStartingWith = Callable[[Collection[str]], Awaitable[list[str]]]

#: What stands between a template's id and the language tag in the id of its variant.
_VARIANT_MARK = "@"


@pass_context
def list_format(context: Any, value: Any, style: str = "standard") -> str:
    """Format a sequence with the CLDR list patterns of the render's subject locale.

    A template writes ``{{ names | list_format }}`` and the separator + final connective
    come from the locale the rendering layer resolved (``_tai_locale`` in the render
    context) — the template never selects a language. ``style`` picks a CLDR list style
    (``standard`` and/or babel's ``standard-short``, ``or``, ``unit``). A render that
    resolved NO locale, or a locale babel has no CLDR data for, raises loudly rather than
    guessing a separator.
    """
    locale = context.get(LOCALE_CONTEXT_KEY)
    if locale is None:
        raise ValueError(
            "list_format needs the subject's locale, but this render resolved none; the "
            "channel or operator must supply a locale for the platform to format a list"
        )
    items = [str(item) for item in value]
    try:
        # The subject's locale is a BCP 47 tag (``-`` separator); babel keys CLDR data by
        # its own ``_`` identifier, so parse the tag rather than hand it the raw string.
        parsed = Locale.parse(locale, sep="-")
    except (UnknownLocaleError, ValueError) as exc:
        raise ValueError(f"list_format has no CLDR list patterns for locale {locale!r}") from exc
    return format_list(items, style=cast(Any, style), locale=parsed)


def locale_variant_ids(template_id: str, locales: tuple[str, ...]) -> list[str]:
    """The ids a render of ``template_id`` tries, in order: its variant per tag of ``locales``, then the bare id."""
    return [*(f"{template_id}{_VARIANT_MARK}{tag}" for tag in locales), template_id]


def _varied_id(stored_id: str) -> str | None:
    """The id ``stored_id`` is a language's variant of, ``None`` when no tag a render asks for closes it.

    A render asks for canonical tags alone.
    """
    template_id, _, tag = stored_id.rpartition(_VARIANT_MARK)
    try:
        asked_for = canonical_locale(tag)
    except InvalidLocaleError:
        return None
    return template_id if tag == asked_for else None


async def stored_variants(template_ids: frozenset[str], ids_starting_with: StoredIdsStartingWith) -> dict[str, str]:
    """Every stored language variant of ``template_ids``, by its own id, with the id it is a variant of.

    ``ids_starting_with`` is asked once; no ``template_ids`` asks nothing.
    """
    if not template_ids:
        return {}
    prefixes = [f"{template_id}{_VARIANT_MARK}" for template_id in sorted(template_ids)]
    varied = {stored: _varied_id(stored) for stored in await ids_starting_with(prefixes)}
    return {stored: template_id for stored, template_id in varied.items() if template_id in template_ids}


async def compiled_for_locale(
    template_id: str, locales: tuple[str, ...], compiled: Callable[[str], Awaitable[CompiledTemplate]]
) -> tuple[str, CompiledTemplate]:
    """Resolve ``template_id`` for ``locales`` through ``compiled``: the id served, and its compiled template.

    ``compiled`` resolves one id, raising :class:`~tai42_contract.template.TemplateNotFoundError`
    when it is not stored. ``()`` resolves the bare id unchanged (the locale-agnostic callers —
    hooks, authz, access-control — read the bare id). Otherwise the first stored of
    :func:`locale_variant_ids` is returned; when NONE of them is stored, it raises
    ``TemplateNotFoundError`` naming the template and the languages, never a silent
    wrong-language render.
    """
    if not locales:
        return template_id, await compiled(template_id)
    for candidate in locale_variant_ids(template_id, locales):
        try:
            return candidate, await compiled(candidate)
        except TemplateNotFoundError:
            continue
    raise TemplateNotFoundError(
        f"template {template_id!r} has no variant for any of the languages {list(locales)!r} and no default variant"
    )


def with_locale(context: dict[str, Any], locales: tuple[str, ...]) -> dict[str, Any]:
    """The render context with the first of ``locales`` stamped under the reserved key, ``None`` when there is none.

    The ``list_format`` filter reads it — the render carries the language, the template
    never names one. A user variable colliding with the reserved key raises
    :class:`~tai42_contract.template.TemplateBodyError`: the author's kwargs are at fault.
    """
    if LOCALE_CONTEXT_KEY in context:
        raise TemplateBodyError(
            f"{LOCALE_CONTEXT_KEY!r} is a reserved render variable and cannot be a template variable"
        )
    return {**context, LOCALE_CONTEXT_KEY: locales[0] if locales else None}
