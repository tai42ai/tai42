"""The ownership of the state and template rows a test stores."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tai42_contract.states.ownership import StateOwnership, StateTemplateOwnership

STATE_OWNERSHIP = StateOwnership(owner="user-a")
TEMPLATE_OWNERSHIP = StateTemplateOwnership(owner="user-a")


def ownership_json(row: Mapping[str, Any]) -> Any:
    """The row's ``ownership`` as the database answers it; for a row stored without one, ``user-a``'s own."""
    return row["ownership"] if "ownership" in row else STATE_OWNERSHIP.model_dump(mode="json")
