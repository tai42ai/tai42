"""The builtin ``connection_request`` tool: a session's engine asks the session's owner to connect a service.

The ask is the session's, of format ``external``: its link is the Studio's connect page for the connector, carrying
the ask's id, under the deployment's public address; the person completes the connect there or with the CLI, and the
flow's last step answers the ask with the connection's id. Outside a session there is no owner to ask.
"""

from __future__ import annotations

import uuid
from typing import Any, Final
from urllib.parse import quote

from fastmcp.exceptions import ToolError
from tai42_contract.app import tai42_app

from tai42_skeleton.connectors.service.connection_service import installed_connector
from tai42_skeleton.interactions.ask.prepared import AskShape
from tai42_skeleton.interactions.session_ask import current_session_asker
from tai42_skeleton.settings.public_base_url import public_base_url_settings

#: The refusal of a call made outside a session.
NO_SESSION_REFUSAL: Final = (
    "connection_request is a session tool: it asks the session's owner, and there is no session here"
)

#: The connect page's path under the deployment's public address, the connector's id appended.
CONNECT_PAGE_PATH: Final = "/connections/connect/"

#: What the flow's last step answers the ask with.
_CONNECTED_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {"connection_id": {"type": "string", "minLength": 1}},
    "required": ["connection_id"],
}


def connect_page_link(connector_id: str, ask_id: str) -> str:
    """The connect page of ``connector_id`` for the ask ``ask_id``, under the deployment's public address."""
    base = public_base_url_settings().base_url
    if base is None:
        raise AssertionError("the connect page's link is built only after the ask's callback was minted on the base")
    return f"{base}{CONNECT_PAGE_PATH}{quote(connector_id, safe='')}?ask={quote(ask_id, safe='')}"


@tai42_app.tools.tool(tags={"connections"}, tier="write")
async def connection_request(connector_id: str) -> dict[str, str]:
    """Ask the session's owner to connect a service, and wait until they have.

    The owner gets a question whose link opens the connect page for the connector (a connect where they hold
    no connection of it, a reconnect where they hold one); it is answered when they complete it there. A connector
    no installed item ships is refused before anything is asked.

    Args:
        connector_id: The connector to connect.

    Returns:
        ``{connection_id}``: the connection the owner made.
    """
    asker = current_session_asker()
    if asker is None:
        raise ToolError(NO_SESSION_REFUSAL)
    try:
        entry = installed_connector(connector_id)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    ask_id = str(uuid.uuid4())

    async def link(_callback_url: str) -> str:
        return connect_page_link(connector_id, ask_id)

    shape = AskShape(question=f"Connect {entry.display_name}", link=link, interaction_id=ask_id)
    answered = await asker.ask(shape, answer_format="external", schema=_CONNECTED_SCHEMA, verifier=None, expiry_at=None)
    return {"connection_id": str(answered.answer["connection_id"])}
