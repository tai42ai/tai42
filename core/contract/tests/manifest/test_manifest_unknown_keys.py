"""Every block a manifest nests refuses an unknown key, loudly, naming the key and its place.

A valid manifest touching every nested model is built once; each case plants one
misspelled key at one nested place and asserts the whole manifest is refused with
the key and its location in the error, rather than the key being dropped and the
field it was meant to set keeping its default.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from pydantic import ValidationError

from tai42_contract.manifest import Manifest


def _valid_manifest() -> dict[str, Any]:
    return {
        "tools": [{"title": "tools", "module": "acme.tools", "connector": "acme", "extensions": {"echo": ["chain"]}}],
        "agents": [{"title": "agents", "module": "acme.agents"}],
        "mcp": [
            {
                "title": "acme_files",
                "config": {"url": "https://acme.example/mcp", "headers": {"X-Key": "v"}},
                "managed": {"connector_id": "acme", "sub_service": "files"},
            }
        ],
        "api_tools": {"expose_destructive": False},
        "connectors": [
            {
                "item": "acme",
                "plugin": "acme-tools",
                "display_name": "Acme",
                "connector": {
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
                                        "authorize": "https://acme.example/authorize",
                                        "token": "https://acme.example/token",
                                    },
                                    "issuer": "https://acme.example",
                                },
                            },
                        }
                    ],
                    "sub_services": {
                        "files": {
                            "id": "files",
                            "display_name": "Files",
                            "scopes": ["files.read"],
                            "mcp_server": {"type": "http", "url": "https://acme.example/mcp"},
                        }
                    },
                },
            },
            {
                "item": "alpha",
                "plugin": "acme-tools",
                "display_name": "Alpha",
                "connector": {
                    "id": "alpha",
                    "ways": [
                        {
                            "id": "token",
                            "label": "Token",
                            "credential": {
                                "kind": "form",
                                "fields": [{"key": "api_key", "label": "API key", "target": "env"}],
                            },
                        }
                    ],
                    "sub_services": {
                        "status": {
                            "id": "status",
                            "display_name": "Status",
                            "mcp_server": {"type": "stdio", "command": "alpha-mcp"},
                        }
                    },
                },
            },
        ],
    }


def test_the_valid_manifest_is_accepted():
    manifest = Manifest.model_validate(_valid_manifest())
    assert manifest.api_tools.expose_destructive is False


# (path to the nested mapping, the misspelled key, the location pydantic names)
_NESTED_PLACES: list[tuple[tuple[Any, ...], str, str]] = [
    (("tools", 0), "modul", "tools.0.modul"),
    (("agents", 0), "titel", "agents.0.titel"),
    (("mcp", 0), "managd", "mcp.0.managd"),
    (("mcp", 0, "config"), "header", "mcp.0.config.header"),
    (("mcp", 0, "managed"), "sub_servic", "mcp.0.managed.sub_servic"),
    (("api_tools",), "expose_destrutive", "api_tools.expose_destrutive"),
    (("connectors", 0), "itme", "connectors.0.itme"),
    (("connectors", 0, "connector"), "client_id_env", "connectors.0.connector.client_id_env"),
    (
        ("connectors", 0, "connector", "ways", 0, "credential", "oauth", "endpoints"),
        "revok",
        "connectors.0.connector.ways.0.credential.oauth.endpoints.revok",
    ),
    (
        ("connectors", 0, "connector", "sub_services", "files"),
        "scope",
        "connectors.0.connector.sub_services.files.scope",
    ),
    (
        ("connectors", 0, "connector", "sub_services", "files", "mcp_server"),
        "extra_header",
        "connectors.0.connector.sub_services.files.mcp_server.extra_header",
    ),
    (
        ("connectors", 1, "connector", "ways", 0, "credential", "fields", 0),
        "requird",
        "connectors.1.connector.ways.0.credential.fields.0.requird",
    ),
]


@pytest.mark.parametrize(("path", "key", "location"), _NESTED_PLACES, ids=[place[2] for place in _NESTED_PLACES])
def test_an_unknown_nested_key_is_refused_naming_it(path: tuple[Any, ...], key: str, location: str):
    data = copy.deepcopy(_valid_manifest())
    block: Any = data
    for step in path:
        block = block[step]
    block[key] = True
    with pytest.raises(ValidationError) as refused:
        Manifest.model_validate(data)
    errors = refused.value.errors()
    assert [(".".join(str(part) for part in error["loc"]), error["type"]) for error in errors] == [
        (location, "extra_forbidden")
    ], errors
    assert key in str(refused.value)


def test_a_misspelled_api_tools_key_is_refused_instead_of_leaving_destructive_exposed():
    with pytest.raises(ValidationError, match="expose_destrutive"):
        Manifest.model_validate({"api_tools": {"expose_destrutive": False}})
