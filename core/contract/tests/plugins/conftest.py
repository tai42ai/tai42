"""Shared plugin-spec test data."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest


@pytest.fixture
def connector_block() -> Callable[..., dict[str, Any]]:
    """Build a connector block of one declared ``oauth`` way over one http sub-service, with overrides."""

    def build(**overrides: Any) -> dict[str, Any]:
        block: dict[str, Any] = {
            "id": "acme",
            "category": "productivity",
            "ways": [
                {
                    "id": "signin",
                    "label": "Sign in",
                    "credential": {
                        "kind": "oauth",
                        "oauth": {
                            "endpoints": {
                                "authorize": "https://acme.example.com/authorize",
                                "token": "https://acme.example.com/token",
                            },
                            "issuer": "https://acme.example.com",
                        },
                    },
                }
            ],
            "sub_services": {
                "mail": {
                    "id": "mail",
                    "display_name": "Mail",
                    "scopes": ["mail.read"],
                    "mcp_server": {"type": "http", "url": "https://acme.example.com/mcp"},
                }
            },
        }
        block.update(overrides)
        return block

    return build
