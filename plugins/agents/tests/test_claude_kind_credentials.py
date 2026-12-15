"""The placing of a turn's credentials: the files of each way and connection, and what the engine is told of them."""

from __future__ import annotations

import asyncio
import io
import json
import subprocess
import tarfile
from collections.abc import Callable, Coroutine, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.agent_kinds import ConnectionEntry
from tai42_contract.connectors.models import ConnectionCredential, ResolvedConnection
from tai42_contract.sandbox import ExecResult

from tai42_agents.claude_code.composition import compose_options
from tai42_agents.claude_code.connector import CONNECTOR
from tai42_agents.claude_code.engine.protocol import AttachFrame, HelloFrame, TakenFrame
from tai42_agents.claude_code.kind.credentials import CredentialPlacementError, place_credentials
from tai42_agents.claude_code.kind.delivery import (
    Delivery,
    DeliveryActs,
    DeliveryEndedError,
    EngineGoneError,
    RelayFailedError,
)
from tai42_agents.claude_code.kind.home import SessionCommandError
from tai42_agents.claude_code.kind.relay import RelaySettings
from tai42_agents.claude_code.settings import ClaudeConnectionEntry, claude_code_settings
from tai42_agents.claude_code.template import ClaudeCodeKindSettings

from ._kind_engine import REFUSED, read, send
from ._session_runtime_fake import ENGINE_HOME, SESSION_HOME, ExecCall, FakeExecHandle, FakeSessionRuntime, exited
from ._waits import DEADLINE_SECONDS

DEPLOYMENT = "TAI_AGENTS_CLAUDE_DEPLOYMENT_CREDENTIAL"
KEY_PATH = f"{ENGINE_HOME}/creds/key-files/GOOGLE_APPLICATION_CREDENTIALS"
#: Every way: the fields a credential of it holds, the files placed, and the secret ones' names.
WAYS: dict[str, tuple[dict[str, str], dict[str, str], list[str]]] = {
    "api_key": ({"anthropic_api_key": "s"}, {"ANTHROPIC_API_KEY": "s"}, ["ANTHROPIC_API_KEY"]),
    "auth_token": ({"anthropic_auth_token": "s"}, {"ANTHROPIC_AUTH_TOKEN": "s"}, ["ANTHROPIC_AUTH_TOKEN"]),
    "setup_token": ({"claude_code_oauth_token": "s"}, {"CLAUDE_CODE_OAUTH_TOKEN": "s"}, ["CLAUDE_CODE_OAUTH_TOKEN"]),
    "login": ({}, {}, []),
    "bedrock_api_key": (
        {"aws_bearer_token_bedrock": "s", "aws_region": "us-east-1"},
        {"AWS_BEARER_TOKEN_BEDROCK": "s", "AWS_REGION": "us-east-1", "CLAUDE_CODE_USE_BEDROCK": "1"},
        ["AWS_BEARER_TOKEN_BEDROCK"],
    ),
    "bedrock_aws_keys": (
        {"aws_access_key_id": "i", "aws_secret_access_key": "s", "aws_session_token": "t", "aws_region": "r"},
        {
            "AWS_ACCESS_KEY_ID": "i",
            "AWS_SECRET_ACCESS_KEY": "s",
            "AWS_SESSION_TOKEN": "t",
            "AWS_REGION": "r",
            "CLAUDE_CODE_USE_BEDROCK": "1",
        },
        ["AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"],
    ),
    "mantle_aws_keys": (
        {"aws_access_key_id": "i", "aws_secret_access_key": "s", "aws_session_token": "", "aws_region": "r"},
        {"AWS_ACCESS_KEY_ID": "i", "AWS_SECRET_ACCESS_KEY": "s", "AWS_REGION": "r", "CLAUDE_CODE_USE_MANTLE": "1"},
        ["AWS_SECRET_ACCESS_KEY"],
    ),
    "anthropic_aws_api_key": (
        {"anthropic_aws_api_key": "s", "anthropic_aws_workspace_id": "w", "aws_region": "r"},
        {
            "ANTHROPIC_AWS_API_KEY": "s",
            "ANTHROPIC_AWS_WORKSPACE_ID": "w",
            "AWS_REGION": "r",
            "CLAUDE_CODE_USE_ANTHROPIC_AWS": "1",
        },
        ["ANTHROPIC_AWS_API_KEY"],
    ),
    "anthropic_aws_keys": (
        {
            "aws_access_key_id": "i",
            "aws_secret_access_key": "s",
            "anthropic_aws_workspace_id": "w",
            "aws_region": "r",
        },
        {
            "AWS_ACCESS_KEY_ID": "i",
            "AWS_SECRET_ACCESS_KEY": "s",
            "ANTHROPIC_AWS_WORKSPACE_ID": "w",
            "AWS_REGION": "r",
            "CLAUDE_CODE_USE_ANTHROPIC_AWS": "1",
        },
        ["AWS_SECRET_ACCESS_KEY"],
    ),
    "vertex_service_account": (
        {
            "google_application_credentials": '{\n"k": 1}',
            "anthropic_vertex_project_id": "p",
            "cloud_ml_region": "us",
            "vertex_region_claude_4_5_opus": "eu",
        },
        {
            "key-files/GOOGLE_APPLICATION_CREDENTIALS": '{\n"k": 1}',
            "GOOGLE_APPLICATION_CREDENTIALS": KEY_PATH,
            "ANTHROPIC_VERTEX_PROJECT_ID": "p",
            "CLOUD_ML_REGION": "us",
            "VERTEX_REGION_CLAUDE_4_5_OPUS": "eu",
            "CLAUDE_CODE_USE_VERTEX": "1",
        },
        ["GOOGLE_APPLICATION_CREDENTIALS"],
    ),
    "google_cloud_service_account": (
        {
            "google_application_credentials": "{}",
            "anthropic_google_cloud_project": "p",
            "anthropic_google_cloud_workspace_id": "w",
        },
        {
            "key-files/GOOGLE_APPLICATION_CREDENTIALS": "{}",
            "GOOGLE_APPLICATION_CREDENTIALS": KEY_PATH,
            "ANTHROPIC_GOOGLE_CLOUD_PROJECT": "p",
            "ANTHROPIC_GOOGLE_CLOUD_WORKSPACE_ID": "w",
            "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD": "1",
        },
        ["GOOGLE_APPLICATION_CREDENTIALS"],
    ),
    "foundry_api_key": (
        {"anthropic_foundry_api_key": "s", "anthropic_foundry_resource": "acme"},
        {"ANTHROPIC_FOUNDRY_API_KEY": "s", "ANTHROPIC_FOUNDRY_RESOURCE": "acme", "CLAUDE_CODE_USE_FOUNDRY": "1"},
        ["ANTHROPIC_FOUNDRY_API_KEY"],
    ),
    "foundry_auth_token": (
        {"anthropic_foundry_auth_token": "s", "anthropic_foundry_resource": "acme"},
        {"ANTHROPIC_FOUNDRY_AUTH_TOKEN": "s", "ANTHROPIC_FOUNDRY_RESOURCE": "acme", "CLAUDE_CODE_USE_FOUNDRY": "1"},
        ["ANTHROPIC_FOUNDRY_AUTH_TOKEN"],
    ),
    "bedrock_gateway": (
        {"anthropic_bedrock_base_url": "https://a.example", "anthropic_auth_token": "s"},
        {
            "ANTHROPIC_BEDROCK_BASE_URL": "https://a.example",
            "ANTHROPIC_AUTH_TOKEN": "s",
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1",
        },
        ["ANTHROPIC_AUTH_TOKEN"],
    ),
    "mantle_gateway": (
        {"anthropic_bedrock_mantle_base_url": "https://a.example", "anthropic_auth_token": ""},
        {
            "ANTHROPIC_BEDROCK_MANTLE_BASE_URL": "https://a.example",
            "CLAUDE_CODE_USE_MANTLE": "1",
            "CLAUDE_CODE_SKIP_MANTLE_AUTH": "1",
        },
        [],
    ),
    "anthropic_aws_gateway": (
        {"anthropic_aws_base_url": "https://a.example", "anthropic_aws_workspace_id": "w"},
        {
            "ANTHROPIC_AWS_BASE_URL": "https://a.example",
            "ANTHROPIC_AWS_WORKSPACE_ID": "w",
            "CLAUDE_CODE_USE_ANTHROPIC_AWS": "1",
            "CLAUDE_CODE_SKIP_ANTHROPIC_AWS_AUTH": "1",
        },
        [],
    ),
    "vertex_gateway": (
        {"anthropic_vertex_base_url": "https://a.example", "anthropic_vertex_project_id": "p", "cloud_ml_region": "r"},
        {
            "ANTHROPIC_VERTEX_BASE_URL": "https://a.example",
            "ANTHROPIC_VERTEX_PROJECT_ID": "p",
            "CLOUD_ML_REGION": "r",
            "CLAUDE_CODE_USE_VERTEX": "1",
            "CLAUDE_CODE_SKIP_VERTEX_AUTH": "1",
        },
        [],
    ),
    "google_cloud_gateway": (
        {"anthropic_google_cloud_base_url": "https://a.example", "anthropic_google_cloud_project": "p"},
        {
            "ANTHROPIC_GOOGLE_CLOUD_BASE_URL": "https://a.example",
            "ANTHROPIC_GOOGLE_CLOUD_PROJECT": "p",
            "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD": "1",
            "CLAUDE_CODE_SKIP_ANTHROPIC_GOOGLE_CLOUD_AUTH": "1",
        },
        [],
    ),
    "foundry_gateway": (
        {"anthropic_foundry_base_url": "https://a.example", "anthropic_foundry_api_key": "s"},
        {
            "ANTHROPIC_FOUNDRY_BASE_URL": "https://a.example",
            "ANTHROPIC_FOUNDRY_API_KEY": "s",
            "CLAUDE_CODE_USE_FOUNDRY": "1",
        },
        ["ANTHROPIC_FOUNDRY_API_KEY"],
    ),
}


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_BASE_IMAGE", "registry.example/claude@sha256:" + "a" * 64)
    claude_code_settings.cache_clear()
    yield
    claude_code_settings.cache_clear()


def connection(
    way: str = "api_key",
    fields: Mapping[str, str] | None = None,
    *,
    access_token: str | None = None,
    connection_id: str = "c-1",
) -> ResolvedConnection:
    return ResolvedConnection(
        id=connection_id,
        connector_id="claude_code",
        shared=False,
        way=way,
        enabled_sub_services=[],
        credential=ConnectionCredential(
            access_token=None if access_token is None else SecretStr(access_token),
            fields={key: SecretStr(value) for key, value in (fields or {}).items()},
        ),
    )


SIGNED_IN = {"claude_code": connection(fields={"anthropic_api_key": "s"})}


async def _unused(*_: Any) -> Any:
    raise AssertionError("no act is the placing's")


class Hold:
    """One hold, and the engine the test plays on its relay."""

    def __init__(
        self, credentials: Mapping[str, SecretStr | ResolvedConnection], entries: Sequence[ConnectionEntry]
    ) -> None:
        self.runtime = FakeSessionRuntime(credentials=credentials, connection_entries=entries)
        self.reported: list[str] = []
        self.delivery = Delivery(
            self.runtime,
            DeliveryActs(
                act=_unused,
                fail=_unused,
                engine_gone=self._report,
                protocol_fault=self._report,
                relay_killed=_unused,
                act_failed=_unused,
            ),
        )

    async def _report(self, _: object, message: str) -> None:
        self.reported.append(message)

    async def opened(self) -> FakeExecHandle:
        attach = AttachFrame(acknowledged=None, turn=None, asks=[], held=[])
        settings = RelaySettings(frame_max_bytes=10_000, exec_output_bytes=50_000, exec_timeout_seconds=60)
        opening = asyncio.create_task(self.delivery.open(attach, settings, home=SESSION_HOME))
        handle = await asyncio.wait_for(self.runtime.sandbox.started.get(), DEADLINE_SECONDS)
        send(handle, HelloFrame(engine_id="life", sdk_version="1", state="idle", unanswered=[]))
        await opening
        assert (await read(handle))["type"] == "attach"
        return handle

    async def placed(self) -> tuple[dict[str, str], dict[str, Any]]:
        """Place with an engine that takes the frame; the files written, and the frame."""
        handle = await self.opened()
        placing = asyncio.create_task(place_credentials(self.runtime, self.delivery))
        frame = await read(handle)
        send(handle, TakenFrame(id=frame.pop("id")))
        await asyncio.wait_for(placing, DEADLINE_SECONDS)
        return self.files(), frame

    def files(self) -> dict[str, str]:
        [call] = self.runtime.sandbox.execs
        with tarfile.open(fileobj=io.BytesIO(call.stdin or b"")) as tar:
            contents = {member.name: tar.extractfile(member) for member in tar}
        return {name: content.read().decode() for name, content in contents.items() if content is not None}


def run(
    credentials: Mapping[str, SecretStr | ResolvedConnection],
    scenario: Callable[[Hold], Coroutine[Any, Any, None]],
    entries: Sequence[ConnectionEntry] = (),
) -> None:
    async def main() -> None:
        hold = Hold(credentials, entries)
        try:
            await scenario(hold)
        finally:
            await hold.delivery.close()

    asyncio.run(main())


def shared(**env_by_connection: str) -> list[ConnectionEntry]:
    """The entries the platform hands: each connection id with the variable the engine reads it as."""
    return [
        ClaudeConnectionEntry(connection_id=connection_id, env=env) for connection_id, env in env_by_connection.items()
    ]


def refusal(credentials: Mapping[str, SecretStr | ResolvedConnection], entries: Sequence[ConnectionEntry] = ()) -> str:
    """The text of a placing that is refused with nothing written and nothing sent."""
    refusals: list[str] = []

    async def scenario(hold: Hold) -> None:
        with pytest.raises(CredentialPlacementError) as raised:
            await place_credentials(hold.runtime, hold.delivery)
        assert hold.runtime.sandbox.execs == []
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
    async def scenario(hold: Hold) -> None:
        placed, frame = await hold.placed()
        assert placed == {
            "ANTHROPIC_FOUNDRY_BASE_URL": "https://a.example",
            "CLAUDE_CODE_USE_FOUNDRY": "1",
            "CLAUDE_CODE_SKIP_FOUNDRY_AUTH": "1",
        }
        assert frame["secret"] == []

    fields = {"anthropic_foundry_base_url": "https://a.example", "anthropic_foundry_api_key": ""}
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
        [call] = hold.runtime.sandbox.execs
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
        placing = asyncio.create_task(place_credentials(hold.runtime, hold.delivery))
        frame = await read(handle)
        assert not placing.done()
        send(handle, TakenFrame(id=frame["id"]))
        await placing
        [call] = hold.runtime.sandbox.execs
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
        await place_credentials(hold.runtime, hold.delivery)
        assert hold.files() == {"ANTHROPIC_API_KEY": "s"}
        assert (await read(await hold.opened()))["type"] == "credentials"

    run(SIGNED_IN, scenario)


def test_an_engine_that_ends_before_it_read_the_files_leaves_them_placed() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        placing = asyncio.create_task(place_credentials(hold.runtime, hold.delivery))
        await read(handle)
        handle.exit(0)
        (await asyncio.wait_for(hold.runtime.sandbox.started.get(), DEADLINE_SECONDS)).exit(REFUSED)
        await asyncio.wait_for(placing, DEADLINE_SECONDS)
        assert isinstance(await hold.delivery.wait_end(), EngineGoneError)

    run(SIGNED_IN, scenario)


def test_relays_that_fail_before_the_files_are_read_raise() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        placing = asyncio.create_task(place_credentials(hold.runtime, hold.delivery))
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
            await place_credentials(hold.runtime, hold.delivery)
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
