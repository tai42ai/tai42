"""The reply of the interactions door a question's answer or reaction was forwarded to.

What of it reaches the visitor: the door's OWN error message, or none.
"""

from __future__ import annotations

import logging

import httpx

logger = logging.getLogger(__name__)


def door_error_detail(response: httpx.Response, door: str) -> str | None:
    """The ``door``'s OWN error message, or ``None`` when its reply does not carry one.

    Only a body in this platform's envelope is relayed. Anything else — a proxy or WAF
    page that answered instead of the door, a framework traceback, an upstream banner
    — is replaced and logged: it is written by an intermediary, names hosts and
    software the visitor is not entitled to, and the question doors are anonymous public routes.
    """
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("error"), str):
        return payload["error"][:500]
    logger.warning(
        "the %s answered HTTP %d with a body that is not this platform's error envelope; "
        "the visitor is told nothing of it: %s",
        door,
        response.status_code,
        response.text[:500],
    )
    return None
