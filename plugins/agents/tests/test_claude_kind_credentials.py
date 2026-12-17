"""The placing of a turn's credentials: the files of each way and connection, and what the engine is told of them."""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from pydantic import SecretStr
from tai42_contract.agent_kinds import ConnectionEntry
from tai42_contract.connectors.models import ResolvedConnection
from tai42_contract.sandbox import ExecResult

from tai42_agents.claude_code.composition import compose_options
from tai42_agents.claude_code.connector import CONNECTOR
from tai42_agents.claude_code.engine.protocol import TakenFrame
from tai42_agents.claude_code.kind.credentials import CredentialPlacementError, place_credentials
from tai42_agents.claude_code.kind.delivery import (
    DeliveryEndedError,
    EngineGoneError,
    RelayFailedError,
)
from tai42_agents.claude_code.kind.home import SessionCommandError
from tai42_agents.claude_code.settings import ClaudeConnectionEntry, claude_code_settings
from tai42_agents.claude_code.template import ClaudeCodeKindSettings

from ._credential_placing import Hold, run
from ._credential_ways import KEYLESS_FOUNDRY_GATEWAY, WAYS, connection
from ._kind_engine import REFUSED, read, send
from ._session_runtime_fake import ENGINE_HOME, HOME_READ, SESSION_HOME, ExecCall, exited
from ._waits import DEADLINE_SECONDS

DEPLOYMENT = "TAI_AGENTS_CLAUDE_DEPLOYMENT_CREDENTIAL"


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_BASE_IMAGE", "registry.example/claude@sha256:" + "a" * 64)
    claude_code_settings.cache_clear()
    yield
    claude_code_settings.cache_clear()


SIGNED_IN = {"claude_code": connection(fields={"anthropic_api_key": "s"})}


def shared(**env_by_connection: str) -> list[ConnectionEntry]:
    """The entries the platform hands: each connection id with the variable the engine reads it as."""
    return [
        ClaudeConnectionEntry(connection_id=connection_id, env=env) for connection_id, env in env_by_connection.items()
    ]


def refusal(credentials: Mapping[str, SecretStr | ResolvedConnection], entries: Sequence[ConnectionEntry] = ()) -> str:
    """The text of a placing that is refused with nothing written and nothing sent, the home read alone."""
    refusals: list[str] = []

    async def scenario(hold: Hold) -> None:
        with pytest.raises(CredentialPlacementError) as raised:
            await place_credentials(hold.runtime, hold.delivery, hold.session_home)
        assert [call.argv for call in hold.runtime.sandbox.execs] == [HOME_READ]
        assert (await hold.opened()).written.empty()
        refusals.append(str(raised.value))

    run(credentials, scenario, entries)
    return refusals[0]


def test_every_way_of_the_connector_is_read_here() -> None:
    assert list(WAYS) == [way.id for way in CONNECTOR.ways]


@pytest.mark.parametrize("way", WAYS)
def test_a_connection_places_the_files_of_its_one_way(way: str) -> None:
    fields, files, secret = WAYS[way]
    declared = CONNECTOR.way(way)
    assert declared is not None

    async def scenario(hold: Hold) -> None:
        placed, frame = await hold.placed()
        assert placed == files
        assert sorted(frame["secret"]) == sorted(secret)
        assert frame["type"] == "credentials"
        assert frame["signin"] == {"way": way, "label": declared.label}

    run({"claude_code": connection(way, fields)}, scenario)


def test_a_gateway_that_holds_no_key_turns_the_providers_sign_in_off() -> None:
    fields, files = KEYLESS_FOUNDRY_GATEWAY

    async def scenario(hold: Hold) -> None:
        placed, frame = await hold.placed()
        assert placed == files
        assert frame["secret"] == []

    run({"claude_code": connection("foundry_gateway", fields)}, scenario)


@pytest.mark.parametrize("way", [way for way in WAYS if way != "login"])
def test_the_deployments_credential_is_placed_as_a_connections(way: str) -> None:
    fields, files, secret = WAYS[way]

    async def scenario(hold: Hold) -> None:
        placed, frame = await hold.placed()
        assert placed == files
        assert sorted(frame["secret"]) == sorted(secret)
        assert frame["signin"] == {"setting": DEPLOYMENT}

    run({DEPLOYMENT: SecretStr(json.dumps({"way": way, "fields": fields}))}, scenario)


def test_a_shared_connection_is_one_secret_file_of_its_variable() -> None:
    credentials = {
        "claude_code": connection("login"),
        "granted": connection(access_token="one"),
        "typed": connection(fields={"key": "two", "note": ""}),
    }

    async def scenario(hold: Hold) -> None:
        placed, frame = await hold.placed()
        assert placed == {"ACME_TOKEN": "one", "RELAY_KEY": "two"}
        assert frame["secret"] == ["ACME_TOKEN", "RELAY_KEY"]

    run(credentials, scenario, shared(granted="ACME_TOKEN", typed="RELAY_KEY"))


def test_a_shared_connection_whose_variable_is_files_stands_beside_a_ways_key_file(tmp_path: Path) -> None:
    fields, files, _ = WAYS["vertex_service_account"]
    credentials = {
        "claude_code": connection("vertex_service_account", fields),
        "granted": connection(access_token="one"),
    }

    async def scenario(hold: Hold) -> None:
        _, frame = await hold.placed()
        [_, call] = hold.runtime.sandbox.execs
        unpacked = subprocess.run(
            ["tar", "-x", "-C", str(tmp_path)], input=call.stdin, capture_output=True, check=False
        )
        assert unpacked.returncode == 0, unpacked.stderr.decode()
        written = {str(path.relative_to(tmp_path)): path.read_text() for path in tmp_path.rglob("*") if path.is_file()}
        assert written == {**files, "files": "one"}
        assert sorted(frame["secret"]) == ["GOOGLE_APPLICATION_CREDENTIALS", "files"]

    run(credentials, scenario, shared(granted="files"))


def test_the_shared_connections_are_the_entries_handed_and_not_the_setting_as_it_now_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_CONNECTIONS", json.dumps([{"connection_id": "granted", "env": "OTHER"}]))
    claude_code_settings.cache_clear()

    async def scenario(hold: Hold) -> None:
        placed, _ = await hold.placed()
        assert placed == {"ACME_TOKEN": "one"}

    credentials = {"claude_code": connection("login"), "granted": connection(access_token="one")}
    run(credentials, scenario, shared(granted="ACME_TOKEN"))


def test_the_files_are_one_exec_that_removes_the_others_before_the_engine_is_told() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()

        def _writes(call: ExecCall) -> ExecResult:
            assert handle.written.empty()
            return exited(0)

        hold.runtime.sandbox.on_exec = _writes
        placing = asyncio.create_task(place_credentials(hold.runtime, hold.delivery, hold.session_home))
        frame = await read(handle)
        assert not placing.done()
        send(handle, TakenFrame(id=frame["id"]))
        await placing
        read_home, call = hold.runtime.sandbox.execs
        assert read_home.argv == HOME_READ
        creds = f"{ENGINE_HOME}/creds"
        assert call.argv == [
            "sh",
            "-c",
            f'mkdir -p {creds} && staged=$(mktemp -d {creds}/.replacing.XXXXXX) && tar -x -C "$staged" && '
            f'mv -f "$staged"/ANTHROPIC_API_KEY {creds}/ANTHROPIC_API_KEY && '
            f"find {creds} -mindepth 1 ! -path {creds}/ANTHROPIC_API_KEY -delete",
        ]
        assert call.timeout_seconds == 60

    run(SIGNED_IN, scenario)


def test_the_options_are_composed_as_the_settings_now_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_MODEL", "a-model")
    claude_code_settings.cache_clear()

    async def scenario(hold: Hold) -> None:
        _, frame = await hold.placed()
        template = hold.runtime.template
        said = ClaudeCodeKindSettings.of_stored(template.kind_settings)
        assert frame["options"] == compose_options(said, template.kind_folders, home=SESSION_HOME)
        assert frame["options"]["model"] == "a-model"

    run(SIGNED_IN, scenario)


def test_with_no_engine_up_the_files_are_written_and_the_next_one_is_told() -> None:
    async def scenario(hold: Hold) -> None:
        await place_credentials(hold.runtime, hold.delivery, hold.session_home)
        assert hold.files() == {"ANTHROPIC_API_KEY": "s"}
        assert (await read(await hold.opened()))["type"] == "credentials"

    run(SIGNED_IN, scenario)


def test_an_engine_that_ends_before_it_read_the_files_leaves_them_placed() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        placing = asyncio.create_task(place_credentials(hold.runtime, hold.delivery, hold.session_home))
        await read(handle)
        handle.exit(0)
        (await asyncio.wait_for(hold.runtime.sandbox.started.get(), DEADLINE_SECONDS)).exit(REFUSED)
        await asyncio.wait_for(placing, DEADLINE_SECONDS)
        assert isinstance(await hold.delivery.wait_end(), EngineGoneError)

    run(SIGNED_IN, scenario)


def test_relays_that_fail_before_the_files_are_read_raise() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        placing = asyncio.create_task(place_credentials(hold.runtime, hold.delivery, hold.session_home))
        await read(handle)
        handle.send(b"no frame\n")
        with pytest.raises(DeliveryEndedError) as raised:
            await asyncio.wait_for(placing, DEADLINE_SECONDS)
        assert isinstance(raised.value.cause, RelayFailedError)

    run(SIGNED_IN, scenario)


def test_files_that_cannot_be_written_are_not_told_of() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        hold.runtime.sandbox.on_exec = lambda call: exited(2, "no space")
        with pytest.raises(SessionCommandError, match=r"failed \(2\): no space$"):
            await place_credentials(hold.runtime, hold.delivery, hold.session_home)
        assert handle.written.empty()

    run(SIGNED_IN, scenario)


def test_a_credential_of_no_way_is_refused_by_name() -> None:
    ways = ", ".join(WAYS)
    assert refusal({"claude_code": connection("gone")}) == f"connection c-1: no way gone; the ways are {ways}"
    value = SecretStr('{"way": "gone", "fields": {}}')
    assert refusal({DEPLOYMENT: value}) == f"{DEPLOYMENT}: no way gone; the ways are {ways}"


def test_a_field_of_another_way_is_refused_by_name() -> None:
    signed_in = {"claude_code": connection("api_key", {"anthropic_api_key": "s", "aws_region": "r"})}
    assert refusal(signed_in) == "connection c-1: aws_region is not a field of way api_key"


@pytest.mark.parametrize(
    "value", ["sk-value", '"sk-value"', '{"way": "api_key"}', '{"way": "api_key", "fields": {}, "more": "sk-value"}']
)
def test_a_deployment_credential_of_another_shape_is_refused_without_its_value(value: str) -> None:
    assert refusal({DEPLOYMENT: SecretStr(value)}) == f"{DEPLOYMENT} must be an object {{way, fields}}"


def test_no_model_credential_is_refused() -> None:
    assert refusal({}) == f"no model credential was handed: neither connector claude_code nor {DEPLOYMENT}"


@pytest.mark.parametrize(("fields", "count"), [({}, 0), ({"key": "one", "address": "two"}, 2)])
def test_a_shared_connection_that_holds_not_one_value_is_refused(fields: dict[str, str], count: int) -> None:
    held = connection(fields=fields, connection_id="acme")
    assert refusal({**SIGNED_IN, "acme": held}, shared(acme="ACME_TOKEN")) == (
        f"connection acme holds {count} values; env ACME_TOKEN is given one"
    )
