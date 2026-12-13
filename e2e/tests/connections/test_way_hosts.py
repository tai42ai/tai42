"""A way's hosts: the install's refusals, and the names a session's create carries in its spec's ``way_hosts``.

* A plugin whose connector way's ``hosts`` template, or whose by-value host's ``field`` or one of its templates,
  names a secret field or a key the way lacks, and one whose item that is no agent kind declares ``hosts``, is
  refused at install: the boot that reads it aborts naming each item's text.
* The sign-in kind's ``form`` way declares a template over a non-secret field, one over a URL-valued field and a
  by-value host over a non-secret field. A session's create carries the names its owner's credential expands to —
  their own connection, else the fall-back setting's value — read off the fake sandbox provider's record of the
  create (its provider ``fields``); an entry over a field the credential holds no value for names nothing, and a
  person with no credential gets none.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from tai42_e2e import StackConfig, StackResources
from tai42_e2e.connections import start_connect
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests import build_minimal_stack, with_laid_plugin
from tai42_e2e.plugin_layer import LaidPlugin, lay_fixture_plugin
from tai42_e2e.session_driving import close, opened, person, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.variants import Variants
from tai42_e2e_fixtures.sandbox_computes import compute_records
from tai42_e2e_fixtures.sandbox_disks import ROOT_SETTING
from tai42_e2e_kinds.names import SIGNIN_CONNECTOR, SIGNIN_FALLBACK_SETTING, SIGNIN_KIND

_FIXTURE_SOURCE = Path(__file__).resolve().parents[2] / "fixtures" / "refused_way_hosts"


def _not_a_field(item: str, connector: str, key: str) -> str:
    return (
        f"plugin item {item}: connector {connector} way keyed hosts name {key}, "
        "which is not a non-secret field of the way"
    )


@pytest.fixture(scope="module")
def laid_plugin(tmp_path_factory: pytest.TempPathFactory) -> LaidPlugin:
    """A plugins directory whose current layer build holds the refused way hosts' plugin, from its built wheel."""
    return lay_fixture_plugin(_FIXTURE_SOURCE, "1.0.0", tmp_path_factory.mktemp("refused-way-hosts"))


@pytest.mark.needs("no-stack", "process", "files", "setting:TAI_PLUGINS_DIR")
async def test_hosts_over_a_secret_field_or_a_key_the_way_lacks_or_on_no_agent_kind_are_refused_at_install(
    fresh_stack: Callable[..., TaiStack], laid_plugin: LaidPlugin
) -> None:
    def builder(res: StackResources, variants: Variants) -> StackConfig:
        base = build_minimal_stack(res, variants)
        return with_laid_plugin(replace(base, name="refused-way-hosts"), res, laid_plugin)

    with pytest.raises(RuntimeError) as aborted:
        fresh_stack(builder)
    text = str(aborted.value)
    assert _not_a_field("e2e-secret-hosts-kind", "e2e_secret_hosts", "token") in text
    assert _not_a_field("e2e-unknown-hosts-kind", "e2e_unknown_hosts", "zone") in text
    assert _not_a_field("e2e-secret-by-value-kind", "e2e_secret_by_value", "token") in text
    assert _not_a_field("e2e-unknown-by-value-kind", "e2e_unknown_by_value", "zone") in text
    assert _not_a_field("e2e-secret-field-kind", "e2e_secret_field", "token") in text
    assert _not_a_field("e2e-unknown-field-kind", "e2e_unknown_field", "zone") in text
    assert (
        "plugin item e2e-tool-hosts: connector e2e_tool_hosts way keyed declares hosts, which only an agent kind's "
        "sign-in connector declares"
    ) in text


@contextmanager
def _settings(stack: TaiStack, values: Mapping[str, str]) -> Iterator[None]:
    """The deployment restarted with ``values`` set, and restarted with them unset after."""
    stack.restart_with_env(values)
    try:
        yield
    finally:
        stack.restart_with_env(dict.fromkeys(values))


def _created_way_hosts(stack: TaiStack, session_id: str) -> list[str]:
    """The ``way_hosts`` the session's create carried, as the fake provider recorded them."""
    (record,) = compute_records(stack.config.env[ROOT_SETTING], session_id)
    hosts = record.fields["way_hosts"]
    assert isinstance(hosts, list)
    return [str(host) for host in hosts]


async def _session_way_hosts(stack: TaiStack, api: ApiClient, agent: str) -> list[str]:
    session_id = await opened(api, agent)
    try:
        return _created_way_hosts(stack, session_id)
    finally:
        await close(api, session_id)


_SESSIONS_NEEDS = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-signin-kind")


@_SESSIONS_NEEDS
@pytest.mark.parametrize(
    ("fields", "names"),
    [
        (
            {"region": "eu", "base_url": "https://gw.signin.e2e.test/v1", "tier": "team"},
            ["api.eu.signin.e2e.test", "gw.signin.e2e.test", "team.signin.e2e.test"],
        ),
        ({"region": "us", "tier": "pro"}, ["api.us.signin.e2e.test", "solo.signin.e2e.test"]),
        ({}, []),
    ],
)
async def test_a_session_s_create_carries_its_owner_s_connection_s_way_hosts_and_another_s_none(
    sessions_stack: TaiStack, uniq: Callable[[str], str], fields: dict[str, str], names: list[str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, kind=SIGNIN_KIND)
    record = await start_connect(api, SIGNIN_CONNECTOR, way="form", fields={"token": "e2e-way-hosts", **fields})
    try:
        assert await _session_way_hosts(sessions_stack, api, agent) == names
        other = person(sessions_stack, uniq)
        other_agent = await template(other, uniq, kind=SIGNIN_KIND)
        assert await _session_way_hosts(sessions_stack, other, other_agent) == []
    finally:
        await api.delete(f"/api/connections/{record['connection_id']}")


@_SESSIONS_NEEDS
@pytest.mark.needs("process:restart", "mutable")
async def test_with_no_connection_the_fall_back_setting_s_value_s_way_hosts_are_carried(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, kind=SIGNIN_KIND)
    value = json.dumps({"way": "form", "fields": {"token": "e2e-fallback", "region": "ap"}})
    with _settings(sessions_stack, {SIGNIN_FALLBACK_SETTING: value}):
        assert await _session_way_hosts(sessions_stack, api, agent) == ["api.ap.signin.e2e.test"]
