"""The ``token`` values the fake connect-ask step reads on a ``form`` connection, and the texts it
leaves the ask open with."""

from __future__ import annotations

from typing import Final

#: The ``token`` value whose connection the step holds, and the text it holds the ask with.
HOLDING_TOKEN: Final = "connect-ask-hold"
HOLD_TEXT: Final = "the account is not bound to the session yet"

#: The ``token`` value whose connection the step asks the person's word on, and the question they say yes to.
CONFIRMING_TOKEN: Final = "connect-ask-confirm"
CONFIRM_TEXT: Final = "Give the session this account?"

#: The ``token`` value whose connection the step faults on, with an error no person reads.
FAULTING_TOKEN: Final = "connect-ask-fault"

#: The ``token`` value whose connection the step withdraws the ask for, between its read and its answer.
WITHDRAWING_TOKEN: Final = "connect-ask-withdraw"
