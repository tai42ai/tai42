"""Manifest router: get-manifest, mcp-config write, mcp-status, mcp reload."""

from __future__ import annotations

import json
from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tests.config.fake_pipeline import run_store_steps

import tai42_skeleton.routers.manifest as router
from tai42_skeleton.app import instance
from tai42_skeleton.operations import operation
from tai42_skeleton.operations.registry import operation_registry

from .._deployment_env import recapture_deployment_env
from .._fakes.bus import FakeBus
from .._fakes.mcp_listing import no_mcp_listing
from .._fakes.write_span import ExclusiveWriteStore
from .._http_requests import raw_json_request
from .._http_responses import response_data, response_error
from ._json_body_stand_in import json_body_stand_in

# These tests call the route handlers below the HTTP edge a request runs under.
pytestmark = pytest.mark.usefixtures("http_edge")


class _FakeConfigManager(ExclusiveWriteStore):
    """The transactional config-manager seams the ConfigService pipeline drives.

    ``mutate_manifest`` runs the mutator on a copy and persists it only if the mutator
    returns without raising (a rejected mutation leaves the store untouched);
    ``replace_manifest`` swaps the whole document. ``written`` records the last
    persisted document (``None`` until a persist lands)."""

    def __init__(self, manifest, env=None):
        super().__init__()
        self._manifest = manifest
        self._env = dict(env or {})
        self.written = None

    def read_manifest(self):
        return deepcopy(self._manifest)

    def read_manifest_preserved(self):
        return deepcopy(self._manifest)

    def read_defaults_manifest_preserved(self):
        return {}

    def read_env(self):
        return dict(self._env)

    def write_env(self, config):
        # Merge (like the file provider), dropping empties.
        self._env = {k: v for k, v in {**self._env, **config}.items() if v not in (None, "")}

    def replace_env(self, config):
        self._env = {k: v for k, v in config.items() if v not in (None, "")}

    def mutate_manifest(self, mutator):
        document = deepcopy(self._manifest)
        mutator(document)  # a raise here propagates before any persist
        self._manifest = document
        self.written = document
        return document

    def replace_manifest(self, document):
        self._manifest = deepcopy(document)
        self.written = deepcopy(document)
        return deepcopy(document)


@pytest.fixture
def fake(monkeypatch):
    live = {"mcp": [{"title": "gh", "config": {"url": "https://x"}}], "user_tools": ["b", "a"]}
    cm = _FakeConfigManager({"mcp": [], "tools": []})

    async def reload_from(
        _env: Any, _read_manifest: Any, *, ownership: Any, persist: Any, settled: Any
    ) -> dict[str, Any]:
        await run_store_steps(persist, settled)
        return {"status": "ok", "env_keys": 3, "awaiting_respawn": []}

    async def reload_mcp(title: str) -> dict[str, Any]:
        return {"title": title, "status": "ok", "tools": ["t1"]}

    admin = SimpleNamespace(
        live_manifest=live,
        live_mcp_status=lambda: {"bound": {"gh": ["t1"]}, "failed": [], "skipped": {}, "health": {}},
        reload_from=reload_from,
        served_mcp_names=no_mcp_listing,
        reload_mcp=reload_mcp,
    )
    # No worker bus: reloads stay local-only (fan-out has its own test). Patch the
    # contract handle's impl so the router body and the fanout helper both resolve
    # ``tai42_app`` to this fake.
    fake_app = SimpleNamespace(
        admin=admin,
        config=SimpleNamespace(config_manager=cm),
        backends=SimpleNamespace(backend=None),
    )
    monkeypatch.setattr(tai42_app, "_impl", fake_app)
    bus = FakeBus(origin="serve-x")
    monkeypatch.setattr(instance.app, "_bus", bus)
    return SimpleNamespace(app=fake_app, cm=cm, live=live, bus=bus)


async def test_get_manifest_serves_preserved_markers_not_resolved_secrets(fake):
    # RETIGHTEN: GET /api/manifest now serves the PRESERVED persisted manifest (markers
    # intact), NOT the resolved live_manifest — a secret leaf is its `!ENV ${KEY}` marker,
    # never the plaintext value. The fake live_manifest carries a resolved secret; the
    # preserved store carries the marker. The response must reflect the store, not the live view.
    fake.cm._manifest = {
        "mcp": [{"title": "gh", "config": {"url": "https://x", "headers": {"Authorization": "!ENV ${GITHUB_TOKEN}"}}}],
        "user_tools": ["b", "a"],
    }
    fake.live["mcp"] = [{"title": "gh", "config": {"headers": {"Authorization": "super-secret-plaintext"}}}]
    resp = await router.get_manifest(json_body_stand_in())
    body = response_data(resp)
    assert body["mcp"][0]["config"]["headers"]["Authorization"] == "!ENV ${GITHUB_TOKEN}"  # marker, no leak
    assert "super-secret-plaintext" not in json.dumps(body)
    assert body["user_tools"] == ["a", "b"]  # sorted


_MARKER_COMBO = [{"name": "labelled", "config": {"label": "!ENV ${EXT_TOKEN}"}}]


def _store_with_extension_marker(fake) -> None:
    """A preserved store whose tool combo holds an ``!ENV`` marker; the live view holds its resolved value."""
    fake.cm._manifest = {
        "extensions_modules": ["pkg.ext"],
        "tools": [{"title": "a", "module": "m", "extensions": {"echo": [_MARKER_COMBO]}}],
        "mcp": [],
        "user_tools": [],
    }
    fake.live["tools"] = [
        {
            "title": "a",
            "module": "m",
            "extensions": {"echo": [[{"name": "labelled", "config": {"label": "plain-val"}}]]},
        }
    ]


_EXPECTED_SETTINGS = {
    "extensions_modules": ["pkg.ext"],
    "backend_module": None,
    "tools": [{"title": "a", "extensions": {"echo": [_MARKER_COMBO]}}],
    "mcp": [],
    "api_tools": {},
}


@pytest.mark.parametrize("door", ["get_manifest", "get_manifest_preserved"])
async def test_manifest_read_doors_serve_extension_settings_with_markers(fake, door):
    _store_with_extension_marker(fake)

    resp = await getattr(router, door)(json_body_stand_in())
    body = response_data(resp)

    assert body["extension_settings"] == _EXPECTED_SETTINGS
    assert "plain-val" not in json.dumps(body)


async def test_get_manifest_preserved_route(fake):
    # The explicit /api/manifest/preserved door serves the same preserved {mcp, user_tools}
    # view with markers intact — the source an MCP config editor reads.
    fake.cm._manifest = {
        "mcp": [{"title": "gh", "config": {"url": "https://x", "headers": {"Authorization": "!ENV ${GITHUB_TOKEN}"}}}],
        "user_tools": ["search"],
    }
    resp = await router.get_manifest_preserved(json_body_stand_in())
    body = response_data(resp)
    assert body["mcp"][0]["config"]["headers"]["Authorization"] == "!ENV ${GITHUB_TOKEN}"
    assert body["user_tools"] == ["search"]


async def test_secret_env_writes_marker_and_marked_secret_env_key_not_leaked(fake):
    # The combined door writes the secret VALUE to the env store (marked secret), writes an
    # `!ENV ${KEY}` MARKER at the pointer, and returns reloadConfigResult — the generated key
    # is NEVER in the response, and the two writes stay consistent.
    fake.cm._manifest = {"mcp": [{"title": "gh", "config": {"url": "https://x", "headers": {}}}]}
    resp = await router.set_mcp_secret_env(
        json_body_stand_in(
            {
                "value": "a-pasted-secret",
                "key_hint": "GITHUB_TOKEN",
                "manifest_pointer": "mcp/0/config/headers/Authorization",
            }
        )
    )
    assert resp.status_code == 200
    body = response_data(resp)
    # reloadConfigResult shape (NOT profileApplyResponse): status + env_keys + fanout.
    assert body["status"] == "ok"
    assert "fanout" in body
    # The manifest carries the marker (no plaintext secret baked in).
    assert fake.cm._manifest["mcp"][0]["config"]["headers"]["Authorization"] == "!ENV ${GITHUB_TOKEN}"
    # The env store holds the secret value, marked secret via TAI_ENV_SECRET_KEYS.
    assert fake.cm._env["GITHUB_TOKEN"] == "a-pasted-secret"
    assert "GITHUB_TOKEN" in fake.cm._env["TAI_ENV_SECRET_KEYS"].split(",")
    # Neither the generated key NAME nor the secret VALUE ever rides the response.
    serialized = json.dumps(body)
    assert "GITHUB_TOKEN" not in serialized
    assert "a-pasted-secret" not in serialized


async def test_secret_env_non_mcp_head_is_400(fake):
    fake.cm._manifest = {"mcp": [{"title": "gh", "config": {"url": "https://x", "headers": {}}}]}
    resp = await router.set_mcp_secret_env(
        json_body_stand_in({"value": "s", "key_hint": "K", "manifest_pointer": "tools/0/env/API_KEY"})
    )
    assert resp.status_code == 400
    assert "mcp" in response_error(resp)
    # Neither store was touched by a rejected pointer.
    assert fake.cm._env == {}


async def test_secret_env_out_of_range_pointer_is_400_and_writes_nothing(fake):
    # A pointer whose list index is out of range fails at candidate validation (before any
    # write), so it is a loud 400 and neither store is touched.
    fake.cm._manifest = {"mcp": []}
    resp = await router.set_mcp_secret_env(
        json_body_stand_in({"value": "s", "key_hint": "K", "manifest_pointer": "mcp/0/config/headers/Authorization"})
    )
    assert resp.status_code == 400
    assert fake.cm._env == {}
    assert fake.cm.written is None


async def test_secret_env_dangling_marker_elsewhere_is_400_naming_var(fake, monkeypatch):
    # The shared boundary validator fires on the secret-env door too: a manifest carrying a
    # pre-existing `!ENV ${VAR}` marker with no env var behind it is a loud 400 naming the var,
    # and nothing is written (the refusal is at candidate validation, before any store write).
    monkeypatch.delenv("PREEXISTING_MISSING", raising=False)
    fake.cm._manifest = {
        "mcp": [
            {
                "title": "gh",
                "config": {"url": "https://x", "headers": {"X-Other": "!ENV ${PREEXISTING_MISSING}"}},
            }
        ]
    }
    resp = await router.set_mcp_secret_env(
        json_body_stand_in(
            {
                "value": "s",
                "key_hint": "GITHUB_TOKEN",
                "manifest_pointer": "mcp/0/config/headers/Authorization",
            }
        )
    )
    assert resp.status_code == 400
    assert "PREEXISTING_MISSING" in response_error(resp)
    assert fake.cm._env == {}


async def test_secret_env_explicit_key_collision_different_value_is_400(fake):
    # an EXPLICIT `key` colliding with an existing stored key holding a DIFFERENT value is
    # refused with a loud 400 naming the key — never a silent overwrite of a live secret.
    fake.cm._env = {"GITHUB_TOKEN": "the-live-secret"}
    fake.cm._manifest = {"mcp": [{"title": "gh", "config": {"url": "https://x", "headers": {}}}]}
    resp = await router.set_mcp_secret_env(
        json_body_stand_in(
            {
                "value": "a-DIFFERENT-secret",
                "key": "GITHUB_TOKEN",
                "manifest_pointer": "mcp/0/config/headers/Authorization",
            }
        )
    )
    assert resp.status_code == 400
    assert "GITHUB_TOKEN" in response_error(resp)
    # Nothing written: the live secret is untouched and the manifest carries no marker.
    assert fake.cm._env == {"GITHUB_TOKEN": "the-live-secret"}
    assert fake.cm._manifest["mcp"][0]["config"]["headers"] == {}


async def test_secret_env_explicit_key_same_value_is_idempotent(fake):
    # An explicit key matching an existing stored VALUE is not a collision (idempotent re-send):
    # the op writes the marker and marks the key, the stored value unchanged.
    fake.cm._env = {"GITHUB_TOKEN": "same-secret"}
    fake.cm._manifest = {"mcp": [{"title": "gh", "config": {"url": "https://x", "headers": {}}}]}
    resp = await router.set_mcp_secret_env(
        json_body_stand_in(
            {
                "value": "same-secret",
                "key": "GITHUB_TOKEN",
                "manifest_pointer": "mcp/0/config/headers/Authorization",
            }
        )
    )
    assert resp.status_code == 200
    assert fake.cm._manifest["mcp"][0]["config"]["headers"]["Authorization"] == "!ENV ${GITHUB_TOKEN}"
    assert fake.cm._env["GITHUB_TOKEN"] == "same-secret"
    assert "GITHUB_TOKEN" in fake.cm._env["TAI_ENV_SECRET_KEYS"].split(",")


async def test_secret_env_explicit_invalid_key_is_400(fake):
    # An explicit key outside the shell-identifier charset is a loud 400 before any write.
    fake.cm._manifest = {"mcp": [{"title": "gh", "config": {"url": "https://x", "headers": {}}}]}
    resp = await router.set_mcp_secret_env(
        json_body_stand_in({"value": "s", "key": "bad-key!", "manifest_pointer": "mcp/0/config/headers/Authorization"})
    )
    assert resp.status_code == 400
    assert fake.cm._env == {}


async def test_secret_env_requires_exactly_one_of_key_or_hint(fake):
    fake.cm._manifest = {"mcp": [{"title": "gh", "config": {"url": "https://x", "headers": {}}}]}
    # Neither key nor key_hint → 400.
    neither = await router.set_mcp_secret_env(
        json_body_stand_in({"value": "s", "manifest_pointer": "mcp/0/config/headers/Authorization"})
    )
    assert neither.status_code == 400
    # Both key and key_hint → 400.
    both = await router.set_mcp_secret_env(
        json_body_stand_in(
            {
                "value": "s",
                "key": "K",
                "key_hint": "H",
                "manifest_pointer": "mcp/0/config/headers/Authorization",
            }
        )
    )
    assert both.status_code == 400
    assert fake.cm._env == {}


async def test_secret_env_generated_key_never_shadows_registered_env_var(fake):
    # shadow-avoidance: even with the stored env FREE of the candidate, a generated key that
    # would match a REGISTERED settings env_var is skipped — the generator mints a fresh,
    # non-shadowing key the env write accepts. Uses a REAL registered, non-X-band var as the
    # target so the op must consult the names that set a field (the X band alone would not carry it).
    from tai42_kit.settings import registered_settings, unknown_owned_env_keys

    from tai42_skeleton.config.boundary import EnvKeyClasses

    classes = EnvKeyClasses()
    target = sorted(
        field.env_var
        for info in registered_settings()
        for field in info.fields
        if field.env_var and not classes.x_band(field.env_var)
    )[0]
    fake.cm._env = {}  # the stored env does NOT hold the target — only the registry does
    fake.cm._manifest = {"mcp": [{"title": "gh", "config": {"url": "https://x", "headers": {}}}]}
    resp = await router.set_mcp_secret_env(
        json_body_stand_in(
            {
                "value": "fresh-secret",
                "key_hint": target,  # base derives to exactly the registered var
                "manifest_pointer": "mcp/0/config/headers/Authorization",
            }
        )
    )
    assert resp.status_code == 200
    assert target not in fake.cm._env  # the registered var is NOT shadowed
    minted = next(key for key, value in fake.cm._env.items() if value == "fresh-secret")
    assert not classes.sets_a_field(minted)  # a fresh, non-shadowing key was minted
    assert unknown_owned_env_keys([minted]) == []  # and the owned-prefix audit accepts it
    assert fake.cm._manifest["mcp"][0]["config"]["headers"]["Authorization"] == f"!ENV ${{{minted}}}"


async def test_secret_env_generated_key_suffixes_a_registered_name_outside_owned_prefixes(fake):
    from tai42_kit.settings import owned_env_prefixes, registered_settings

    from tai42_skeleton.config.boundary import EnvKeyClasses

    classes = EnvKeyClasses()
    owned = tuple(owned_env_prefixes())
    target = sorted(
        field.env_var
        for info in registered_settings()
        for field in info.fields
        if field.env_var and not classes.x_band(field.env_var) and not field.env_var.startswith(owned)
    )[0]
    fake.cm._env = {}
    fake.cm._manifest = {"mcp": [{"title": "gh", "config": {"url": "https://x", "headers": {}}}]}
    resp = await router.set_mcp_secret_env(
        json_body_stand_in(
            {"value": "fresh-secret", "key_hint": target, "manifest_pointer": "mcp/0/config/headers/Authorization"}
        )
    )
    assert resp.status_code == 200
    assert fake.cm._env[f"{target}_2"] == "fresh-secret"


@pytest.mark.parametrize(
    ("stored", "hint", "minted"),
    [
        ({}, "CHANNELS_TOKEN", "SECRET_CHANNELS_TOKEN"),
        ({}, "interactions api key", "SECRET_INTERACTIONS_API_KEY"),
        ({}, "ACCESS_CONTROL_ENABLE", "SECRET_ACCESS_CONTROL_ENABLE"),
        ({"SECRET_CHANNELS_TOKEN": "other"}, "CHANNELS_TOKEN", "SECRET_CHANNELS_TOKEN_2"),
    ],
    ids=["owned-prefix-hint", "owned-prefix-words", "registered-owned-name", "rooted-name-taken"],
)
async def test_secret_env_generated_key_never_lands_under_an_owned_prefix(fake, stored, hint, minted):
    # A name under an owned prefix that no settings group accepts is refused by every env
    # write, so the generator roots such a hint under ``SECRET_`` and the write succeeds.
    fake.cm._env = dict(stored)
    fake.cm._manifest = {"mcp": [{"title": "gh", "config": {"url": "https://x", "headers": {}}}]}
    resp = await router.set_mcp_secret_env(
        json_body_stand_in(
            {"value": "fresh-secret", "key_hint": hint, "manifest_pointer": "mcp/0/config/headers/Authorization"}
        )
    )
    assert resp.status_code == 200, resp.body
    assert fake.cm._env[minted] == "fresh-secret"
    assert fake.cm._manifest["mcp"][0]["config"]["headers"]["Authorization"] == f"!ENV ${{{minted}}}"


@pytest.mark.parametrize("deployed_on", ["this-worker", "another-worker"])
async def test_secret_env_generated_key_passes_a_name_the_deployment_sets(fake, monkeypatch, deployed_on):
    if deployed_on == "this-worker":
        monkeypatch.setenv("RELAY_TOKEN", "from-deployment")
        recapture_deployment_env()
    else:
        bus = FakeBus(origin="serve-x", remotes=["serve-y"])
        bus.rows[1].deployment_keys = ["RELAY_TOKEN"]
        monkeypatch.setattr(instance.app, "_bus", bus)
    fake.cm._manifest = {"mcp": [{"title": "gh", "config": {"url": "https://x", "headers": {}}}]}
    resp = await router.set_mcp_secret_env(
        json_body_stand_in(
            {
                "value": "fresh-secret",
                "key_hint": "relay token",
                "manifest_pointer": "mcp/0/config/headers/Authorization",
            }
        )
    )
    assert resp.status_code == 200, resp.body
    assert fake.cm._env["RELAY_TOKEN_2"] == "fresh-secret"
    assert "RELAY_TOKEN" not in fake.cm._env
    assert fake.cm._manifest["mcp"][0]["config"]["headers"]["Authorization"] == "!ENV ${RELAY_TOKEN_2}"


async def test_secret_env_generated_key_refuses_when_its_root_is_owned(fake):
    # With ``SECRET_`` itself owned no generated name can be written: a loud 400 asks for an
    # explicit key instead of minting a name the env write refuses.
    from typing import ClassVar

    from pydantic_settings import SettingsConfigDict
    from tai42_kit.settings import TaiBaseSettings
    from tai42_kit.settings import registry as settings_registry

    with settings_registry.registrations_kept():

        class _SecretRootSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="SECRET_")
            env_prefix_owned: ClassVar[bool] = True

            knob: int = 1

        fake.cm._env = {}
        fake.cm._manifest = {"mcp": [{"title": "gh", "config": {"url": "https://x", "headers": {}}}]}
        resp = await router.set_mcp_secret_env(
            json_body_stand_in(
                {"value": "s", "key_hint": "CHANNELS_TOKEN", "manifest_pointer": "mcp/0/config/headers/Authorization"}
            )
        )
    assert resp.status_code == 400
    assert "explicit 'key'" in response_error(resp)
    assert fake.cm._env == {}


async def test_secret_env_marks_appended_not_clobbered_reads_stored_env(fake):
    # The op APPENDS the new key to the marks read from the STORED env (never the settings
    # cache), so a pre-existing stored mark survives and the new key joins it.
    fake.cm._env = {"DB_SECRET": "v", "TAI_ENV_SECRET_KEYS": "DB_SECRET"}
    fake.cm._manifest = {"mcp": [{"title": "gh", "config": {"url": "https://x", "headers": {}}}]}
    resp = await router.set_mcp_secret_env(
        json_body_stand_in(
            {
                "value": "new-secret",
                "key_hint": "API_TOKEN",
                "manifest_pointer": "mcp/0/config/headers/Authorization",
            }
        )
    )
    assert resp.status_code == 200
    marks = fake.cm._env["TAI_ENV_SECRET_KEYS"].split(",")
    assert "DB_SECRET" in marks  # the pre-existing stored mark is NOT clobbered
    assert "API_TOKEN" in marks  # the new key is appended


async def test_mcp_config_schema_shape():
    # No app impl needed: the handler only calls a pydantic classmethod.
    resp = await router.get_mcp_config_schema(json_body_stand_in())
    data = response_data(resp)
    assert isinstance(data, dict)
    # A JSON-Schema object for a model with a nested ``config`` sub-model.
    assert "properties" in data or "$ref" in data or "$defs" in data


async def test_mcp_config_schema_round_trip():
    from tai42_skeleton.manifest import Manifest

    # An entry shaped per the served schema's required fields (``title`` + a
    # ``config`` MCPConfig with exactly one transport) must pass full manifest
    # validation.
    entry = {"title": "x", "config": {"type": "http", "url": "https://example.com/mcp"}}
    manifest = Manifest.model_validate({"mcp": [entry], "tools": [{"title": "t", "module": "m"}]})
    assert manifest.mcp[0].title == "x"
    assert manifest.mcp[0].config.url == "https://example.com/mcp"


async def test_mcp_status(fake):
    resp = await router.get_mcp_status(json_body_stand_in())
    assert response_data(resp)["bound"] == {"gh": ["t1"]}


async def test_mcp_reload_known(fake):
    resp = await router.reload_mcp(json_body_stand_in(title="gh"))
    data = response_data(resp)
    # The response is the per-origin fleet report; this worker's re-probe result
    # rides its self-entry payload.
    assert data["op"] == "reload_mcp"
    assert data["results"][0]["payload"]["status"] == "ok"


async def test_mcp_reload_unknown_404(fake):
    resp = await router.reload_mcp(json_body_stand_in(title="nope"))
    assert resp.status_code == 404


async def test_mcp_config_missing_key_400(fake):
    resp = await router.set_mcp_config(json_body_stand_in({}))
    assert resp.status_code == 400


async def test_mcp_config_dangling_marker_is_400_naming_var(fake, monkeypatch):
    # The shared boundary validator fires on the EXISTING POST /api/mcp-config too: an mcp
    # entry that introduces an `!ENV ${VAR}` marker with no env var behind it is a loud 400
    # naming the var (it would otherwise silently resolve to "N/A").
    monkeypatch.delenv("MISSING_DANGLER", raising=False)
    resp = await router.set_mcp_config(
        json_body_stand_in(
            {
                "mcp": [
                    {
                        "title": "gh",
                        "config": {"url": "https://x", "headers": {"Authorization": "!ENV ${MISSING_DANGLER}"}},
                    }
                ]
            }
        )
    )
    assert resp.status_code == 400
    assert "MISSING_DANGLER" in response_error(resp)
    assert fake.cm.written is None


async def test_mcp_config_invalid_400(fake):
    # A non-list mcp fails Manifest validation loudly.
    resp = await router.set_mcp_config(json_body_stand_in({"mcp": "not-a-list"}))
    assert resp.status_code == 400
    assert fake.cm.written is None


async def test_mcp_config_valid_persists_and_reloads(fake):
    resp = await router.set_mcp_config(json_body_stand_in({"mcp": []}))
    assert resp.status_code == 200
    assert response_data(resp) == {
        "status": "ok",
        "env_keys": 3,
        "fanout": {"mode": "local-only", "note": "no worker bus configured; only this worker reloaded"},
        "recycle": None,
        "awaiting_respawn": [],
        "roll_deferred": False,
        "roll_deferred_to": None,
        "span_release_error": None,
    }
    assert fake.cm.written is not None
    assert fake.cm.written["mcp"] == []


# -- per-entry add/remove (mcp / tools / agents) + api_tools lists -----------


def _mcp_entry(title, url="https://x/mcp"):
    return {"title": title, "config": {"type": "http", "url": url}}


async def test_add_mcp_entries_route_persists(fake):
    resp = await router.add_mcp_entries(json_body_stand_in({"entries": [_mcp_entry("new")]}))
    assert resp.status_code == 200
    assert [e["title"] for e in fake.cm.written["mcp"]] == ["new"]


async def test_add_mcp_entries_route_missing_entries_400(fake):
    resp = await router.add_mcp_entries(json_body_stand_in({}))
    assert resp.status_code == 400
    assert "entries" in response_error(resp)
    assert fake.cm.written is None


async def test_add_mcp_entries_route_non_bool_replace_400(fake):
    resp = await router.add_mcp_entries(json_body_stand_in({"entries": [_mcp_entry("n")], "replace": "yes"}))
    assert resp.status_code == 400
    assert "replace" in response_error(resp)
    assert fake.cm.written is None


async def test_add_mcp_entries_route_malformed_entry_pipeline_400(fake):
    # A titled but structurally invalid entry (no ``config``) is refused by the manifest
    # pipeline — a loud 400 with nothing persisted.
    resp = await router.add_mcp_entries(json_body_stand_in({"entries": [{"title": "x"}]}))
    assert resp.status_code == 400
    assert fake.cm.written is None


async def test_remove_mcp_entry_route_removes(fake):
    fake.cm._manifest = {"mcp": [_mcp_entry("gone")], "tools": []}
    resp = await router.remove_mcp_entry(json_body_stand_in(title="gone"))
    assert resp.status_code == 200
    assert fake.cm.written["mcp"] == []


async def test_remove_mcp_entry_route_unknown_404(fake):
    resp = await router.remove_mcp_entry(json_body_stand_in(title="ghost"))
    assert resp.status_code == 404
    assert "ghost" in response_error(resp)
    assert fake.cm.written is None


async def test_add_tools_entries_route_persists(fake):
    resp = await router.add_tools_entries(json_body_stand_in({"entries": [{"title": "t", "module": "pkg.mod"}]}))
    assert resp.status_code == 200
    assert [e["title"] for e in fake.cm.written["tools"]] == ["t"]


async def test_remove_tools_entry_route_unknown_404(fake):
    resp = await router.remove_tools_entry(json_body_stand_in(title="ghost"))
    assert resp.status_code == 404
    assert "ghost" in response_error(resp)


async def test_add_agents_entries_route_persists(fake):
    fake.cm._manifest = {"mcp": [], "tools": [], "agents": []}
    resp = await router.add_agents_entries(json_body_stand_in({"entries": [{"title": "a", "module": "pkg.mod"}]}))
    assert resp.status_code == 200
    assert [e["title"] for e in fake.cm.written["agents"]] == ["a"]


async def test_remove_agents_entry_route_unknown_404(fake):
    resp = await router.remove_agents_entry(json_body_stand_in(title="ghost"))
    assert resp.status_code == 404
    assert "ghost" in response_error(resp)


async def test_update_api_tools_route_add_and_remove(fake):
    fake.cm._manifest = {"mcp": [], "tools": [], "api_tools": {"include": [], "exclude": ["op_x"]}}
    with operation_registry.registrations_kept():
        # The write gate checks a curated name against the registered operation faces.
        for name in ("op_a", "op_x"):

            @operation(name=name, summary="s", tags=["t"], registry=operation_registry)
            async def _op() -> dict[str, Any]:
                return {}

        resp = await router.update_api_tools(json_body_stand_in({"include_add": ["op_a"], "exclude_remove": ["op_x"]}))
    assert resp.status_code == 200
    assert fake.cm.written["api_tools"]["include"] == ["op_a"]
    assert fake.cm.written["api_tools"]["exclude"] == []


async def test_update_api_tools_route_all_empty_400(fake):
    resp = await router.update_api_tools(json_body_stand_in({}))
    assert resp.status_code == 400
    assert "nothing to change" in response_error(resp)
    assert fake.cm.written is None


async def test_update_api_tools_route_non_list_of_str_field_400(fake):
    resp = await router.update_api_tools(json_body_stand_in({"include_add": ["ok", 7]}))
    assert resp.status_code == 400
    assert "include_add" in response_error(resp)
    assert fake.cm.written is None


# -- the mcp-status / manifest routes -------------------


@pytest.fixture
def fake_full(monkeypatch):
    """A live app whose admin answers the whole mcp-status surface, no worker bus."""
    live = {"mcp": [{"title": "gh"}], "user_tools": []}
    cm = _FakeConfigManager({"mcp": [], "tools": []})

    async def reload_failed_mcps() -> list[dict[str, Any]]:
        return [{"title": "gh", "status": "ok"}]

    async def deregister_mcp(title: str) -> dict[str, Any]:
        return {"title": title, "status": "ok", "removed": [f"{title}_t"]}

    async def reload_mcp(title: str) -> dict[str, Any]:
        return {"title": title, "status": "ok"}

    async def reload_from(
        _env: Any, _read_manifest: Any, *, ownership: Any, persist: Any, settled: Any
    ) -> dict[str, Any]:
        await run_store_steps(persist, settled)
        return {"status": "ok", "env_keys": 0, "awaiting_respawn": []}

    admin = SimpleNamespace(
        live_manifest=live,
        list_failed_mcps=lambda: [{"title": "gh", "status": "unavailable"}],
        reload_failed_mcps=reload_failed_mcps,
        deregister_mcp=deregister_mcp,
        reload_mcp=reload_mcp,
        reload_from=reload_from,
        served_mcp_names=no_mcp_listing,
    )
    fake_app = SimpleNamespace(
        admin=admin,
        config=SimpleNamespace(config_manager=cm),
        backends=SimpleNamespace(backend=None),
    )
    monkeypatch.setattr(tai42_app, "_impl", fake_app)
    bus = FakeBus(origin="serve-x")
    monkeypatch.setattr(instance.app, "_bus", bus)
    return SimpleNamespace(app=fake_app, cm=cm, bus=bus)


async def test_update_manifest_valid_replaces(fake_full):
    resp = await router.update_manifest(json_body_stand_in({"manifest_text": "mcp: []\n"}))
    assert resp.status_code == 200
    data = response_data(resp)
    # Persist-through: the whole posted document is persisted and reloaded, and the
    # response embeds the fleet report (local-only here — no worker bus configured).
    assert data["fanout"] == {
        "mode": "local-only",
        "note": "no worker bus configured; only this worker reloaded",
    }
    assert fake_full.cm.written == {"mcp": []}


async def test_update_manifest_invalid_body_400(fake_full):
    # A non-mapping manifest fails ManifestReplace validation at the HTTP edge → 400.
    resp = await router.update_manifest(json_body_stand_in({"manifest": "not-a-mapping"}))
    assert resp.status_code == 400
    assert "invalid manifest" in response_error(resp)


async def test_update_manifest_unknown_nested_key_400_naming_the_section(fake_full):
    resp = await router.update_manifest(
        json_body_stand_in({"manifest_text": "api_tools:\n  expose_destrutive: false\n"})
    )
    assert resp.status_code == 400
    assert response_error(resp) == "invalid manifest: unknown field api_tools.expose_destrutive"
    assert fake_full.cm.written is None


async def test_update_manifest_non_object_body_400(fake_full):
    resp = await router.update_manifest(json_body_stand_in(["not", "an", "object"]))
    assert resp.status_code == 400
    assert response_error(resp) == "body must be a JSON object"


async def test_list_failed_mcps_route(fake_full):
    resp = await router.list_failed_mcps(json_body_stand_in())
    assert resp.status_code == 200
    assert response_data(resp)["results"][0]["payload"] == [{"title": "gh", "status": "unavailable"}]


async def test_reload_failed_mcps_route(fake_full):
    resp = await router.reload_failed_mcps(json_body_stand_in({"targets": None}))
    assert resp.status_code == 200
    assert response_data(resp)["results"][0]["payload"] == [{"title": "gh", "status": "ok"}]


async def test_reload_failed_mcps_route_no_body(fake_full):
    # A POST with no body → targets None → applied on this worker, its result on the
    # self entry of the fleet report.
    resp = await router.reload_failed_mcps(json_body_stand_in(None))
    assert resp.status_code == 200
    assert response_data(resp)["results"][0]["payload"] == [{"title": "gh", "status": "ok"}]


async def test_deregister_mcp_route(fake_full):
    resp = await router.deregister_mcp(json_body_stand_in(None, title="gh"))
    assert resp.status_code == 200
    assert response_data(resp)["results"][0]["payload"] == {"title": "gh", "status": "ok", "removed": ["gh_t"]}


async def test_mcp_config_malformed_json_400(fake):
    # A body whose JSON does not parse is a loud 400 via the HTTP-edge extractor.
    req = json_body_stand_in(ValueError("Expecting value: line 1 column 1 (char 0)"))
    resp = await router.set_mcp_config(req)
    assert resp.status_code == 400
    # The decoder's text is not echoed: the shared parser's one refusal.
    assert response_error(resp) == "invalid JSON body"


async def test_deregister_mcp_route_malformed_body_is_400_not_whole_fleet(fake_full):
    # A truncated/malformed JSON body on a fan-out door must be a loud 400 — never swallowed
    # into ``targets=None``, which fans the deregister out to the WHOLE fleet.
    resp = await router.deregister_mcp(
        raw_json_request("POST", "/api/mcp-status/gh/deregister", raw=b'{"targets": ["w1"', title="gh")
    )
    assert resp.status_code == 400
    assert "invalid JSON body" in response_error(resp)


async def test_deregister_mcp_route_non_object_body_is_400(fake_full):
    resp = await router.deregister_mcp(
        raw_json_request("POST", "/api/mcp-status/gh/deregister", raw=b'["w1", "w2"]', title="gh")
    )
    assert resp.status_code == 400
    assert response_error(resp) == "body must be a JSON object"


async def test_reload_mcp_route_non_string_targets_is_400(fake_full):
    resp = await router.reload_mcp(
        raw_json_request("POST", "/api/mcp-status/gh/reload", raw=b'{"targets": [1, 2]}', title="gh")
    )
    assert resp.status_code == 400
    assert response_error(resp) == "'targets' must be a list of worker names"


async def test_reload_failed_mcps_route_empty_body_is_whole_fleet(fake_full):
    # A genuinely empty body stays the whole-fleet default (no silent narrowing to 400).
    resp = await router.reload_failed_mcps(raw_json_request("POST", "/api/mcp-status/reload-failed", raw=b""))
    assert resp.status_code == 200
    assert response_data(resp)["results"][0]["payload"] == [{"title": "gh", "status": "ok"}]


async def test_reload_mcp_route_targeting_self(fake_full):
    # Targeting this worker by its origin → it re-probes locally and the report
    # carries its self entry.
    resp = await router.reload_mcp(json_body_stand_in({"targets": ["serve-x"]}, title="gh"))
    assert resp.status_code == 200
    data = response_data(resp)
    assert data["results"][0]["name"] == "serve-x"
    assert data["results"][0]["payload"] == {"title": "gh", "status": "ok"}
