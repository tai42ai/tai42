"""Builders for a valid :class:`PluginSpec` and a resolve response.

The installer, the manifest patch, and the stores all consume a validated
``PluginSpec`` and the registry's resolve-response dict; these helpers produce
minimal-but-valid instances so a test states only the fields it cares about.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from tai42_contract.plugins import PluginSpec

from tai42_skeleton.marketplace.store import InstallRecord

# The default models a COMPATIBLE plugin: the range admits ANY running contract
# version, real or test-pinned, so only tests that choose an explicit range
# exercise the compat gate.
DEFAULT_CONTRACT_RANGE = ">=0.1,<999"


def tool_item(module: str = "tai42_toolbox.tools.gen_uuid", name: str = "gen-uuid") -> dict[str, Any]:
    """A ``tool``-kind provides item."""
    return {"kind": "tool", "name": name, "module": module, "description": "Generate a UUID"}


def mcp_server_item(name: str = "srv", command: str = "srv-mcp") -> dict[str, Any]:
    """An ``mcp-server``-kind provides item launching ``command``."""
    return {"kind": "mcp-server", "name": name, "mcp": {"command": command}, "description": "A stdio MCP server"}


def skill_item(name: str = "notes", path: str = "skills/notes", description: str = "Take notes") -> dict[str, Any]:
    """A ``skill``-kind provides item whose folder is ``path`` under the plugin's import package."""
    return {"kind": "skill", "name": name, "skill": {"path": path}, "description": description}


def install_row(spec: PluginSpec, *, version: str | None = None, sha256: str | None = None) -> InstallRecord:
    """The install-store row a pypi install of ``spec`` at ``version`` (default: its own) records."""
    return InstallRecord(
        ref=spec.ref,
        version=version or spec.version,
        source="pypi",
        repository_url=None,
        tag=None,
        sha256=sha256,
        spec=spec.model_dump(mode="json"),
        installed_at=datetime.now(UTC),
    )


def router_item(
    *,
    name: str = "relay",
    module: str = "tai42_relay.routes",
    base: str = "relay",
    paths: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """A ``router``-kind provides item with a declared routes block.

    ``paths`` defaults to one public GET and one authed POST so a fixture carries
    both a public and an authed row; a caller states only the rows it cares about.
    """
    return {
        "kind": "router",
        "name": name,
        "module": module,
        "description": "A relay router",
        "routes": {
            "base": base,
            "paths": paths
            if paths is not None
            else [
                {"path": "/status", "methods": ["GET"], "public": True},
                {"path": "/events", "methods": ["POST"], "public": False},
            ],
        },
    }


def connector_item(connector_id: str = "acme", *, way: str = "oauth", discovered: bool = False) -> dict[str, Any]:
    """An ``mcp-server``-kind provides item named ``connector_id`` that ships the connector ``connector_id``.

    The connector serves one sub-service ``main``. ``way`` is the credential kind of its one way: ``oauth``
    (a declared sign-in, or, ``discovered``, one naming no endpoints) or ``form`` (one secret header field).
    """
    if way == "oauth":
        sign_in: dict[str, Any] = (
            {}
            if discovered
            else {
                "endpoints": {
                    "authorize": "https://auth.example.com/authorize",
                    "token": "https://auth.example.com/token",
                },
                "issuer": "https://auth.example.com",
            }
        )
        credential: dict[str, Any] = {"kind": "oauth", "oauth": sign_in}
    else:
        credential = {
            "kind": "form",
            "fields": [{"key": "x_api_key", "label": "API key", "target": "header", "secret": True}],
        }
    main: dict[str, Any] = {
        "id": "main",
        "display_name": "Main",
        "mcp_server": {"type": "http", "url": "https://mcp.example.com/mcp"},
    }
    if way == "oauth" and not discovered:
        main["scopes"] = ["read"]
    return {
        "kind": "mcp-server",
        "name": connector_id,
        "description": f"The {connector_id} connector",
        "connector": {
            "id": connector_id,
            "category": "productivity",
            "ways": [{"id": way, "label": f"Connect with {way}", "credential": credential}],
            "sub_services": {"main": main},
        },
    }


def make_spec(
    *,
    namespace: str = "tai42",
    name: str = "toolbox",
    package: str | None = "tai42-toolbox",
    version: str = "1.0.0",
    provides: list[dict[str, Any]] | None = None,
    contract: str | None = DEFAULT_CONTRACT_RANGE,
) -> PluginSpec:
    """A valid :class:`PluginSpec` with one tool item unless ``provides`` is given.

    ``package=None`` builds a descriptor-only plugin (valid only when every provides item
    is a data item, an mcp-server); ``contract=None`` declares no contract range, as an
    all-mcp-server spec must."""
    document: dict[str, Any] = {
        "spec_version": 1,
        "namespace": namespace,
        "name": name,
        "version": version,
        "description": "A test plugin",
        "license": "Apache-2.0",
        "categories": ["dev"],
        "provides": provides if provides is not None else [tool_item()],
    }
    if contract is not None:
        document["contract"] = contract
    if package is not None:
        document["package"] = package
    return PluginSpec.model_validate(document)


def spec_with_migrations(*, name: str = "acct", package: str = "tai42-acct", version: str = "1.0.0") -> PluginSpec:
    """A table-owning tool plugin whose spec names a ``migrations`` directory."""
    return PluginSpec.model_validate(
        {
            "spec_version": 1,
            "namespace": "tai42",
            "name": name,
            "package": package,
            "version": version,
            "description": "A table-owning test plugin",
            "license": "Apache-2.0",
            "contract": ">=0.1,<1.0",
            "categories": ["dev"],
            "provides": [tool_item(module="tai42_acct.tools.x", name="acct-x")],
            "migrations": "migrations",
        }
    )


def make_resolved(
    spec: PluginSpec,
    *,
    source: str = "pypi",
    version: str | None = None,
    repository_url: str | None = None,
    tag: str | None = None,
    artifact_ref: str | None = None,
    sha256: str | None = None,
    advisories: list[dict[str, Any]] | None = None,
    contract_range: str | None = DEFAULT_CONTRACT_RANGE,
) -> dict[str, Any]:
    """The registry resolve-response dict the installer consumes.

    For a github source, ``artifact_ref`` defaults to a plausible codeload
    tag-tarball URL and ``sha256`` to a valid hex digest so the resolve passes the
    installer's github-provenance presence check; a test asserting the verified
    fetch fakes the download and can override either.
    """
    pinned = version if version is not None else spec.version
    default_artifact = f"https://codeload.github.com/tai42ai/{spec.name}/tar.gz/refs/tags/v{pinned}"
    return {
        "ref": spec.ref,
        "package": spec.package,
        "source": source,
        "repository_url": repository_url,
        "version": pinned,
        "tag": tag,
        "artifact_ref": artifact_ref if artifact_ref is not None else default_artifact,
        "sha256": sha256 if sha256 is not None else "0" * 64,
        "contract_range": contract_range,
        "spec": spec.model_dump(mode="json"),
        "advisories": advisories if advisories is not None else [],
    }
