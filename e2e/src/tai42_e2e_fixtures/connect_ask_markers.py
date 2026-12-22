"""The ``token`` values the fake connect-ask step reads on a sign-in ``form`` connection, and its hold's text."""

from __future__ import annotations

from typing import Final

#: The ``token`` value whose connection the step holds, and the text it holds the ask with.
HOLDING_TOKEN: Final = "connect-ask-hold"
HOLD_TEXT: Final = "the account is not bound to the session yet"

#: The ``token`` value whose connection the step faults on, with an error no person reads.
FAULTING_TOKEN: Final = "connect-ask-fault"

#: The ``token`` value whose connection the step withdraws the ask for, between its read and its answer.
WITHDRAWING_TOKEN: Final = "connect-ask-withdraw"
