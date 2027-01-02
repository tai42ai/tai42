"""The connect-ask seam: the steps that have a word before a session's connect ask is answered.

A connect flow that names a session's connect ask answers it at the flow's end, once every step
registered on the connections facade has run without holding it or asking the person's word.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from tai42_contract.connectors.models import ConnectionRecord


@dataclass(frozen=True)
class ConnectAsk:
    """The session's connect ask a connect flow completes: its id, the session that asked and whom it asks.

    ``confirm`` is whether the person has said yes to the question a step asked by :class:`ConnectAskConfirm`.
    """

    ask_id: str
    session_id: str
    addressee: str
    confirm: bool = False


class ConnectAskHold(Exception):  # noqa: N818 - a step's answer, read as the outcome's `ask_held`
    """Raised by a connect-ask step to hold the ask's answer; ``text`` is what the person reads.

    The connection stays made and the ask stays open; answering it later is the step's registrant's.
    """

    def __init__(self, text: str) -> None:
        """Hold the ask with ``text``, the one thing the platform reads of the step."""
        super().__init__(text)
        self.text = text


class ConnectAskConfirm(Exception):  # noqa: N818 - a step's answer, read as the outcome's `ask_confirm`
    """Raised by a connect-ask step that needs the person's word; ``text`` is what they say yes to.

    The connection stays made and the ask stays open; the person's yes runs the steps again with
    :attr:`ConnectAsk.confirm` set.
    """

    def __init__(self, text: str) -> None:
        """Ask the person ``text``, the one thing the platform reads of the step."""
        super().__init__(text)
        self.text = text


#: A step: called under the flow's principal with the connection as written and the ask; it decides
#: from the connection whether it has anything to do, holds the answer by raising :class:`ConnectAskHold`
#: and asks the person's word by raising :class:`ConnectAskConfirm`.
ConnectAskStep = Callable[[ConnectionRecord, ConnectAsk], Awaitable[None]]
