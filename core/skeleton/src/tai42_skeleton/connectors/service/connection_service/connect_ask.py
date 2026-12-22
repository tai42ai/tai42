"""The connect-ask completion: a connect flow that names a session's connect ask answers it at its end.

A connect ask is the session's ``external`` ask whose link is a connector's connect page under the
deployment's public address. The flow reads the ask before anything starts; at its end, once the
connection is written, the completion reads it again, runs the connect-ask steps, and answers it
``{connection_id}`` through the answer door's operation, all under the flow's principal.
"""

from __future__ import annotations

from typing import Final
from urllib.parse import quote

from tai42_contract.connectors.connect_ask import ConnectAsk, ConnectAskHold
from tai42_contract.connectors.models import ConnectAskOutcome, ConnectionRecord
from tai42_contract.interactions import AnswerFormat, InteractionRequest

from tai42_skeleton.authz.execution import execution_identity_scope, rebuild_execution_identity
from tai42_skeleton.connectors.connect_ask_steps import connect_ask_steps
from tai42_skeleton.operations import BadRequestError, ConflictError, NotFoundError
from tai42_skeleton.operations.errors import standing_changed_refusal
from tai42_skeleton.operations.interactions import answer_open_interaction, read_open_interaction
from tai42_skeleton.settings.public_base_url import public_base_url_settings

#: The connect page's path under the deployment's public address, the connector's id appended.
_CONNECT_PAGE_PATH: Final = "/connections/connect/"


class ConnectAskStepError(RuntimeError):
    """A connect-ask step raised something other than its hold: the step's own fault, never a word for the person."""


def _connect_page(connector_id: str, ask_id: str) -> str:
    """The connect page of ``connector_id`` for the ask ``ask_id``, relative to the deployment's public address."""
    return f"{_CONNECT_PAGE_PATH}{quote(connector_id, safe='')}?ask={quote(ask_id, safe='')}"


def connect_page_link(connector_id: str, ask_id: str) -> str:
    """The connect page of ``connector_id`` for the ask ``ask_id``, under the deployment's public address."""
    base = public_base_url_settings().base_url
    if base is None:
        raise AssertionError("the connect page's link is built only after the ask's callback was minted on the base")
    return f"{base}{_connect_page(connector_id, ask_id)}"


def _links_to_connect_page(request: InteractionRequest, connector_id: str) -> bool:
    """Whether ``request`` is an ``external`` ask whose link is ``connector_id``'s connect page for it."""
    url = (request.format_payload or {}).get("url")
    return (
        request.answer_format is AnswerFormat.EXTERNAL
        and isinstance(url, str)
        and url.endswith(_connect_page(connector_id, request.interaction_id))
    )


async def read_connect_ask(ask_id: str, connector_id: str) -> ConnectAsk:
    """The connect ask ``ask_id`` of ``connector_id``, read through the answer door's gates; nothing answered.

    The door's refusals hold (``404``, ``403``, ``409``); an ask that is no connect ask of
    ``connector_id`` is a ``400``.
    """
    request = await read_open_interaction(ask_id)
    session, addressee = request.session, request.audience
    if session is None or addressee is None or not _links_to_connect_page(request, connector_id):
        raise BadRequestError(f"ask {ask_id} is not a connect ask of {connector_id}")
    return ConnectAsk(ask_id=ask_id, session_id=session, addressee=addressee)


async def complete_connect_ask(record: ConnectionRecord, ask_id: str | None) -> ConnectAskOutcome:
    """Answer the connect ask ``ask_id`` with ``record``'s id, once every connect-ask step has run.

    A flow that named no ask (``ask_id`` ``None``) has nothing to complete: its outcome is empty.

    The read, the steps and the answer run under the flow's principal, ``record``'s owner, whoever
    calls; an owner whose identity can no longer be bound fails the request, nothing read.

    An ask ended since the flow's start — withdrawn, answered through another door, gone — is
    ``ask_closed`` with the door's text, found at the read (no step run) or at the answer. The first
    step that raises :class:`ConnectAskHold` holds the answer, ``ask_held`` its text, the ask left
    open. A step that raises anything else fails the request (:class:`ConnectAskStepError`), the
    connection made and the ask open. An answered ask's outcome is empty.
    """
    if ask_id is None:
        return ConnectAskOutcome()
    identity = await rebuild_execution_identity(record.owner)
    if identity is None:
        raise standing_changed_refusal()
    with execution_identity_scope(identity):
        return await _complete_as_the_owner(record, ask_id)


async def _complete_as_the_owner(record: ConnectionRecord, ask_id: str) -> ConnectAskOutcome:
    """Read the ask, run the steps and answer it, under the identity already bound."""
    try:
        ask = await read_connect_ask(ask_id, record.connector_id)
    except (ConflictError, NotFoundError) as exc:
        return ConnectAskOutcome(ask_closed=exc.message)
    for step in connect_ask_steps():
        try:
            await step(record, ask)
        except ConnectAskHold as hold:
            return ConnectAskOutcome(ask_held=hold.text)
        except Exception as exc:
            raise ConnectAskStepError(f"connect-ask step {step!r} failed on ask {ask_id}") from exc
    try:
        await answer_open_interaction(ask_id, {"connection_id": record.connection_id})
    except (ConflictError, NotFoundError) as exc:
        return ConnectAskOutcome(ask_closed=exc.message)
    return ConnectAskOutcome()
