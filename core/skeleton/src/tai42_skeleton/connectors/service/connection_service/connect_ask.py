"""The connect-ask completion: a connect flow that names a session's connect ask answers it at its end.

A connect ask is the session's ``external`` ask whose link opens a connector's page with its connect
dialog. The flow reads the ask before anything starts; at its end, once the connection is written,
the completion reads it again, runs the connect-ask steps, and answers it ``{connection_id}``
through the answer door's operation, all under the flow's principal. A step that needs the person's
word leaves the ask open; their yes runs the completion again over the connection made.
"""

from __future__ import annotations

from dataclasses import replace
from urllib.parse import quote

from tai42_contract.access_control import acting_principal
from tai42_contract.connectors.connect_ask import ConnectAsk, ConnectAskConfirm, ConnectAskHold
from tai42_contract.connectors.models import ConnectAskOutcome, ConnectionRecord
from tai42_contract.interactions import AnswerFormat, InteractionRequest

from tai42_skeleton.authz.execution import execution_identity_scope, rebuild_execution_identity
from tai42_skeleton.connectors.connect_ask_steps import connect_ask_steps
from tai42_skeleton.connectors.providers.registry import usable_connector
from tai42_skeleton.operations import BadRequestError, ConflictError, NotFoundError
from tai42_skeleton.operations.errors import standing_changed_refusal
from tai42_skeleton.operations.interactions import answer_open_interaction, read_open_interaction
from tai42_skeleton.plugins.settings import hosted_ui_settings
from tai42_skeleton.settings.public_base_url import public_base_url_settings


class ConnectAskStepError(RuntimeError):
    """A connect-ask step raised neither its hold nor its question: the step's own fault, no word for the person."""


def _connect_page(connector_id: str, ask_id: str) -> str:
    """The page of ``connector_id`` with its connect dialog for the ask ``ask_id``, under the connectors page."""
    return f"/{quote(connector_id, safe='')}?connect=1&ask={quote(ask_id, safe='')}"


def connect_page_link(connector_id: str, ask_id: str) -> str:
    """The absolute address of ``connector_id``'s page with its connect dialog for the ask ``ask_id``."""
    base = public_base_url_settings().base_url
    if base is None:
        raise AssertionError("the connect page's link is built only after the ask's callback was minted on the base")
    return f"{base}{hosted_ui_settings().connectors_path.rstrip('/')}{_connect_page(connector_id, ask_id)}"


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


async def confirm_connect_ask(record: ConnectionRecord, ask_id: str) -> ConnectAskOutcome:
    """Say yes to the question a step asked over ``record``, the connection the ask's flow wrote.

    The owner's act: its caller has asked the ownership check for ``record``. The connector is read
    in the acting principal's reach and the ask as :func:`read_connect_ask` reads it for them, their
    refusals the act's; then the ask is completed over ``record`` with ``confirm`` set.
    """
    await usable_connector(record.connector_id, acting_principal())
    await read_connect_ask(ask_id, record.connector_id)
    return await complete_connect_ask(record, ask_id, confirm=True)


async def complete_connect_ask(
    record: ConnectionRecord, ask_id: str | None, *, confirm: bool = False
) -> ConnectAskOutcome:
    """Answer the connect ask ``ask_id`` with ``record``'s id, once every connect-ask step has run.

    A flow that named no ask (``ask_id`` ``None``) has nothing to complete: its outcome is empty.
    ``confirm`` is the ask's as the steps read it: whether the person has said yes to a step's question.

    The read, the steps and the answer run under the flow's principal, ``record``'s owner, whoever
    calls; an owner whose identity can no longer be bound fails the request, nothing read.

    An ask ended since the flow's start — withdrawn, answered through another door, gone — is
    ``ask_closed`` with the door's text, found at the read (no step run) or at the answer. The first
    step that raises :class:`ConnectAskHold` holds the answer, ``ask_held`` its text, and the first
    that raises :class:`ConnectAskConfirm` asks the person's word, ``ask_confirm`` its text; either
    leaves the ask open. A step that raises anything else fails the request
    (:class:`ConnectAskStepError`), the connection made and the ask open. An answered ask's outcome is
    its id alone.
    """
    if ask_id is None:
        return ConnectAskOutcome()
    identity = await rebuild_execution_identity(record.owner)
    if identity is None:
        raise standing_changed_refusal()
    with execution_identity_scope(identity):
        return await _complete_as_the_owner(record, ask_id, confirm=confirm)


async def _complete_as_the_owner(record: ConnectionRecord, ask_id: str, *, confirm: bool) -> ConnectAskOutcome:
    """Read the ask, run the steps and answer it, under the identity already bound."""
    try:
        ask = replace(await read_connect_ask(ask_id, record.connector_id), confirm=confirm)
    except (ConflictError, NotFoundError) as exc:
        return ConnectAskOutcome(ask=ask_id, ask_closed=exc.message)
    for step in connect_ask_steps():
        try:
            await step(record, ask)
        except ConnectAskHold as hold:
            return ConnectAskOutcome(ask=ask_id, ask_held=hold.text)
        except ConnectAskConfirm as question:
            return ConnectAskOutcome(ask=ask_id, ask_confirm=question.text)
        except Exception as exc:
            raise ConnectAskStepError(f"connect-ask step {step!r} failed on ask {ask_id}") from exc
    try:
        await answer_open_interaction(ask_id, {"connection_id": record.connection_id})
    except (ConflictError, NotFoundError) as exc:
        return ConnectAskOutcome(ask=ask_id, ask_closed=exc.message)
    return ConnectAskOutcome(ask=ask_id)
