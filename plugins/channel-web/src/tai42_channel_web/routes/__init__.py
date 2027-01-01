"""The web-chat doors — under ``/api/channels/web``.

Importing this package registers every door as a side effect: each door submodule
carries its ``@tai42_app.http.custom_route`` declaration, and the imports at the foot
of this module load them all.

The chat routes are PUBLIC; the entry-gate and settings management routes are
AUTHED — they carry the platform api key and declare an explicit action-class.

* ``GET /api/channels/web/chat/{identity}`` — the standalone chat page for one web
  route: the HTML shell around the built bundle. Mints AND registers the visitor's
  session when their cookie resolves to none for THIS route, and refreshes both the
  cookie's ``Max-Age`` and the registration on every load. The navigation's query
  string carries link params (captured with the session, delivered to the turn's tool
  payload) and, on a gated route, the ``tai_entry`` code that admits a new entry.
* ``GET /api/channels/web/assets/{file}`` — one file of that bundle, served only
  when the build manifest's integrity map lists it by exact name.
* ``POST /api/channels/web/messages`` — the visitor sends one message into their own
  conversation. The address comes from the session registration, never the body; the
  message is bridged through ``conversations.accept`` and, on success, appended to
  the transcript so the visitor's SSE stream replays it.
* ``POST /api/channels/web/messages/{message_id}/reaction`` — body ``{identity, emoji,
  removed}``; the visitor puts an emoji on a message of their own conversation, or takes it
  off. ``message_id`` is the medium message id of the message. The reaction goes through
  ``conversations.accept_reaction`` and, on success, a ``chat.message_reaction`` frame is
  appended to the transcript.
* ``POST /api/channels/web/uploads/{identity}`` — the visitor uploads one file (multipart, one
  file per part) AHEAD of the send, on the chat the path names. The bytes stream through the ONE ``app.media``
  ingest chokepoint as PENDING media (no owning message yet), and the door returns the
  minted served-media id + reference the next message references in ``attachment_ids``.
  The door declares its own rate-limit family, and its body bound is the largest file that
  chat takes.
* ``GET /api/channels/web/stream`` — the SSE feed of the session's own conversation
  (backlog then live tail), keyed by ``(identity, visitor id)``.
* ``POST /api/channels/web/questions/{interaction_id}/answer`` — answer a pending
  question: the record must belong to the caller's own conversation, then the platform
  claims the question with the answer in-process and a ``chat.answered`` frame is appended.
  The answer is one scalar (text/confirm/select) or a JSON object (form);
  this door bounds only its shape and size — the claim stays authoritative on
  whether it matches the question's stored schema.
* ``POST /api/channels/web/questions/{interaction_id}/react`` — react to a pending form
  question mid-fill: a SIBLING of the answer door for a reacting form, with the SAME
  ownership (the record must belong to the caller's own conversation) and cross-origin
  checks. The event and the values filled so far run the form's
  reaction in-process; the ticket is held in the stored record and never
  reaches the browser, and the validated form update is returned. The record is read,
  never claimed — a reaction records no answer and leaves the question open.
* ``POST /api/channels/web/forms/{token}`` — submit an ask-less form card. The token
  names a ``chat.form`` card's stored record, which must belong to the caller's own
  conversation (a foreign or expired token answers ONE uniform 404 — no oracle). The
  values are bounded as pure transport (a non-empty JSON object of finite numbers,
  size-capped) and NEVER validated against the form's schema — participant-shaped data;
  the door renders ``label: value`` text from the STORED schema (server-trusted
  labels) and bridges text + values through ``conversations.accept`` as one participant
  message. The record is read, never claimed: every submission is its own message.
* ``POST /api/channels/web/session/rotate`` — body ``{identity}``; mint a fresh
  session for that web route (the visitor's "new conversation"); the next message
  opens a conversation on the new address.

The chat routes are PUBLIC (declared ``public: true`` in ``tai-plugin.yml``): the
transport credential is the visitor's session cookie of the chat the request names, and no chat door reads the
platform api key or a Studio session. A session is a capability on ONE web route: it
is minted against the route it was minted on, and a door presented with it on any other
route refuses exactly as it refuses an unknown token — the two are indistinguishable to
a caller, so no session can be probed for which route it belongs to. Success bodies are
``{"data": {...}}``; failures are ``{"error": "<message>"}``, plus a ``code`` on the
refusals a caller must tell apart from their status alone — ``session_missing`` (401),
``origin_mismatch`` (403), ``not_a_navigation`` (403), ``entry_refused`` (403),
``web_transcript_store_off`` (501), and the upload door's ingestion refusals
``media_too_large`` (413), ``media_type_not_allowed`` (415),
``media_store_unavailable`` (503), ``media_read_failed`` (400) and ``invalid_upload``
(400), the message door's attachment-bind refusal ``media_unbindable`` (400), the
answer door's refusals of an answer
``answer_refused`` (400, the question may be answered again), ``answer_retries_spent``
(400, it can no longer be answered here), ``already_answered`` (409, it was answered
elsewhere), ``question_closed`` (409, it was withdrawn) and ``question_expired`` (409, its
deadline passed before the answer landed), and the question doors' one not-found
``question_gone`` (404, unknown, ended or another conversation's — the cause is not
told). The answer door's 400s ``answer_refused`` and ``answer_retries_spent`` and the react
door's refused reaction (400) also carry the reason the person is told as ``reason``, so a
client can fill it into a sentence of its own; ``error`` is never more than that reason or
the door's fixed line.

The chat page door is the exception: its caller is a browser NAVIGATION, which would
render a JSON body as text, so every refusal it answers is a minimal HTML page under
``REFUSAL_CSP`` instead — same status and, for the refusals that have one, the same
machine-readable code carried in a meta tag (``link_params_invalid`` for a params
bound violation, ``entry_refused`` for a gated route with no live code, uniform for
all five of missing/unknown/expired/revoked/throttled — no oracle). The unusable-
bundle 500 has no code: it is a server fault with no API counterpart, and nothing the
page could do differently for. Every page-door HTML response carries
``Referrer-Policy: no-referrer`` — a capability URL must never leak via referrer.

The entry-gate management doors are AUTHED (declared ``public: false``): they mint,
list, revoke codes and toggle the gate for a web route, keyed by the platform api
key, and each declares an explicit ``read``/``write`` action-class (an authed route
with none fails to register). Entry codes are hashed at rest, multi-use, optionally
expiring; the raw code is returned once at mint and never read back. A gate refuses
uniformly. The settings doors (``GET`` / ``PUT`` / ``DELETE /api/channels/web/settings/{identity}``) read,
replace and clear a web route's own settings; a member left unset has the installation's value.

Flood control on these doors is NOT this plugin's: the platform's public-route limiter
bounds requests per caller ahead of them, and the operator's ingress bounds what
reaches the platform. What the plugin bounds is the one resource it owns — the
dedicated store connection an open SSE stream pins (``stream.py``). The doors that start a
turn read the client address: the visitor id keys the conversation, but a
visitor mints and rotates that id freely, so the accountable turn cap is keyed on the
request's network client bucket instead — the same value the public-route limiter
derives — never on the resettable visitor id.
"""

from __future__ import annotations

from tai42_channel_web.routes import (
    answer_routes,
    gate_routes,
    message_routes,
    page_routes,
    reaction_routes,
    session_routes,
    settings_routes,
    stream_routes,
    upload_routes,
)

__all__ = [
    "answer_routes",
    "gate_routes",
    "message_routes",
    "page_routes",
    "reaction_routes",
    "session_routes",
    "settings_routes",
    "stream_routes",
    "upload_routes",
]
