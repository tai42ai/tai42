"""HTTP routes for the ask interactions surface — ``/api/interactions/*``.

Doors:

* ``GET /api/interactions`` — the authenticated PAGED pending-question list (the
  ``list_interactions`` operation): the initial-load surface a client reads before
  applying the live stream. Audience-filtered before paging so the totals are honest.
* ``GET /api/interactions/stream`` — the authenticated TAIL-ONLY SSE feed: a live
  tail of add/answered/removed events from the cursor captured at connect, or after
  the client's ``Last-Event-ID`` (400 when it is malformed, 410 when it is no longer
  in the retained stream). It carries no historical backlog and no end-of-backlog
  marker (the paged list door is the initial-load surface).
* ``GET /api/interactions/media/{media_id}`` — the UNAUTHENTICATED served-media
  route: the media id is the capability secret (a vendor fetches the url from its
  own servers, a browser ``<img>`` from the inbox origin). Serves the stored bytes
  with their mime, read through the shared stored-media reader
  (:mod:`tai42_skeleton.interactions.served_media`); a malformed id is a 400, a
  miss/expired id a 404.
* ``POST /api/interactions/{interaction_id}/answer`` — the authenticated human
  answer door. The value is validated server-side against the stored question's
  ``answer_format`` before the blocked caller is woken; an invalid answer is
  rejected loudly and the caller stays blocked. An EXTERNAL question is answered
  through its callback URL, never here.
* ``POST /api/interactions/{interaction_id}/cancel`` — the authenticated cancel
  door: WITHDRAW one pending ask without answering it and without deleting its
  thread. Status-gated (a pending/parked question cancels; an answered one is a
  409, a gone/expired one a 404), fires NO continuation (a parked run never
  resumes), and emits the removed event tagged ``reason="cancelled"``. Same
  audience gate as the answer door.
* ``POST /api/interactions/{interaction_id}/react`` — the AUTHENTICATED in-app
  mid-form reaction door (the ``channel=None`` surface): a sibling of the answer
  door under the same correlation + audience gate. It runs the one reaction
  chokepoint and returns the validated form update. STATELESS — nothing durable
  is recorded.
* ``POST /api/interactions/callback/{ticket}`` — the UNAUTHENTICATED data route
  for external-format answers (the server-to-server / confirm-form claim path).
  Sensitive data rides the JSON body here.
* ``POST /api/interactions/callback/{ticket}/react`` — the UNAUTHENTICATED
  mid-form reaction route, a sibling of the callback answer door under the same
  ticket capability and size caps. It runs the one reaction chokepoint and
  returns the validated form update. STATELESS.
* ``GET /api/interactions/callback/{ticket}`` — the UNAUTHENTICATED redirect
  route. GET never mutates state (link scanners prefetch these URLs). It serves a
  page by the question's answer format: for confirm/external the byte-constant
  confirm page whose form POSTs back to the same URL; for a channel-delivered
  ``form`` a schema-rendered HTML form that POSTs ``{"answer": {...}}`` as JSON
  to the same URL; for text/select an informational awaiting-reply page (a bare
  confirm tap carries no value answer).

Importing this package imports each door submodule, registering every route. The
door callables are re-exported here.
"""

from __future__ import annotations

from .answer import answer, cancel, react

# The callback internal a callback-door test reads directly through the package alias.
from .callback import _POST_ONLY_EMPTY_BODY_DENY as _POST_ONLY_EMPTY_BODY_DENY
from .callback import callback
from .callback_react import callback_react
from .listing import list_interactions, list_pending_interactions
from .media import media

# The tail generator and its connect frame, driven directly through the package alias
# (``as`` marks the explicit re-export).
from .stream import _CONNECT_FRAME as _CONNECT_FRAME
from .stream import _stream_events as _stream_events
from .stream import stream

__all__ = [
    "answer",
    "callback",
    "callback_react",
    "cancel",
    "list_interactions",
    "list_pending_interactions",
    "media",
    "react",
    "stream",
]
