"""The versioned documents a router operation wrote, apart from the access-control boot seed."""

from __future__ import annotations

from typing import Any

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL

from ..versioning.conftest import FakeVersioningPg


def non_boot_documents(pg: FakeVersioningPg) -> list[dict[str, Any]]:
    """The versioned documents excluding what the access-control startup seeds into the store
    at every boot — the role templates and the deployment's own principal's policy history."""
    return [
        d for d in pg.documents if d["kind"] != "role" and (d["kind"], d["name"]) != ("ac_policy", DEPLOYMENT_PRINCIPAL)
    ]
