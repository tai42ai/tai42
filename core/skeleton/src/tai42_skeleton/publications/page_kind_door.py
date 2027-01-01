"""A page kind's door: which requests at a publication's address the platform's own app answers.

The page's own doors answer them, with their own identity, limits, cookies and refusals. Only the
path of a request to the root changes: it becomes the path of the target's page.
"""

from __future__ import annotations

from urllib.parse import quote, unquote

from starlette.types import Scope

from tai42_skeleton.access_control.path_canon import decoded_request_path
from tai42_skeleton.publications.kinds import page_kind
from tai42_skeleton.publications.visitor_pages import NOTHING_HERE, NOTHING_PUBLISHED, VisitorCase, not_served


def page_kind_request(scope: Scope, *, kind: str, target: str | None) -> Scope | VisitorCase:
    """The scope the platform's app answers for a publication of ``kind`` that fronts the page of ``target``.

    The root and the kind's own path prefixes have one; any other request gives the case of its visitor page.
    """
    registered = page_kind(kind)
    if registered is None:
        return not_served(501)
    if target is None:
        return NOTHING_PUBLISHED
    asked = decoded_request_path(scope)
    if asked in ("", "/"):
        return _at_page(scope, asked, registered.page_path(target))
    if asked.startswith(tuple(registered.path_prefixes)):
        return scope
    return NOTHING_HERE


def _at_page(scope: Scope, asked: str, page_path: str) -> Scope:
    """``scope`` at the page in place of ``asked``, any mounted ``root_path`` before it kept.

    ``page_path`` is the page's request path as sent; ``path`` is its decoded form.
    """
    prefix = scope["path"].removesuffix(asked)
    return {**scope, "path": prefix + unquote(page_path), "raw_path": (quote(prefix) + page_path).encode("ascii")}


__all__ = ["page_kind_request"]
