"""The ``acme_status`` tool: report the status of an Acme account.

Importing this module registers the tool through the global ``tai42_app`` handle; the host imports it
through the manifest's ``tools[].module``. Where the item declares a connector, a call reads the acting
user's connection with ``tai42_contract.connectors.call_connection()`` and hands it to its client.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app


@tai42_app.tools.tool(tags={"acme"})
async def acme_status(account: str) -> dict[str, str]:
    """Report the status of an Acme account.

    Args:
        account: The Acme account to report on.

    Returns:
        ``{"account": <account>, "status": <status>}``.
    """
    return {"account": account, "status": "unknown"}
