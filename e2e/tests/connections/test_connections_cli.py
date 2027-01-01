"""``tai connectors list`` and ``tai connections`` run as an operator runs them, against the fixture items' connectors.

* ``connectors list`` prints a row per connector of the directory, its ways' ids in one cell.
* ``connect --field-file`` sends a file's text, its line end stripped, as the way's field; ``list`` prints the
  connection's row.
* ``sub-services --enable`` leaves enabled exactly the sub-services named.
* ``settings`` replaces a connection's own settings with what its options give, and clears them where none is given.
* ``connect`` and ``reconnect`` under an ``oauth`` way print the sign-in's URL alone, and that URL completes the flow.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path

import pytest
from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL

from tai42_e2e.connections import (
    authorize,
    complete,
    connection_view,
    connector_directory,
    disconnect_all,
    set_vendor_app,
    start_connect,
)
from tai42_e2e.manifests import NOAUTH_MULTI_CONNECTOR, TOOL_CONNECTOR, TWO_WAY_CONNECTOR
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import cli_refusal, run_tai
from tai42_e2e_fixtures.connection_steps import MARKS_REFUSAL
from tai42_e2e_fixtures.fingerprint import fingerprint
from tai42_e2e_kinds.names import EXTERNAL_CONNECTOR, EXTERNAL_FORM_FIELD, EXTERNAL_FORM_WAY

pytestmark = pytest.mark.needs("kind:connectors", "topology:replicas", "cli")

#: The CLI prompts where it resolves no key; the stack runs with access control off, so any value is accepted.
_ANY_KEY = "sk-e2e-cli-not-a-real-key"


def _printed(stack: TaiStack, cwd: Path, *args: str, json_flag: bool = False) -> str:
    """The stdout of ``tai <args...>``, once it succeeded with nothing on stderr."""
    ran = run_tai(stack.origin(stack.port_a), _ANY_KEY, cwd, *args, json_flag=json_flag)
    assert (ran.returncode, ran.stderr) == (0, ""), f"stderr:\n{ran.stderr}\nstdout:\n{ran.stdout}"
    return ran.stdout


def _rows(table: str) -> list[dict[str, str]]:
    """A printed table's rows by header, each cell read by the separator line's dash runs."""
    header, separator, *lines = table.splitlines()
    spans = [run.span() for run in re.finditer(r"-+", separator)]
    return [{header[start:end].strip(): line[start:end].strip() for start, end in spans} for line in lines]


async def test_connectors_list_prints_each_connector_with_its_ways(connections_stack: TaiStack, tmp_path: Path) -> None:
    directory = await connector_directory(connections_stack.api(port=connections_stack.port_a))
    rows = _rows(_printed(connections_stack, tmp_path, "connectors", "list"))
    assert rows == [
        {
            "id": entry["id"],
            "name": entry["name"],
            "display_name": entry["display_name"],
            "source": "marketplace",
            "category": entry["category"],
            "cardinality": entry["cardinality"],
            "ways": ", ".join(way["id"] for way in entry["ways"]),
            "client_credentials": entry["client_credentials"] or "",
        }
        for entry in directory.values()
    ]
    two_way = next(row for row in rows if row["id"] == TWO_WAY_CONNECTOR)
    assert two_way["ways"] == "key, signin"


@pytest.mark.needs("mutable", "probe-tools", "setting:manifest:connectors=e2e_tool")
async def test_a_field_file_s_text_is_the_connection_s_field_and_list_prints_the_connection(
    connections_stack: TaiStack, tmp_path: Path
) -> None:
    stack = connections_stack
    api = stack.api(port=stack.port_a)
    await disconnect_all(api, TOOL_CONNECTOR, DEPLOYMENT_PRINCIPAL)
    token = tmp_path / "token.txt"
    token.write_text("SENTINEL-from-file\n")

    connect = ("connections", "connect", TOOL_CONNECTOR, "--way", "token", "--field-file", f"token={token}")
    record = json.loads(_printed(stack, tmp_path, *connect, json_flag=True))
    async with stack.mcp(port=stack.port_a) as mcp:
        in_hand = (await mcp.call_tool("e2e_connection_in_hand")).data
    assert (in_hand["id"], in_hand["fields"]) == (
        record["connection_id"],
        {"token": fingerprint("SENTINEL-from-file")},
    )

    (row,) = [
        row
        for row in _rows(_printed(stack, tmp_path, "connections", "list"))
        if row["connection_id"] == record["connection_id"]
    ]
    assert row == {
        "connection_id": record["connection_id"],
        "connector_id": TOOL_CONNECTOR,
        "way": "token",
        "account_identity": record["account_identity"] or "",
        "state": "connected",
        "scopes_wanted": "",
        "visibility": "private",
        "owner": DEPLOYMENT_PRINCIPAL,
        "vendor_revocation": "",
        "unavailable": "",
    }
    await api.delete(f"/api/connections/{record['connection_id']}")


@pytest.mark.needs("mutable", "setting:manifest:connectors=e2e_noauth_multi", "setting:managed-mcp-server")
@pytest.mark.timeout(240)
async def test_sub_services_leaves_enabled_exactly_the_ones_named(connections_stack: TaiStack, tmp_path: Path) -> None:
    stack = connections_stack
    api = stack.api(port=stack.port_a)
    await disconnect_all(api, NOAUTH_MULTI_CONNECTOR, DEPLOYMENT_PRINCIPAL)
    record = await start_connect(api, NOAUTH_MULTI_CONNECTOR, way="open")
    connection_id = str(record["connection_id"])
    assert sorted(record["enabled_sub_services"]) == ["alpha", "beta"], record

    for named in (["alpha"], ["alpha", "beta"]):
        enable = [option for sub_service in named for option in ("--enable", sub_service)]
        act = ("connections", "sub-services", connection_id, *enable)
        answer = json.loads(_printed(stack, tmp_path, *act, json_flag=True))
        assert (answer["connection_id"], answer["enabled_sub_services"]) == (connection_id, named), answer
        assert answer["consent_required"] is False, answer
        view = await api.get(f"/api/connections/{connection_id}")
        assert sorted(view["enabled_sub_services"]) == named, view
    await api.delete(f"/api/connections/{connection_id}")


@pytest.mark.needs(
    "mutable",
    "helper:idp",
    "setting:manifest:connectors=e2e_twoway",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins",
)
async def test_a_sign_in_prints_its_url_alone_and_the_url_completes_the_flow(
    connections_stack: TaiStack, oauth_idp: OAuthIdp, tmp_path: Path
) -> None:
    stack = connections_stack
    api = stack.api(port=stack.port_a)
    await set_vendor_app(api, TWO_WAY_CONNECTOR, oauth_idp.base_url)
    await disconnect_all(api, TWO_WAY_CONNECTOR, DEPLOYMENT_PRINCIPAL)

    async def signed_in(*args: str) -> str:
        """The connection the sign-in a command printed the URL of completes."""
        (url,) = _printed(stack, tmp_path, "connections", *args).splitlines()
        assert url.startswith(f"{oauth_idp.base_url}/authorize?"), url
        status, completed = await complete(api, await authorize(url))
        assert (status, completed["kind"]) == (200, "success"), completed
        return str(completed["connection_id"])

    connection_id = await signed_in("connect", TWO_WAY_CONNECTOR, "--way", "signin")
    assert await signed_in("reconnect", connection_id) == connection_id
    await api.delete(f"/api/connections/{connection_id}")


@pytest.mark.needs("mutable", "setting:manifest:connectors=e2e_external")
async def test_settings_replaces_a_connections_own_and_clears_them_where_none_is_given(
    connections_stack: TaiStack, tmp_path: Path, uniq: Callable[[str], str]
) -> None:
    stack = connections_stack
    api = stack.api(port=stack.port_a)
    fields = {EXTERNAL_FORM_FIELD: uniq("account")}
    made = await start_connect(api, EXTERNAL_CONNECTOR, way=EXTERNAL_FORM_WAY, fields=fields)
    connection_id = str(made["connection_id"])
    act = ("connections", "settings", connection_id)
    given = tmp_path / "settings.json"
    given.write_text(json.dumps({"low_mark": 1, "high_mark": 5}))

    options_and_stored: list[tuple[list[str], dict[str, int]]] = [
        (["--set", "low_mark=2"], {"low_mark": 2}),
        (["--settings", '{"high_mark": 9}'], {"high_mark": 9}),
        (["--settings-file", str(given), "--set", "low_mark=3"], {"low_mark": 3, "high_mark": 5}),
    ]
    for options, stored in options_and_stored:
        answer = json.loads(_printed(stack, tmp_path, *act, *options, json_flag=True))
        assert answer == {"connection_id": connection_id, "settings": stored}
        assert (await connection_view(api, connection_id))["settings"] == stored

    refused = run_tai(
        stack.origin(stack.port_a), _ANY_KEY, tmp_path, *act, "--set", "low_mark=6", "--set", "high_mark=5"
    )
    assert cli_refusal(refused, 400) == MARKS_REFUSAL
    assert (await connection_view(api, connection_id))["settings"] == {"low_mark": 3, "high_mark": 5}

    answer = json.loads(_printed(stack, tmp_path, *act, json_flag=True))
    assert answer == {"connection_id": connection_id, "settings": {}}
    assert (await connection_view(api, connection_id))["settings"] == {}
