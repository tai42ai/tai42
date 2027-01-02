"""HTTP surface for the internal notifications sink and the send door.

- ``GET /api/notifications`` (AUTHED) — return what the caller may read of the
  internal notifications feed, newest-first, each ``id`` once: their principal's
  records (a restricted key: the records of its own acts) and, for an administrator,
  the deployment-wide ones. Each record is ``{"id", "message", "recipient",
  "audience", "owner", "key", "about", "media", "location", "template", "options",
  "sections", "header", "footer", "schema", "data", "pages", "wording",
  "created_at"}`` — the rich fields hold the richer-send forms the notification
  carried (``None`` each for a plain text record; ``schema``, ``data`` and ``pages``
  only via a channel form send).
- ``POST /api/notifications`` (AUTHED) — send a human a one-way, fire-and-forget
  notification: on a named ``channel``, or (channel omitted) recorded to the
  internal sink, optionally carrying the richer-send forms ``media`` / ``location``
  (blank ``message`` allowed when either carries the content) / ``template`` /
  ``options`` / ``sections`` / ``header`` / ``footer`` / ``schema`` (an ask-less
  form: the message is the form's prompt, and a submission enters the conversation
  as a message from the person; channel-only — the sink has no submission door)
  with its ``data`` / ``pages`` / ``form_tag`` / ``time_zone``, and ``wording``. A blank message
  with no media or location / unknown channel / blank recipient / blank audience /
  an audience naming no principal — a rich combination the contract refuses, or a
  schema with no channel or outside the channel's renderable form subset — is a
  loud 400, a channel that cannot notify (or does not advertise a needed rich
  capability, form included) a 501, a non-administrator addressing a principal
  outside their own person a 403, and a delivery failure a 502.

Both doors are thin adapters over operations in
``tai42_skeleton.operations.notifications``. Success bodies are ``{"data": ...}``;
failures are ``{"error": "<message>"}``.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.operations.adapter import register_operation_route
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.notifications import list_notifications as _list_notifications_op
from tai42_skeleton.operations.notifications import notify_user as _notify_user_op

#: The notifications family's door.
API_NOTIFICATIONS_DOOR = DoorDeclaration(
    name="api:notifications",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page=None,
    owner=__name__,
)
register_door(API_NOTIFICATIONS_DOOR)

list_notifications = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_notifications_op),
    door=API_NOTIFICATIONS_DOOR.name,
    path="/api/notifications",
    method="GET",
    action="read",
)

notify_user = register_operation_route(
    tai42_app,
    operation_metadata_of(_notify_user_op),
    door=API_NOTIFICATIONS_DOOR.name,
    path="/api/notifications",
    method="POST",
    action="write",
)
