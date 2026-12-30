"""HTML pages and response-header sets for the unauthenticated interactions callback surface.

The confirm/done/awaiting pages interpolate only the caller's contract-validated per-send
``wording`` (headings, sentences and the confirm button, each escaped); absent, each shows the
platform's own word. The form page interpolates only its escaped schema/page-derived markup and
the caller's words through escaped ``data-*`` attributes its constant script reads. No
request-derived value (query, ticket, path) is interpolated on any page.
"""

from __future__ import annotations

import html

from tai42_contract.interactions.models import Wording
from tai42_kit.page_style import CENTERED_PAGE_STYLE

# no-store + nosniff ride EVERY callback response: capability-bearing URLs must
# never be cached, and the schema-mismatch 400 reflects attacker-influenced
# content that browsers reach via the confirm flow.
_BASE_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
# HTML pages add the anti-injection headers for the platform's only
# unauthenticated HTML route.
_HTML_HEADERS = {
    **_BASE_HEADERS,
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}
# The form page needs its own inline submit script (a native form cannot build the
# typed ``{"answer": {...}}`` JSON body) plus a same-origin fetch back to this
# callback URL. The CSP widens only to a constant inline ``script-src`` and a
# ``connect-src``/``form-action`` pinned to ``'self'`` — no ``unsafe-eval`` — over the
# same locked-down ``default-src 'none'`` base. ``img-src`` admits the sources a
# display-block image draws from: a remote ``https:`` url and the deployment's own
# same-origin served-media reference (``http:`` stays excluded — mixed content); an
# image cannot execute script, so the script posture is unaffected.
_FORM_HTML_HEADERS = {
    **_BASE_HEADERS,
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        "img-src 'self' https:; connect-src 'self'; form-action 'self'"
    ),
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


#: What a person reads, absent the caller's own words, where another answer already stands.
ALREADY_ANSWERED_TEXT = "This interaction has already been answered."


def _answer_page_copy(wording: Wording | None, page: str) -> tuple[str | None, str | None]:
    # The caller's ``(heading, text)`` for one answer page off the per-send catalogue; each ``None``
    # when unset (the renderer then shows its own default). The record was contract-validated at the
    # ask door, so a set value is a non-blank string.
    if wording is None or wording.answer_page is None:
        return None, None
    copy = getattr(wording.answer_page, page)
    if copy is None:
        return None, None
    return copy.heading, copy.text


def _render_confirm_page(wording: Wording | None) -> str:
    """The confirm page served on GET for a ``confirm``/``external`` ask.

    Its ``<title>``/``<h1>`` read ``wording.answer_page.confirm.heading`` (else "Confirm"), its
    sentence ``.text`` (else "Click confirm to submit your response."), and its one button
    ``wording.answer.confirm`` (else "Confirm") — each a contract-validated string from the stored
    ask, interpolated escaped under the locked-down CSP. The empty-body POST to the SAME URL records
    the answer (``confirm`` -> True; ``external`` -> the query-param payload), so the form's empty
    action preserves the query string.
    """
    heading, body = _answer_page_copy(wording, "confirm")
    title = html.escape(heading) if heading else "Confirm"
    sentence = html.escape(body) if body else "Click confirm to submit your response."
    confirm = wording.answer.confirm if wording is not None and wording.answer is not None else None
    label = html.escape(confirm) if confirm else "Confirm"
    return (
        "<!doctype html>\n"
        f'<html><head><meta charset="utf-8"><title>{title}</title>\n'
        f"<style>{CENTERED_PAGE_STYLE}"
        "button{font-size:1rem;padding:.6rem 1.4rem}</style></head><body>\n"
        f'<h1 dir="auto">{title}</h1>\n'
        f'<p dir="auto">{sentence}</p>\n'
        f'<form method="post"><button type="submit" dir="auto">{label}</button></form>\n'
        "</body></html>\n"
    )


def _render_done_page(wording: Wording | None) -> str:
    """The done page served on GET for an already-answered interaction of any format.

    Its ``<title>``/``<h1>`` read ``wording.answer_page.done.heading`` (else "Done") and its
    sentence ``.text`` (else :data:`ALREADY_ANSWERED_TEXT`), escaped.
    """
    heading, body = _answer_page_copy(wording, "done")
    title = html.escape(heading) if heading else "Done"
    sentence = html.escape(body) if body else ALREADY_ANSWERED_TEXT
    return (
        "<!doctype html>\n"
        f'<html><head><meta charset="utf-8"><title>{title}</title>\n'
        f"<style>{CENTERED_PAGE_STYLE}</style></head><body>\n"
        f'<h1 dir="auto">{title}</h1>\n'
        f'<p dir="auto">{sentence}</p>\n'
        "</body></html>\n"
    )


def _render_awaiting_page(wording: Wording | None) -> str:
    """The awaiting-reply page served on GET for a ticketed ``text``/``select`` question.

    A value answer is required, so the page presents no form — the confirm button's empty-body POST
    could never succeed here. ``wording.answer_page.awaiting.heading`` reads into BOTH the
    ``<title>`` and the ``<h1>`` when set; absent, the page keeps its own two words ("Awaiting
    reply" / "Awaiting your reply"). The sentence reads ``.text`` (else "Answer this question by
    replying on the channel where you received it."), escaped.
    """
    heading, body = _answer_page_copy(wording, "awaiting")
    title = html.escape(heading) if heading else "Awaiting reply"
    h1 = html.escape(heading) if heading else "Awaiting your reply"
    sentence = html.escape(body) if body else "Answer this question by replying on the channel where you received it."
    return (
        "<!doctype html>\n"
        f'<html><head><meta charset="utf-8"><title>{title}</title>\n'
        f"<style>{CENTERED_PAGE_STYLE}</style></head><body>\n"
        f'<h1 dir="auto">{h1}</h1>\n'
        f'<p dir="auto">{sentence}</p>\n'
        "</body></html>\n"
    )
