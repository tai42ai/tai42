"""The ``_meta`` keys a call carries to a server that runs in its owner's session.

The connectors' log rule masks the values under the first two.
"""

from __future__ import annotations

from typing import Final

#: The owner's private connections, by connector id.
OWNER_CONNECTIONS_KEY: Final = "tai42/connections"

#: The owner's values of variables, by name.
OWNER_VARIABLES_KEY: Final = "tai42/variables"

#: The call's id.
CALL_ID_KEY: Final = "tai42/call"

#: The seconds the call may take.
CALL_SECONDS_KEY: Final = "tai42/call_seconds"
