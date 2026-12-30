"""A custom connector type whose server runs in its maker's session and is given connectors' values alone.

It is the type of :mod:`tai42_e2e_fixtures.connector_type` without its ``variables`` field. A stack registers it by
a ``lifecycle_modules`` row of this module.
"""

from __future__ import annotations

from typing import Final

from tai42_contract.connectors.types import get_connector_type, register_connector_type

from tai42_e2e_fixtures.connector_type import OWNER_SESSION

OWNER_CONNECTORS_TYPE: Final = "e2e-owner-connectors"

OWNER_CONNECTORS: Final = OWNER_SESSION.model_copy(
    update={
        "id": OWNER_CONNECTORS_TYPE,
        "label": "E2E server with its owner's connectors",
        "definition": tuple(field for field in OWNER_SESSION.definition if field.kind != "variables"),
    }
)

# The registry is the process's, and a reload imports a manifest's module again.
if get_connector_type(OWNER_CONNECTORS_TYPE) is None:
    register_connector_type(OWNER_CONNECTORS)
