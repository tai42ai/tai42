"""Config router: env read, env write + reload, the active config mode, and the
settings-schema surface with per-field current-value overlay."""

from __future__ import annotations

import importlib
import logging
from types import SimpleNamespace

import pytest
from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import SettingsConfigDict
from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_kit.settings import SettingsClassInfo, SettingsFieldInfo, TaiBaseSettings

from tai42_skeleton.app import instance
from tai42_skeleton.config.deployment_env import fleet_deployment_ownership
from tai42_skeleton.operations import config as config_ops
from tai42_skeleton.routers import config as router
from tai42_skeleton.settings.env_secret_marks import env_secret_marks_settings

from .._deployment_env import recapture_deployment_env
from .._fakes.bus import FakeBus, OutageBus
from .._http_requests import http_request, path_params_request
from .._http_responses import response_data, response_error, response_json
from ._env_config_store import EnvConfigStore, EnvReloadAdmin

# These tests call the route handlers below the HTTP edge a request runs under.
pytestmark = pytest.mark.usefixtures("http_edge")


class _AliasedEnvDemoSettings(TaiBaseSettings):
    """Registered at import time — one field read under two env names, so the env route can be
    checked to name a stored alias of a field the deployment sets under its other name."""

    model_config = SettingsConfigDict(env_prefix="READ_ENV_ALIAS_")

    endpoint: str | None = Field(
        default=None, validation_alias=AliasChoices("READ_ENV_ALIAS_ENDPOINT", "READ_ENV_ALIAS_URL")
    )


class _SecretDemoSettings(TaiBaseSettings):
    """Registered at import time — carries a ``SecretStr`` field so the schema
    route can be checked to report the field as secret AND round-trip its real
    value (the wire is unmasked)."""

    demo_secret: SecretStr | None = None


def _field(
    name: str,
    env_var: str,
    *,
    default: object = None,
    type_: str = "string",
    nested_group: str | None = None,
    default_namespace_var: str | None = None,
    own_of: str | None = None,
) -> SettingsFieldInfo:
    return SettingsFieldInfo(
        name=name,
        env_var=env_var,
        type=type_,
        default=default,
        required=False,
        secret=False,
        description=None,
        default_namespace_var=default_namespace_var,
        nested_group=nested_group,
        own_of=own_of,
        accepted_env_vars=[env_var] if env_var else [],
    )


@pytest.fixture(autouse=True)
def _clear_marks_cache():
    # The secret-marks accessor is an ``@settings_cache`` singleton keyed off the
    # process env; clear it around each test so ``TAI_ENV_SECRET_KEYS`` set by
    # one test never bleeds into another.
    env_secret_marks_settings.cache_clear()
    yield
    env_secret_marks_settings.cache_clear()


def _body_req(body: bytes) -> Request:
    return http_request("POST", "/api/config/env", body=body, after_body="disconnect")


@pytest.fixture
def install(monkeypatch):
    def _install(env=None):
        manager = EnvConfigStore(env if env is not None else {})
        admin = EnvReloadAdmin(manager)
        # No worker bus: the reload stays local-only (the fan-out itself is
        # covered by the dedicated propagation test).
        impl = SimpleNamespace(
            config=SimpleNamespace(config_manager=manager),
            admin=admin,
            backends=SimpleNamespace(backend=None),
        )
        monkeypatch.setattr(tai42_app, "_impl", impl)
        bus = FakeBus(origin="serve-x")
        monkeypatch.setattr(instance.app, "_bus", bus)
        return SimpleNamespace(manager=manager, admin=admin, bus=bus)

    return _install


# -- GET /api/config/env -----------------------------------------------------


async def test_read_env(install, monkeypatch):
    env = {"API_KEY": "abc", "DEBUG": "1", "TAI_ENV_SECRET_KEYS": "API_KEY"}
    install(env)
    resp = await router.read_env(path_params_request())
    assert resp.status_code == 200
    assert response_json(resp) == {"data": {"env": env, "secret_keys": ["API_KEY"], "deployment_keys": []}}


async def test_read_env_shows_a_mark_just_written_before_this_worker_reloads(install, monkeypatch):
    # The write landed in the store; this process still runs on what it loaded before it.
    monkeypatch.setenv("TAI_ENV_SECRET_KEYS", "OLD_MARK")
    env_secret_marks_settings.cache_clear()
    install({"API_KEY": "abc", "TAI_ENV_SECRET_KEYS": "OLD_MARK,API_KEY"})
    assert response_data(await router.read_env(path_params_request()))["secret_keys"] == ["API_KEY", "OLD_MARK"]


async def test_read_env_shows_the_marks_the_deployment_sets(install, monkeypatch):
    # The deployment's value wins over a stored copy, which never takes effect.
    monkeypatch.setenv("TAI_ENV_SECRET_KEYS", "API_KEY")
    recapture_deployment_env()
    env_secret_marks_settings.cache_clear()
    install({"API_KEY": "abc", "TAI_ENV_SECRET_KEYS": "STALE"})
    assert response_data(await router.read_env(path_params_request()))["secret_keys"] == ["API_KEY"]


async def test_read_env_names_the_stored_keys_the_deployment_sets(install, monkeypatch):
    # The stored keys a save may not set: a stored copy of a key the deployment sets, and a stored
    # alias of a settings field the deployment sets under another accepted name. A stored key the
    # deployment leaves alone is the store's, and a deployment key with no stored copy is not named.
    install(
        {
            "READ_ENV_DEPLOYED": "stale",
            "READ_ENV_ALIAS_ENDPOINT": "stale",
            "READ_ENV_STORE_ONLY": "v",
        }
    )
    monkeypatch.setenv("READ_ENV_DEPLOYED", "from-deployment")
    monkeypatch.setenv("READ_ENV_ALIAS_URL", "https://deployment.invalid")
    monkeypatch.setenv("READ_ENV_CONTAINER_ONLY", "c")
    monkeypatch.delenv("READ_ENV_STORE_ONLY", raising=False)
    recapture_deployment_env()
    resp = await router.read_env(path_params_request())
    assert resp.status_code == 200
    assert response_data(resp)["deployment_keys"] == ["READ_ENV_ALIAS_ENDPOINT", "READ_ENV_DEPLOYED"]


async def test_read_env_missing_file_yields_empty_env(monkeypatch):
    class _Missing:
        def read_env(self):
            raise FileNotFoundError

    admin = SimpleNamespace(live_manifest={})
    impl = SimpleNamespace(config=SimpleNamespace(config_manager=_Missing()), admin=admin)
    monkeypatch.setattr(tai42_app, "_impl", impl)
    monkeypatch.setattr(instance.app, "_bus", FakeBus(origin="serve-x"))
    monkeypatch.delenv("TAI_ENV_SECRET_KEYS", raising=False)
    resp = await router.read_env(path_params_request())
    assert resp.status_code == 200
    assert response_json(resp) == {"data": {"env": {}, "secret_keys": [], "deployment_keys": []}}


# -- GET /api/config/settings-schema -----------------------------------------


async def test_settings_schema_shape(install, monkeypatch):
    install({})
    info = SettingsClassInfo(
        name="Demo",
        module="mod",
        qualname="mod.Demo",
        env_prefix="",
        env_prefix_owned=False,
        fields=[_field("a", "A_VAR", default="x")],
    )
    monkeypatch.setattr(config_ops, "registered_settings", lambda: [info])
    monkeypatch.delenv("A_VAR", raising=False)
    resp = await router.read_settings_schema(path_params_request())
    assert resp.status_code == 200
    data = response_data(resp)
    assert list(data.keys()) == ["groups"]
    group = data["groups"][0]
    assert group["name"] == "Demo"
    assert group["module"] == "mod"
    assert group["qualname"] == "mod.Demo"
    field = group["fields"][0]
    for key in (
        "name",
        "env_var",
        "type",
        "default",
        "required",
        "secret",
        "description",
        "nested_group",
        "value",
        "value_source",
    ):
        assert key in field
    assert field["value"] == "x"
    assert field["value_source"] == "field_default"


async def test_settings_schema_lists_the_groups_by_name_whatever_order_they_registered_in(install, monkeypatch):
    install({})
    registered = [
        SettingsClassInfo(
            name=qualname.rsplit(".", 1)[1],
            module="mod",
            qualname=qualname,
            env_prefix="",
            env_prefix_owned=False,
            fields=[],
        )
        for qualname in ("mod.Zeta", "mod_b.Same", "mod.alpha", "mod_a.Same", "mod.Beta")
    ]
    monkeypatch.setattr(config_ops, "registered_settings", lambda: registered)
    resp = await router.read_settings_schema(path_params_request())
    assert [group["qualname"] for group in response_data(resp)["groups"]] == [
        "mod.alpha",
        "mod.Beta",
        "mod_a.Same",
        "mod_b.Same",
        "mod.Zeta",
    ]


async def test_settings_schema_reports_the_graceful_shutdown_timeout_as_launcher_set(install):
    importlib.import_module("tai42_skeleton.settings.settings")  # registers AppArgsSettings

    install({})
    resp = await router.read_settings_schema(path_params_request())
    groups = {group["name"]: group for group in response_data(resp)["groups"]}
    fields = {field["name"]: field for field in groups["AppArgsSettings"]["fields"]}
    assert fields["timeout_graceful_shutdown"]["reload_class"] == "excluded"


async def test_settings_schema_names_the_thing_that_may_set_its_own_value(install, monkeypatch):
    install({})
    info = SettingsClassInfo(
        name="Demo",
        module="mod",
        qualname="mod.Demo",
        env_prefix="",
        env_prefix_owned=False,
        fields=[_field("marked", "MARKED_VAR", own_of="widget"), _field("plain", "PLAIN_VAR")],
    )
    monkeypatch.setattr(config_ops, "registered_settings", lambda: [info])
    resp = await router.read_settings_schema(path_params_request())
    fields = {f["name"]: f for f in response_data(resp)["groups"][0]["fields"]}
    assert fields["marked"]["own_of"] == "widget"
    assert fields["plain"]["own_of"] is None


async def test_settings_schema_value_overlay(install, monkeypatch):
    # PROC_WINS is in BOTH the store and the deployment env — the deployment wins.
    install({"STORE_ONLY": "from_store", "PROC_WINS": "store_value"})
    monkeypatch.setenv("PROC_WINS", "proc_value")
    monkeypatch.delenv("STORE_ONLY", raising=False)
    monkeypatch.delenv("DEFAULT_ONLY", raising=False)
    recapture_deployment_env()
    info = SettingsClassInfo(
        name="Demo",
        module="mod",
        qualname="mod.Demo",
        env_prefix="",
        env_prefix_owned=False,
        fields=[
            _field("proc", "PROC_WINS"),
            _field("store", "STORE_ONLY"),
            _field("dflt", "DEFAULT_ONLY", default="the_default"),
            _field("nested", "", type_="object", nested_group="Other"),
        ],
    )
    monkeypatch.setattr(config_ops, "registered_settings", lambda: [info])
    resp = await router.read_settings_schema(path_params_request())
    fields = {f["name"]: f for f in response_data(resp)["groups"][0]["fields"]}
    assert fields["proc"]["value"] == "proc_value"  # the deployment env wins over the store
    assert fields["store"]["value"] == "from_store"  # store-only
    assert fields["dflt"]["value"] == "the_default"  # neither -> default
    assert fields["nested"]["value"] is None  # nested reference: non-editable


async def test_settings_schema_resolves_through_tai_default_namespace(install, monkeypatch):
    # A field whose own var and stored override are absent but which participates
    # in the shared TAI_DEFAULT_* namespace shows the value resolved through that layer
    # (process env, then store) BEFORE the bare field default — the server truth an
    # operator reads.
    install({"STORE_DEFAULT": "from_store_default"})
    monkeypatch.delenv("OWN_VAR", raising=False)
    monkeypatch.delenv("PROC_DEFAULT", raising=False)
    monkeypatch.setenv("TAI_DEFAULT_REDIS_URL", "redis://proc-default")
    info = SettingsClassInfo(
        name="Demo",
        module="mod",
        qualname="mod.Demo",
        env_prefix="",
        env_prefix_owned=False,
        fields=[
            _field("proc_dflt", "OWN_VAR", default="d", default_namespace_var="TAI_DEFAULT_REDIS_URL"),
            _field("store_dflt", "OTHER_VAR", default="d", default_namespace_var="STORE_DEFAULT"),
        ],
    )
    monkeypatch.setattr(config_ops, "registered_settings", lambda: [info])
    resp = await router.read_settings_schema(path_params_request())
    fields = {f["name"]: f for f in response_data(resp)["groups"][0]["fields"]}
    # Own var + stored override absent → resolve through TAI_DEFAULT_* (process wins).
    assert fields["proc_dflt"]["value"] == "redis://proc-default"
    # The default-namespace value can also come from the stored env layer.
    assert fields["store_dflt"]["value"] == "from_store_default"


async def test_settings_schema_empty_exported_var_reports_the_next_layer(install, monkeypatch):
    # The settings layer reads an empty variable as absent, so an empty deployment value
    # leaves the field to the store and reports the value and source of the next layer,
    # as the field actually resolves.
    install({"EMPTY_PROC": "from_store", "EMPTY_DEFAULT_OWN": "", "STORE_EMPTY": ""})
    monkeypatch.setenv("EMPTY_PROC", "")
    monkeypatch.setenv("EMPTY_DEFAULT", "")
    monkeypatch.delenv("STORE_EMPTY", raising=False)
    monkeypatch.delenv("EMPTY_DEFAULT_OWN", raising=False)
    recapture_deployment_env()
    info = SettingsClassInfo(
        name="Demo",
        module="mod",
        qualname="mod.Demo",
        env_prefix="",
        env_prefix_owned=False,
        fields=[
            _field("proc", "EMPTY_PROC", default="d"),
            _field("stored", "STORE_EMPTY", default="d"),
            _field("dflt", "EMPTY_DEFAULT_OWN", default="d", default_namespace_var="EMPTY_DEFAULT"),
        ],
    )
    monkeypatch.setattr(config_ops, "registered_settings", lambda: [info])
    resp = await router.read_settings_schema(path_params_request())
    fields = {f["name"]: f for f in response_data(resp)["groups"][0]["fields"]}
    assert (fields["proc"]["value"], fields["proc"]["value_source"]) == ("from_store", "stored")
    assert (fields["stored"]["value"], fields["stored"]["value_source"]) == ("d", "field_default")
    assert (fields["dflt"]["value"], fields["dflt"]["value_source"]) == ("d", "field_default")


async def test_settings_schema_value_source_marks_provenance(install, monkeypatch):
    # Each field names which layer supplied its resolved value so a UI can badge provenance
    # (a field set by the deployment is locked; "from default" marks a TAI_DEFAULT_* fallback,
    # distinct from an explicit set).
    install({"STORE_ONLY": "from_store", "STORE_DEFAULT": "from_store_default", "PROC_WINS": "stale"})
    monkeypatch.setenv("PROC_WINS", "proc_value")
    monkeypatch.setenv("TAI_DEFAULT_REDIS_URL", "redis://proc-default")
    monkeypatch.delenv("STORE_ONLY", raising=False)
    monkeypatch.delenv("DEFAULT_ONLY", raising=False)
    monkeypatch.delenv("OWN_VAR", raising=False)
    monkeypatch.delenv("OTHER_VAR", raising=False)
    recapture_deployment_env()
    # A stored key applied into the process after the capture stays the store's.
    monkeypatch.setenv("STORE_ONLY", "from_store")
    info = SettingsClassInfo(
        name="Demo",
        module="mod",
        qualname="mod.Demo",
        env_prefix="",
        env_prefix_owned=False,
        fields=[
            _field("proc", "PROC_WINS"),
            _field("store", "STORE_ONLY"),
            _field("proc_dflt", "OWN_VAR", default="d", default_namespace_var="TAI_DEFAULT_REDIS_URL"),
            _field("store_dflt", "OTHER_VAR", default="d", default_namespace_var="STORE_DEFAULT"),
            _field("dflt", "DEFAULT_ONLY", default="the_default"),
            _field("nested", "", type_="object", nested_group="Other"),
        ],
    )
    monkeypatch.setattr(config_ops, "registered_settings", lambda: [info])
    resp = await router.read_settings_schema(path_params_request())
    fields = {f["name"]: f for f in response_data(resp)["groups"][0]["fields"]}
    assert (fields["proc"]["value"], fields["proc"]["value_source"]) == ("proc_value", "deployment")
    assert (fields["store"]["value"], fields["store"]["value_source"]) == ("from_store", "stored")
    # Both TAI_DEFAULT_* fallbacks (process-env and store-side) are one "from default" source.
    assert fields["proc_dflt"]["value_source"] == "default_namespace"
    assert fields["store_dflt"]["value_source"] == "default_namespace"
    assert fields["dflt"]["value_source"] == "field_default"
    assert fields["nested"]["value_source"] is None


async def test_settings_schema_reports_a_field_the_deployment_sets_under_another_name(install, monkeypatch):
    # A field the deployment sets under any accepted name, in any case, is the deployment's:
    # its stored copy is not what the field resolves to.
    install({"ALIAS_PRIMARY": "from_store"})
    monkeypatch.delenv("ALIAS_PRIMARY", raising=False)
    monkeypatch.setenv("alias_secondary", "from_deployment")
    recapture_deployment_env()
    field = _field("aliased", "ALIAS_PRIMARY", default="d")
    field.accepted_env_vars = ["ALIAS_PRIMARY", "ALIAS_SECONDARY"]
    info = SettingsClassInfo(
        name="Demo",
        module="mod",
        qualname="mod.Demo",
        env_prefix="",
        env_prefix_owned=False,
        fields=[field],
    )
    monkeypatch.setattr(config_ops, "registered_settings", lambda: [info])
    resp = await router.read_settings_schema(path_params_request())
    reported = response_data(resp)["groups"][0]["fields"][0]
    assert (reported["value"], reported["value_source"]) == ("from_deployment", "deployment")


async def test_settings_schema_secret_value_unmasked(install, monkeypatch):
    # Drive the REAL registry so the registered secret-bearing class appears.
    install({})
    monkeypatch.setenv("DEMO_SECRET", "supersecret")
    recapture_deployment_env()
    resp = await router.read_settings_schema(path_params_request())
    groups = {g["name"]: g for g in response_data(resp)["groups"]}
    assert "_SecretDemoSettings" in groups
    field = next(f for f in groups["_SecretDemoSettings"]["fields"] if f["name"] == "demo_secret")
    assert field["secret"] is True
    # The wire carries the REAL value — a display-side mask must NOT reach here.
    assert field["value"] == "supersecret"


async def test_settings_schema_missing_env_is_empty_not_500(monkeypatch):
    class _Missing:
        def read_env(self):
            raise FileNotFoundError

    impl = SimpleNamespace(config=SimpleNamespace(config_manager=_Missing()), admin=None)
    monkeypatch.setattr(tai42_app, "_impl", impl)
    monkeypatch.setattr(instance.app, "_bus", FakeBus(origin="serve-x"))
    monkeypatch.delenv("DEFAULT_X", raising=False)
    info = SettingsClassInfo(
        name="Demo",
        module="mod",
        qualname="mod.Demo",
        env_prefix="",
        env_prefix_owned=False,
        fields=[_field("dflt", "DEFAULT_X", default="d")],
    )
    monkeypatch.setattr(config_ops, "registered_settings", lambda: [info])
    resp = await router.read_settings_schema(path_params_request())
    assert resp.status_code == 200  # missing .env -> empty overrides, not a 500
    fields = {f["name"]: f for f in response_data(resp)["groups"][0]["fields"]}
    assert fields["dflt"]["value"] == "d"


async def test_secret_marks_roundtrip_and_group(install, monkeypatch):
    monkeypatch.setenv("TAI_ENV_SECRET_KEYS", "API_KEY, DB_URL ,")
    env_secret_marks_settings.cache_clear()
    assert env_secret_marks_settings().secret_keys == ["API_KEY", "DB_URL"]
    install({})
    resp = await router.read_settings_schema(path_params_request())
    names = [g["name"] for g in response_data(resp)["groups"]]
    assert "EnvSecretMarksSettings" in names


# -- POST /api/config/env ----------------------------------------------------


async def test_write_env_happy(install):
    ctx = install({"OLD": "keep"})
    resp = await router.write_env(_body_req(b'{"env": {"NEW": "val"}}'))
    assert resp.status_code == 200
    assert response_json(resp) == {
        "data": {
            "status": "ok",
            "env_keys": 2,
            "fanout": {"mode": "local-only", "note": "no worker bus configured; only this worker reloaded"},
            "recycle": None,
            "awaiting_respawn": [],
            "roll_deferred": False,
            "roll_deferred_to": None,
            "span_release_error": None,
        }
    }
    assert ctx.manager.written == [{"NEW": "val"}]
    assert ctx.admin.reloads == 1


async def test_write_env_whose_span_fails_to_release_is_a_200_naming_the_store_error(install):
    ctx = install({"OLD": "keep"})
    ctx.manager.fail_exit = OSError("releasing the span failed")
    resp = await router.write_env(_body_req(b'{"env": {"NEW": "val"}}'))
    assert resp.status_code == 200
    data = response_data(resp)
    assert data["span_release_error"] == "the store's write span: OSError: releasing the span failed"
    assert data["fanout"] == {"mode": "local-only", "note": "no worker bus configured; only this worker reloaded"}
    assert ctx.manager.written == [{"NEW": "val"}]
    assert ctx.admin.reloads == 1


async def test_write_env_non_string_value_400(install):
    ctx = install({})
    resp = await router.write_env(_body_req(b'{"env": {"PORT": 8080}}'))
    assert resp.status_code == 400
    assert "strings" in response_error(resp)
    assert ctx.manager.written == []
    assert ctx.admin.reloads == 0


async def test_write_env_not_object_400(install):
    install({})
    resp = await router.write_env(_body_req(b'["a", "b"]'))
    assert resp.status_code == 400


async def test_write_env_bad_json_400(install):
    install({})
    resp = await router.write_env(_body_req(b"nope"))
    assert resp.status_code == 400
    assert "invalid JSON" in response_error(resp)


async def test_write_env_manager_value_error_maps_to_400(install):
    """A value the config manager refuses (``ValueError``) becomes a 400, not an
    uncaught 500."""
    ctx = install({})

    def _raise(config):
        raise ValueError("env value for 'GREETING' cannot be round-tripped")

    ctx.manager.write_env = _raise
    resp = await router.write_env(_body_req(b'{"env": {"GREETING": "val"}}'))
    assert resp.status_code == 400
    assert "cannot be round-tripped" in response_error(resp)
    # The store refuses it at the persist, which follows the build.
    assert ctx.admin.reloads == 1


async def test_write_env_malformed_key_400_names_it(install):
    install({})
    resp = await router.write_env(_body_req(b'{"env": {"MY-KEY": "val"}}'))
    assert resp.status_code == 400
    assert "setting 'MY-KEY': a name must match" in response_error(resp)


_ENV_BODY_SHAPE = 'the env write body is {"env": {name: value}, "secret_keys": [name] | null}'


async def test_write_env_secret_keys_replace_the_stored_marks(install):
    ctx = install({"TAI_ENV_SECRET_KEYS": "OLD_MARK", "API_KEY": "v"})
    resp = await router.write_env(_body_req(b'{"env": {"NEW": "x"}, "secret_keys": ["API_KEY", "NEW"]}'))
    assert resp.status_code == 200
    # One write carrying the env and the whole replaced marks set.
    assert ctx.manager.written == [{"NEW": "x", "TAI_ENV_SECRET_KEYS": "API_KEY,NEW"}]


async def test_write_env_without_secret_keys_leaves_the_marks(install):
    ctx = install({"TAI_ENV_SECRET_KEYS": "OLD_MARK"})
    for body in (b'{"env": {"NEW": "x"}}', b'{"env": {"NEW": "x"}, "secret_keys": null}'):
        resp = await router.write_env(_body_req(body))
        assert resp.status_code == 200
    assert ctx.manager.written == [{"NEW": "x"}, {"NEW": "x"}]


async def test_write_env_empty_secret_keys_deletes_the_marks(install):
    ctx = install({"TAI_ENV_SECRET_KEYS": "OLD_MARK"})
    resp = await router.write_env(_body_req(b'{"env": {}, "secret_keys": []}'))
    assert resp.status_code == 200
    assert ctx.manager.written == [{"TAI_ENV_SECRET_KEYS": ""}]


async def test_write_env_raw_marks_key_in_env_400(install):
    ctx = install({})
    resp = await router.write_env(_body_req(b'{"env": {"TAI_ENV_SECRET_KEYS": "A"}}'))
    assert resp.status_code == 400
    assert response_error(resp) == "set secret marks through the 'secret_keys' field, not as an env key"
    assert ctx.manager.written == []


@pytest.mark.parametrize("body", [b'{"FOO": "x"}', b"{}", b'{"env": {}, "extra": 1}', b'{"env": "x"}'])
async def test_write_env_body_shape_400(install, body):
    ctx = install({})
    resp = await router.write_env(_body_req(body))
    assert resp.status_code == 400
    assert response_error(resp) == _ENV_BODY_SHAPE
    assert ctx.manager.written == []


async def test_write_env_bad_mark_400(install):
    ctx = install({})
    resp = await router.write_env(_body_req(b'{"env": {}, "secret_keys": ["OK", "BAD KEY"]}'))
    assert resp.status_code == 400
    assert response_error(resp) == "secret_keys entry 'BAD KEY' is not a valid env key"
    assert ctx.manager.written == []


@pytest.mark.parametrize("marks", [b'"A"', b"[1]"])
async def test_write_env_secret_keys_not_a_list_of_strings_400(install, marks):
    install({})
    resp = await router.write_env(_body_req(b'{"env": {}, "secret_keys": ' + marks + b"}"))
    assert resp.status_code == 400
    assert "secret_keys" in response_error(resp)


async def test_write_env_unknown_owned_setting_400(install):
    ctx = install({})
    resp = await router.write_env(_body_req(b'{"env": {"INTERACTIONS_TYPO": "x"}}'))
    assert resp.status_code == 400
    assert "INTERACTIONS_TYPO (prefix INTERACTIONS_)" in response_error(resp)
    assert ctx.manager.written == []


async def test_write_env_a_value_its_setting_refuses_400(install):
    ctx = install({})
    resp = await router.write_env(_body_req(b'{"env": {"ACCESS_CONTROL_CACHE_SIZE": "x"}}'))
    assert resp.status_code == 400
    assert response_error(resp) == (
        "ACCESS_CONTROL_CACHE_SIZE: Input should be a valid integer, unable to parse string as an integer"
    )
    assert ctx.manager.written == []
    assert ctx.admin.reloads == 0


# -- GET /api/config/mode ----------------------------------------------------


async def test_read_mode(install, monkeypatch):
    install({})
    monkeypatch.setattr(config_ops, "config_mode", lambda: "external")
    resp = await router.read_mode(path_params_request())
    assert resp.status_code == 200
    assert response_json(resp) == {"data": {"config_mode": "external"}}


# -- a key only a sibling worker's deployment sets ------------------------------


async def test_settings_schema_reports_a_field_only_a_sibling_sets_as_deployment(install, monkeypatch):
    # The fleet's names count: a field another worker's deployment sets is locked here too,
    # and its value is this worker's own resolution (the stored copy is never applied).
    install({"SIBLING_ONLY_FIELD": "stored-copy"})
    sibling = FakeBus(origin="serve-x", remotes=["backend-1"])
    sibling.rows[1].deployment_keys = ["SIBLING_ONLY_FIELD"]
    monkeypatch.setattr(instance.app, "_bus", sibling)
    monkeypatch.delenv("SIBLING_ONLY_FIELD", raising=False)
    info = SettingsClassInfo(
        name="Demo",
        module="mod",
        qualname="mod.Demo",
        env_prefix="",
        env_prefix_owned=False,
        fields=[_field("sibling", "SIBLING_ONLY_FIELD", default="the_default")],
    )
    monkeypatch.setattr(config_ops, "registered_settings", lambda: [info])

    resp = await router.read_settings_schema(path_params_request())

    field = response_data(resp)["groups"][0]["fields"][0]
    assert field["value_source"] == "deployment"
    assert field["value"] == "the_default"


async def test_read_env_names_a_stored_key_only_a_sibling_sets(install, monkeypatch):
    install({"SIBLING_ONLY_KEY": "stored-copy", "OTHER": "1"})
    sibling = FakeBus(origin="serve-x", remotes=["backend-1"])
    sibling.rows[1].deployment_keys = ["SIBLING_ONLY_KEY"]
    monkeypatch.setattr(instance.app, "_bus", sibling)

    resp = await router.read_env(path_params_request())

    assert response_data(resp)["deployment_keys"] == ["SIBLING_ONLY_KEY"]


# -- the bus cannot answer ------------------------------------------------------


async def _sibling_read_then_outage(monkeypatch, key):
    bus = OutageBus(origin="serve-x", remotes=["backend-1"])
    bus.rows[1].deployment_keys = [key]
    await fleet_deployment_ownership(bus)
    bus.down = True
    monkeypatch.setattr(instance.app, "_bus", bus)


async def test_read_env_during_an_outage_names_the_keys_last_read(install, monkeypatch, caplog):
    install({"SIBLING_ONLY_KEY": "stored-copy", "OTHER": "1"})
    await _sibling_read_then_outage(monkeypatch, "SIBLING_ONLY_KEY")

    with caplog.at_level(logging.WARNING):
        resp = await router.read_env(path_params_request())

    assert response_data(resp)["deployment_keys"] == ["SIBLING_ONLY_KEY"]
    assert any("'read_env'" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


async def test_settings_schema_during_an_outage_locks_a_field_last_read_as_the_deployment_s(
    install, monkeypatch, caplog
):
    install({"SIBLING_ONLY_FIELD": "stored-copy"})
    await _sibling_read_then_outage(monkeypatch, "SIBLING_ONLY_FIELD")
    monkeypatch.delenv("SIBLING_ONLY_FIELD", raising=False)
    info = SettingsClassInfo(
        name="Demo",
        module="mod",
        qualname="mod.Demo",
        env_prefix="",
        env_prefix_owned=False,
        fields=[_field("sibling", "SIBLING_ONLY_FIELD", default="the_default")],
    )
    monkeypatch.setattr(config_ops, "registered_settings", lambda: [info])

    with caplog.at_level(logging.WARNING):
        resp = await router.read_settings_schema(path_params_request())

    field = response_data(resp)["groups"][0]["fields"][0]
    assert field["value_source"] == "deployment"
    assert any("'read_settings_schema'" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
