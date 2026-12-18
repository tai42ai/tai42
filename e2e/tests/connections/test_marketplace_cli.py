"""``tai marketplace`` over an MCP server's address: the look-up, the install, the vendor app, the uninstall.

Each case drives the real ``tai`` console script as the root key's caller against the discovered-servers
profile (access control on) and the OAuth MCP fixture, and reads what the act left through the API.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.connections import connector_directory
from tai42_e2e.marketplace_installed import installed_refs
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import run_tai
from tai42_e2e_fixtures.oauth_mcp_server import OAuthMcpServer

pytestmark = pytest.mark.needs(
    "cli",
    "kind:connectors",
    "kind:identity",
    "mutable",
    "helper:oauth-mcp-server",
    "topology:replicas",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins+https-test-origin",
)

_SECRET = "SENTINEL-vendor-secret"


@pytest.fixture
def marketplace(discovered_connectors_stack: TaiStack, tmp_path: Path) -> Callable[..., tuple[int, str, str]]:
    """Run ``tai marketplace <args...>``; answers its exit code, stdout and stderr."""
    stack = discovered_connectors_stack
    token = stack.auth_token
    assert token is not None, "the discovered-servers stack is seeded with a root token"

    def run(*args: str, json_flag: bool = True) -> tuple[int, str, str]:
        done = run_tai(stack.origin(stack.port_a), token, tmp_path, "marketplace", *args, json_flag=json_flag)
        return done.returncode, done.stdout, done.stderr

    return run


def _answer(ran: tuple[int, str, str]) -> dict[str, Any]:
    """The ``--json`` answer of a command that succeeded."""
    code, stdout, stderr = ran
    assert code == 0, f"exit {code}; stderr:\n{stderr}\nstdout:\n{stdout}"
    return json.loads(stdout)


def _refused(ran: tuple[int, str, str], text: str) -> None:
    """The command exited ``1`` with the server's ``text`` on stderr."""
    code, stdout, stderr = ran
    assert code == 1, f"exit {code}; stderr:\n{stderr}\nstdout:\n{stdout}"
    assert text in stderr, stderr


async def test_a_server_is_looked_up_installed_from_its_address_and_uninstalled(
    discovered_connectors_stack: TaiStack,
    marketplace: Callable[..., tuple[int, str, str]],
    server: OAuthMcpServer,
    uniq: Callable[[str], str],
) -> None:
    api = discovered_connectors_stack.api(port=discovered_connectors_stack.port_a)

    found = _answer(marketplace("discover", server.mcp_url))
    assert (found["issuer"], found["authorization_servers"]) == (server.issuer, [server.issuer]), found
    assert found["suggested_id"] not in await installed_refs(api)

    name = uniq("srv")
    options = ["--name", name, "--display-name", "Fixture Server", "--category", "dev-tools", "--scope", "mcp"]
    preview = _answer(marketplace("install", server.mcp_url, *options, "--dry-run"))
    assert preview["ref"] == name, preview
    assert name not in await installed_refs(api)
    _refused(
        marketplace("install", server.mcp_url, *options, "--version", "1.0.0"), "version is not taken with address"
    )

    code, stdout, stderr = marketplace("install", server.mcp_url, *options, json_flag=False)
    assert code == 0, stderr
    assert stdout.splitlines()[-1] == f"Next: tai connections connect {name}", stdout
    assert name in await installed_refs(api)
    # The name the command ends with is the connector's id.
    connector = (await connector_directory(api))[name]
    assert (connector["item"], connector["display_name"], connector["category"]) == (
        name,
        "Fixture Server",
        "dev-tools",
    ), connector

    assert _answer(marketplace("uninstall", name))["ref"] == name
    assert name not in await installed_refs(api)


async def test_the_vendor_app_of_an_installed_server_is_set_read_and_removed(
    discovered_connectors_stack: TaiStack,
    marketplace: Callable[..., tuple[int, str, str]],
    server: OAuthMcpServer,
    uniq: Callable[[str], str],
    tmp_path: Path,
) -> None:
    api = discovered_connectors_stack.api(port=discovered_connectors_stack.port_a)
    name = uniq("srv")
    await api.post("/api/marketplace/install", json={"address": server.mcp_url, "name": name})

    def vendor_app(verb: str, *options: str) -> tuple[int, str, str]:
        return marketplace("connector", "vendor-app", verb, name, name, *options)

    discovery = _answer(vendor_app("discover"))
    assert discovery["authorization_servers"] == [server.issuer], discovery
    assert discovery["redirect_uri"], discovery
    missing = f"connector {name} of {name} has no vendor app"
    _refused(vendor_app("get"), missing)

    secret_file = tmp_path / "client-secret"
    secret_file.write_text(f"{_SECRET}\n")
    put = vendor_app(
        "set", "--client-id", "fixture-app", "--client-secret-file", str(secret_file), "--issuer", server.issuer
    )
    view = _answer(put)
    assert (view["client_id"], view["issuer"], view["secret_set"]) == ("fixture-app", server.issuer, True), view
    assert _SECRET not in "".join(put[1:])
    assert _answer(vendor_app("get")) == view
    assert _answer(vendor_app("discover"))["client_set"] is True

    assert _answer(vendor_app("remove")) == view
    _refused(vendor_app("get"), missing)

    await api.post("/api/marketplace/uninstall", json={"ref": name})
