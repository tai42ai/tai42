"""The ``access_control`` backup section: export shape, principals restore, and token restore.

An imported token is matched to the live state of its ``user_id``: a live key or a
role-assigned account row is left in place (``skipped_existing``); a user id with no
policy row is minted fresh; an orphaned policy row (its identity record gone after a
partial restore) is re-minted onto the surviving policy, which stays byte-equal. The
principals restore writes through the management wrappers, and the whole import
invalidates the policy cache once.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM
from tai42_contract.app.responses import FanoutSummary

from tai42_skeleton.access_control import api_key_lifecycle, management, policy_version, setup_recovery
from tai42_skeleton.access_control import backup as ac_backup
from tai42_skeleton.access_control.policy_store import AcPolicyStore
from tai42_skeleton.access_control.principals_mixin import PrincipalGuard
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.access_control.store import PostgresAccessControlStore, RouteRow
from tai42_skeleton.app import instance
from tai42_skeleton.operations import backup as backup_ops
from tai42_skeleton.operations.backup import import_backup

from .._deployment_settings import turn_default_database_on
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.memory_versioned_store import MemoryVersionedStore
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_file_ownership import (
    FailingHolds,
    MemoryStoredFileOwnership,
    install_stored_file_ownership,
)
from .._identity_provider import install_sole_identity_provider
from ..access_control.conftest import (
    FakeAccessControlPg,
    SpyApiKeyProvider,
    install_access_control_pg,
    install_access_control_redis,
)
from ..access_control.conftest import FakeRedis as FakeAccessControlRedis


@pytest.fixture
def pg(monkeypatch: pytest.MonkeyPatch) -> FakeAccessControlPg:
    """The policy store over a fake Postgres, wired through the seams of the store, ``db.reads`` and
    ``db.transactions``."""
    turn_default_database_on(monkeypatch)
    fake = FakeAccessControlPg()
    # The owner principal every minted/re-minted key in this suite belongs to.
    fake.add_principal("owner-1", kind="human", display_name="Owner One")
    install_access_control_pg(monkeypatch, fake)
    return fake


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> SpyApiKeyProvider:
    """Register a spy as the default ``"redis"`` provider and wire the AC Redis the
    context delete + version bump touch."""
    spy = SpyApiKeyProvider()
    install_sole_identity_provider(spy)
    install_access_control_redis(monkeypatch, FakeAccessControlRedis())
    return spy


def _token(user_id: str, description: str = "restored", owner: str = "owner-1") -> dict:
    # Every api key belongs to a principal, so an exported token carries its owner claim.
    return {
        "user_id": user_id,
        "description": description,
        "scopes": ["*"],
        "policy_data": {OWNER_USER_ID_CLAIM: owner},
        "condition": None,
    }


async def test_import_re_mints_an_orphan_and_leaves_its_policy_unchanged(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    owner = "owner-1"
    policy_data = {KEY_FINGERPRINT_CLAIM: "fp-1", OWNER_USER_ID_CLAIM: owner}
    body_before = {"scopes": ["s"], "policy_data": policy_data, "condition": None}
    pg.add_policy("orphan", scopes=["s"], policy_data=dict(policy_data))

    report = await ac_backup.import_access_control({"tokens": [_token("orphan")]}, "skip")

    # The orphan is re-minted: a fresh identity carrying the re-homed owner claim, the raw
    # key surfaced once, and the surviving policy row byte-equal.
    assert report.created == 1
    assert report.details["skipped_existing"] == 0
    assert report.details["new_api_keys"] == [{"user_id": "orphan", "description": "restored", "api_key": "sk-orphan"}]
    assert provider.identities["orphan"] == "restored"
    assert provider.provision_owners["orphan"] == owner
    assert pg.policy_body("orphan") == body_before


async def test_import_skips_a_live_key(pg: FakeAccessControlPg, provider: SpyApiKeyProvider) -> None:
    await api_key_lifecycle.add_user_api_key("live", "live-desc", ["*"], owner_user_id="owner-1")
    report = await ac_backup.import_access_control({"tokens": [_token("live")]}, "skip")
    # Policy AND identity present: left in place, never re-minted.
    assert report.details["skipped_existing"] == 1
    assert report.created == 0
    assert report.details["new_api_keys"] == []
    assert provider.identities["live"] == "live-desc"


async def test_import_skips_an_account_row_without_minting(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    pg.add_policy("account", scopes=["hooks"])
    report = await ac_backup.import_access_control({"tokens": [_token("account")]}, "skip")
    # A role-assigned account row (no fingerprint, no identity) is never overwritten with a key.
    assert report.details["skipped_existing"] == 1
    assert report.created == 0
    assert "account" not in provider.identities
    assert pg.policy_body("account")["scopes"] == ["hooks"]


async def test_import_mints_an_absent_token(pg: FakeAccessControlPg, provider: SpyApiKeyProvider) -> None:
    report = await ac_backup.import_access_control({"tokens": [_token("fresh")]}, "skip")
    # No policy row for this user id: a brand-new key is minted.
    assert report.created == 1
    assert report.details["skipped_existing"] == 0
    assert report.details["new_api_keys"] == [{"user_id": "fresh", "description": "restored", "api_key": "sk-fresh"}]
    assert provider.identities["fresh"] == "restored"


# -- principals travel with the section --------------------------------------


async def test_export_carries_principals_with_their_policy(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    pg.add_policy("owner-1", scopes=["*"])
    doc = await ac_backup.export_access_control()
    assert len(doc["principals"]) == 1
    exported = doc["principals"][0]
    assert exported["user_id"] == "owner-1"
    assert exported["kind"] == "human"
    assert exported["display_name"] == "Owner One"
    assert exported["created_by"] is None
    assert exported["disabled"] is False
    assert exported["policy"]["scopes"] == ["*"]


async def test_one_import_restores_a_principal_and_a_key_whose_scope_comes_in_the_same_archive(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    limited = {"scopes": ["things"], "policy_data": {}, "condition": None}
    payload = {
        "scopes": {"/api/things": "things"},
        "principals": [_principal_entry("owner-2", policy=limited)],
        "tokens": [{**_token("k1", owner="owner-2"), "scopes": ["things"]}],
    }
    report = await ac_backup.import_access_control(payload, "skip")
    assert report.errors == []
    assert pg.policy_body("owner-2")["scopes"] == ["things"]
    assert pg.policy_body("k1")["scopes"] == ["things"]


async def test_a_restored_key_keeps_the_fingerprint_of_the_archive(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    # A hook, a link and a schedule that run as the key are bound to its fingerprint.
    await api_key_lifecycle.add_user_api_key("k1", "d", ["*"], owner_user_id="owner-1")
    exported = await ac_backup.export_access_control()
    fingerprint = pg.policy_body("k1")["policy_data"][KEY_FINGERPRINT_CLAIM]
    await api_key_lifecycle.revoke_api_key("k1")

    report = await ac_backup.import_access_control(exported, "skip")
    assert report.errors == []
    assert pg.policy_body("k1")["policy_data"][KEY_FINGERPRINT_CLAIM] == fingerprint


async def test_the_archive_s_owner_restores_beside_a_standing_owner_as_a_principal_it_added(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    pg.add_principal("deployment", kind="deployment", display_name="deployment", created_by="system:boot")
    pg.add_policy(
        "owner-key", scopes=["*"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-o", OWNER_USER_ID_CLAIM: "owner-1"}
    )
    archived = _archived_principal("old-owner", "human", ["*"])
    payload = {"principals": [archived], "tokens": [_token("old-key", owner="old-owner")]}
    report = await ac_backup.import_access_control(payload, "skip")

    assert report.errors == []
    assert pg.principal("old-owner")["created_by"] == "owner-1"
    assert pg.policy_body("old-owner")["scopes"] == ["*"]
    assert provider.provision_owners["old-key"] == "old-owner"
    owner = await setup_recovery._owner_principal()
    assert owner["user_id"] == "owner-1"


async def test_the_archive_s_owner_stays_the_owner_of_a_deployment_with_none(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    pg.principals.clear()
    pg.add_principal("deployment", kind="deployment", display_name="deployment", created_by="system:boot")
    payload = {"principals": [_archived_principal("old-owner", "human", ["*"])]}
    report = await ac_backup.import_access_control(payload, "skip")
    assert report.errors == []
    assert pg.principal("old-owner")["created_by"] is None


async def test_import_reports_a_public_page_that_is_now_reserved_and_restores_the_rest(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    marker = access_control_settings().public_resource_id
    payload = {
        "scopes": {"/api/auth/api-keys": marker, "/api/open": marker, "/api/things": "things"},
        "tokens": [_token("k1")],
    }
    report = await ac_backup.import_access_control(payload, "skip")
    assert len(report.errors) == 1
    assert report.errors[0].startswith("route '/api/auth/api-keys': ")
    assert "reserved" in report.errors[0]
    assert report.skipped == 1
    assert pg.route("/api/auth/api-keys") is None
    assert pg.route("/api/open")["scope_id"] == marker
    assert pg.route("/api/things")["scope_id"] == "things"
    assert provider.identities["k1"] == "restored"


async def test_import_restores_principals_before_tokens(pg: FakeAccessControlPg, provider: SpyApiKeyProvider) -> None:
    # A fresh principal (owner-2) and a key owned by it: the principal is created FIRST so
    # the token's owner-required mint finds it provisioned.
    payload = {
        "principals": [
            {
                "user_id": "owner-2",
                "kind": "service",
                "display_name": "Owner Two",
                "created_by": "owner-1",
                "disabled": False,
                "created_at": None,
                "policy": {"scopes": ["*"], "policy_data": {}, "condition": None},
            }
        ],
        "tokens": [_token("k1", owner="owner-2")],
    }
    report = await ac_backup.import_access_control(payload, "skip")
    created = pg.principal("owner-2")
    assert created is not None
    assert created["kind"] == "service"
    assert created["created_by"] == "owner-1"
    # The token minted, owned by the just-restored principal.
    assert provider.identities["k1"] == "restored"
    assert any(row["user_id"] == "k1" for row in report.details["new_api_keys"])


def _archived_principal(user_id: str, kind: str, scopes: list[str]) -> dict[str, Any]:
    return {
        "user_id": user_id,
        "kind": kind,
        "display_name": user_id,
        "created_by": None,
        "disabled": False,
        "created_at": None,
        "policy": {"scopes": scopes, "policy_data": {}, "condition": None},
    }


async def test_import_restores_the_deployment_s_own_principal_from_its_archive_row(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    payload = {"principals": [_archived_principal("deployment", "deployment", [])], "tokens": []}
    report = await ac_backup.import_access_control(payload, "skip")
    assert report.errors == []
    restored = pg.principal("deployment")
    assert restored is not None
    assert (restored["kind"], restored["display_name"], restored["created_by"]) == ("deployment", "deployment", None)
    assert pg.policy_body("deployment") == {"scopes": [], "policy_data": {}, "condition": None}


async def test_import_refuses_an_admin_policy_on_the_deployment_s_own_archive_row(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    payload = {"principals": [_archived_principal("deployment", "deployment", ["*"])], "tokens": []}
    report = await ac_backup.import_access_control(payload, "skip")
    assert pg.principal("deployment") is None
    assert pg.policy("deployment") is None
    refusal = "principal 'deployment' is the deployment's own and is never made an admin"
    assert report.errors == [f"principal 'deployment': {refusal}"]


async def test_import_refuses_the_deployment_s_id_under_another_kind(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    payload = {"principals": [_archived_principal("deployment", "service", [])], "tokens": []}
    report = await ac_backup.import_access_control(payload, "skip")
    assert pg.principal("deployment") is None
    refusal = "principal id 'deployment' is the deployment's own; choose another id"
    assert report.errors == [f"principal 'deployment': {refusal}"]


async def test_import_refuses_the_deployment_kind_under_another_id(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    payload = {"principals": [_archived_principal("bot-2", "deployment", [])], "tokens": []}
    report = await ac_backup.import_access_control(payload, "skip")
    assert pg.principal("bot-2") is None
    assert pg.policy("bot-2") is None
    refusal = "principal kind 'deployment' is the deployment's own alone; 'bot-2' cannot take it"
    assert report.errors == [f"principal 'bot-2': {refusal}"]


async def test_import_restores_a_key_owned_by_a_disabled_principal(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A key keeps living when its owner principal is disabled after the mint, so an archive
    # can hold a disabled principal with a key it owns. The restore re-mints that key while
    # the principal stays disabled, as archived: it is never enabled, not even for the mint.
    payload = {
        "principals": [
            {
                "user_id": "owner-2",
                "kind": "service",
                "display_name": "Owner Two",
                "created_by": "owner-1",
                "disabled": True,
                "created_at": None,
                "policy": {"scopes": ["*"], "policy_data": {}, "condition": None},
            }
        ],
        "tokens": [_token("k2", owner="owner-2")],
    }
    owner_disabled_at_mint: list[bool] = []
    spy_provision = provider.provision

    async def _provision(user_id: str, description: str, *, owner_user_id: str) -> str:
        owner_disabled_at_mint.append(pg.principal("owner-2")["disabled"])
        return await spy_provision(user_id, description, owner_user_id=owner_user_id)

    monkeypatch.setattr(provider, "provision", _provision)
    report = await ac_backup.import_access_control(payload, "skip")
    assert report.errors == []
    assert owner_disabled_at_mint == [True]
    assert provider.identities["k2"] == "restored"
    assert provider.provision_owners["k2"] == "owner-2"
    assert any(row["user_id"] == "k2" for row in report.details["new_api_keys"])
    assert pg.principal("owner-2")["disabled"] is True
    assert pg.policy_body("owner-2")["policy_data"] == {"disabled": True}


async def test_an_import_that_raises_at_a_key_mint_leaves_an_archived_disabled_principal_disabled(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A provider fault at the key mint propagates out of the import; the principal restored
    # before it keeps the archived disabled state rather than coming back enabled.
    payload = {
        "principals": [
            {
                "user_id": "owner-2",
                "kind": "service",
                "display_name": "Owner Two",
                "created_by": "owner-1",
                "disabled": True,
                "created_at": None,
                "policy": {"scopes": ["*"], "policy_data": {}, "condition": None},
            }
        ],
        "tokens": [_token("k2", owner="owner-1")],
    }

    async def _provider_down(user_id: str, description: str, *, owner_user_id: str | None = None) -> str:
        raise RuntimeError("identity store unavailable")

    monkeypatch.setattr(provider, "provision", _provider_down)
    with pytest.raises(RuntimeError, match="identity store unavailable"):
        await ac_backup.import_access_control(payload, "skip")
    assert pg.principal("owner-2")["disabled"] is True
    assert pg.policy_body("owner-2")["policy_data"] == {"disabled": True}


async def test_import_reports_a_mapping_of_a_route_public_by_its_declaration(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    # The scope writer refuses a declared-public route; the restore names it and restores the rest.
    pg.add_route("/api/things", "things")
    report = await ac_backup.import_access_control({"scopes": {"/health": "studio", "/api/x": "things"}}, "skip")
    assert report.errors == [
        "route '/health': '/health' is public by its own declaration and stays open to everyone whatever "
        "scope it is mapped to, so it cannot be mapped into scope 'studio'"
    ]
    assert pg.route("/health") is None
    assert pg.route("/api/x")["scope_id"] == "things"


async def test_import_reports_a_pattern_that_does_not_compile_and_restores_the_rest(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    marker = access_control_settings().public_resource_id
    payload = {
        "scopes": {"/api/a/{x}": "things", "/api/b/{x}": marker, "/api/c/{x}": "things"},
        "patterns": {"/api/a/{x}": "(", "/api/b/{x}": "[", "/api/c/{x}": r"/api/c/\d+"},
    }
    report = await ac_backup.import_access_control(payload, "skip")
    assert report.errors == [
        "route '/api/a/{x}': pattern '(' does not compile: missing ), unterminated subpattern at position 0",
        "route '/api/b/{x}': pattern '[' does not compile: unterminated character set at position 0",
    ]
    assert (report.created, report.skipped) == (1, 2)
    assert [(row["url"], row["pattern"]) for row in pg.routes] == [("/api/c/{x}", r"/api/c/\d+")]


@pytest.fixture
def policy_history(monkeypatch: pytest.MonkeyPatch) -> MemoryVersionedStore:
    """The policies' version history the restore records into."""
    history = MemoryVersionedStore()
    monkeypatch.setattr(ac_backup, "ac_policy_store", lambda: AcPolicyStore(history))
    return history


async def test_a_restore_that_empties_scopes_strips_them_and_records_one_version_per_principal(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, policy_history: MemoryVersionedStore
) -> None:
    pg.add_route("/api/a", "gone-1")
    pg.add_route("/api/b", "gone-2")
    pg.add_policy("k1", scopes=["gone-1", "gone-2", "keep"])
    pg.add_policy("k2", scopes=["gone-2"])
    pg.add_policy("k3", scopes=["keep"])
    marker = access_control_settings().public_resource_id
    report = await ac_backup.import_access_control({"scopes": {"/api/a": "things", "/api/b": marker}}, "overwrite")
    assert (report.errors, report.updated) == ([], 2)
    assert {p["user_id"]: p["scopes"] for p in pg.policies} == {"k1": ["keep"], "k2": [], "k3": ["keep"]}
    assert report.details["rewritten_keys"] == 2
    assert {
        name: [body["scopes"] for body, _tags in document["versions"].values()]
        for (_kind, name), document in policy_history.docs.items()
    } == {"k1": [["keep"]], "k2": [[]]}


async def test_a_restore_that_moves_a_scope_s_address_strips_no_key(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, policy_history: MemoryVersionedStore
) -> None:
    pg.add_route("/api/old", "things")
    pg.add_policy("k1", scopes=["things"])
    # The address taken from the scope comes before the one given to it.
    payload = {"scopes": {"/api/old": "other", "/api/new": "things"}}
    report = await ac_backup.import_access_control(payload, "overwrite")
    assert (report.errors, report.updated, report.created) == ([], 1, 1)
    assert pg.policy("k1")["scopes"] == ["things"]
    assert report.details["rewritten_keys"] == 0
    assert policy_history.docs == {}


async def test_a_restore_with_no_route_reports_no_key_rewritten(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    report = await ac_backup.import_access_control({"tokens": [_token("k1")]}, "skip")
    assert report.details["rewritten_keys"] == 0


async def test_import_existing_principal_is_a_clean_skip(pg: FakeAccessControlPg, provider: SpyApiKeyProvider) -> None:
    # owner-1 already exists (seeded): a restore never overwrites the identity.
    payload = {
        "principals": [
            {
                "user_id": "owner-1",
                "kind": "human",
                "display_name": "Renamed",
                "created_by": None,
                "disabled": False,
                "created_at": None,
                "policy": {"scopes": ["*"], "policy_data": {}, "condition": None},
            }
        ],
        "tokens": [],
    }
    report = await ac_backup.import_access_control(payload, "skip")
    assert report.details["skipped_existing"] == 1
    assert pg.principal("owner-1")["display_name"] == "Owner One"  # untouched


async def test_import_principal_keeps_a_surviving_policy_row(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    # A Redis-only loss recovered from Postgres: the principal row is gone but its policy
    # row survives. The restore creates the principal row and KEEPS the live policy (the
    # Postgres rows are the source of truth), never raising on the existing policy.
    pg.add_policy("owner-3", scopes=["read"], policy_data={"kept": True})
    payload = {
        "principals": [
            {
                "user_id": "owner-3",
                "kind": "service",
                "display_name": "Owner Three",
                "created_by": "owner-1",
                "disabled": False,
                "created_at": None,
                "policy": {"scopes": ["*"], "policy_data": {"exported": True}, "condition": None},
            }
        ],
        "tokens": [],
    }
    report = await ac_backup.import_access_control(payload, "skip")
    assert report.created == 1
    assert report.errors == []
    created = pg.principal("owner-3")
    assert created is not None
    assert created["kind"] == "service"
    # The live policy row is untouched — the exported body did NOT overwrite it.
    assert pg.policy_body("owner-3")["scopes"] == ["read"]
    assert pg.policy_body("owner-3")["policy_data"] == {"kept": True}


async def test_import_ownerless_token_is_a_loud_per_token_error(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    # A minted token with no owner claim is an ownerless key row: a loud per-token error,
    # never re-minted ownerless.
    payload = {"tokens": [{"user_id": "k1", "description": "d", "scopes": [], "policy_data": {}, "condition": None}]}
    report = await ac_backup.import_access_control(payload, "skip")
    assert report.created == 0
    assert report.skipped == 1
    assert any("no owner claim" in err for err in report.errors)
    assert "k1" not in provider.identities


async def test_import_token_whose_condition_is_no_templated_text_is_a_per_token_error_naming_the_rule(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    payload = {"tokens": [_token("k1") | {"condition": {"content": 1}}]}
    report = await ac_backup.import_access_control(payload, "skip")
    assert report.created == 0
    assert report.skipped == 1
    assert report.errors == ["token 'k1': content: Input should be a valid string"]
    assert "k1" not in provider.identities


async def test_import_token_carrying_a_disabled_claim_is_a_loud_per_token_error(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    # A key has no ``disabled`` state of its own (it is revoked; a principal is disabled
    # through its own archive entry), so the mint refuses the claim and nothing is restored.
    token = _token("k3")
    token["policy_data"]["disabled"] = True
    report = await ac_backup.import_access_control({"tokens": [token]}, "skip")
    assert report.created == 0
    assert report.skipped == 1
    assert any("'disabled' is not policy content" in err for err in report.errors)
    assert pg.policy("k3") is None
    assert "k3" not in provider.identities


# -- export shape --------------------------------------------------------------

# The export of the fixture deployment built by ``_seed_export_fixture``, serialized with
# sorted keys: a principal with no policy row, an admin-shaped owner, a disabled service
# principal with a role pointer and a condition, a public and a dynamic route, one live key
# and one orphaned minted row.
_GOLDEN_EXPORT = (
    '{"patterns": {"/api/things/{id}": "^/api/things/[^/]+$"}, "principals": [{"created_at": '
    '"2026-01-02T03:04:05+00:00", "created_by": "owner-1", "disabled": false, "display_name": "Bare One", '
    '"kind": "service", "policy": {"condition": null, "policy_data": {}, "scopes": []}, "user_id": "bare-1"}, '
    '{"created_at": "2026-01-02T03:04:05+00:00", "created_by": null, "disabled": false, "display_name": '
    '"Owner One", "kind": "human", "policy": {"condition": null, "policy_data": {}, "scopes": ["*"]}, '
    '"user_id": "owner-1"}, {"created_at": "2026-01-02T03:04:05+00:00", "created_by": "owner-1", "disabled": '
    'true, "display_name": "Service One", "kind": "service", "policy": {"condition": {"text": "true"}, '
    '"policy_data": {"disabled": true, "role": "editor"}, "scopes": ["*"]}, "user_id": "svc-1"}], "scopes": '
    '{"/api/open": "public", "/api/things": "things", "/api/things/{id}": "things"}, "tokens": [{"condition": '
    'null, "description": "first key", "orphaned": false, "policy_data": {"key_fingerprint": "fp-key-1", '
    '"owner_user_id": "owner-1"}, "scopes": ["things"], "user_id": "key-1"}, {"condition": null, '
    '"description": "", "orphaned": true, "policy_data": {"key_fingerprint": "fp-o", "owner_user_id": '
    '"owner-1"}, "scopes": ["things"], "user_id": "orphan-1"}]}'
)


async def _seed_export_fixture(pg: FakeAccessControlPg) -> None:
    stamp = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    pg.add_principal("svc-1", kind="service", display_name="Service One", created_by="owner-1", disabled=True)
    pg.add_principal("bare-1", kind="service", display_name="Bare One", created_by="owner-1")
    for row in pg.principals:
        row["created_at"] = stamp
    pg.add_policy("owner-1", scopes=["*"])
    pg.add_policy("svc-1", scopes=["*"], policy_data={"role": "editor", "disabled": True}, condition={"text": "true"})
    pg.add_route("/api/things", "things")
    pg.add_route("/api/things/{id}", "things", pattern="^/api/things/[^/]+$")
    pg.add_route("/api/open", "public")
    await api_key_lifecycle.add_user_api_key("key-1", "first key", ["things"], owner_user_id="owner-1")
    pg.policy("key-1")["policy_data"][KEY_FINGERPRINT_CLAIM] = "fp-key-1"
    pg.add_policy(
        "orphan-1", scopes=["things"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-o", OWNER_USER_ID_CLAIM: "owner-1"}
    )


async def test_export_is_byte_equal_to_the_golden_document(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    await _seed_export_fixture(pg)
    doc = await ac_backup.export_access_control()
    assert json.dumps(doc, sort_keys=True) == _GOLDEN_EXPORT


async def test_export_default_policy_body_is_a_fresh_copy(pg: FakeAccessControlPg, provider: SpyApiKeyProvider) -> None:
    pg.add_principal("bare-2", kind="service", display_name="Bare Two")
    doc = await ac_backup.export_access_control()
    exported = next(p for p in doc["principals"] if p["user_id"] == "bare-2")
    exported["policy"]["scopes"].append("mutated")
    assert ac_backup.DEFAULT_POLICY_BODY["scopes"] == []


# -- restore call sequence and the one invalidation ----------------------------


class _Recorder:
    """Records the store calls and policy-version bumps an import makes, in order."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []


_RECORDED_STORE_METHODS = (
    "get_principal",
    "place_routes",
)


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch, pg: FakeAccessControlPg, provider: SpyApiKeyProvider) -> _Recorder:
    rec = _Recorder()
    for name in _RECORDED_STORE_METHODS:
        original = getattr(PostgresAccessControlStore, name)

        def _make(method_name: str, method: Any) -> Any:
            async def _spy(self: Any, *args: Any) -> Any:
                rec.calls.append((method_name, *args))
                return await method(self, *args)

            return _spy

        monkeypatch.setattr(PostgresAccessControlStore, name, _make(name, original))
    restore_principal = management.restore_principal

    async def _restore_principal(*args: Any) -> dict[str, Any]:
        rec.calls.append(("restore_principal", *args))
        return await restore_principal(*args)

    monkeypatch.setattr(management, "restore_principal", _restore_principal)
    original_bump = policy_version.bump_policy_version

    async def _bump() -> int | None:
        rec.calls.append(("bump",))
        return await original_bump()

    monkeypatch.setattr(policy_version, "bump_policy_version", _bump)
    return rec


_ALLOW_ALL_POLICY = {"scopes": ["*"], "policy_data": {}, "condition": None}


def _principal_entry(user_id: str, *, disabled: bool = False, policy: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "user_id": user_id,
        "kind": "service",
        "display_name": user_id,
        "created_by": "owner-1",
        "disabled": disabled,
        "created_at": None,
        "policy": policy if policy is not None else _ALLOW_ALL_POLICY,
    }


async def test_restore_store_calls_in_order_with_one_bump_at_the_end(recorder: _Recorder) -> None:
    payload = {
        "principals": [_principal_entry("p-new", disabled=True)],
        "scopes": {"/api/things": "things"},
        "tokens": [],
    }
    report = await ac_backup.import_access_control(payload, "skip")
    assert report.errors == []
    assert recorder.calls == [
        ("place_routes", [RouteRow("/api/things", "things", None)]),
        ("get_principal", "p-new"),
        ("restore_principal", "p-new", "service", "p-new", "owner-1", _ALLOW_ALL_POLICY, True),
        ("bump",),
    ]


async def test_restore_bumps_once_when_a_write_raises(
    recorder: _Recorder, pg: FakeAccessControlPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _boom(*args: Any) -> None:
        raise RuntimeError("principals table unavailable")

    monkeypatch.setattr(management, "restore_principal", _boom)
    payload = {"principals": [_principal_entry("p-raise")], "scopes": {"/api/things": "things"}, "tokens": []}
    with pytest.raises(RuntimeError, match="principals table unavailable"):
        await ac_backup.import_access_control(payload, "skip")
    assert pg.route("/api/things") is not None
    assert [call for call in recorder.calls if call == ("bump",)] == [("bump",)]
    assert recorder.calls[-1] == ("bump",)


async def test_disabled_only_restore_flips_the_principal_and_bumps_once(
    recorder: _Recorder, pg: FakeAccessControlPg
) -> None:
    # The principal row is gone, its policy row survives; the archived principal is disabled.
    pg.add_policy("p-dis", scopes=["*"], policy_data={"role": "editor"})
    payload = {"principals": [_principal_entry("p-dis", disabled=True, policy={"scopes": [], "policy_data": {}})]}
    report = await ac_backup.import_access_control(payload, "skip")
    assert report.created == 1
    assert [call for call in recorder.calls if call == ("bump",)] == [("bump",)]
    assert pg.principal("p-dis")["disabled"] is True
    assert pg.policy_body("p-dis")["policy_data"] == {"role": "editor", "disabled": True}


async def test_enabled_restore_drops_a_marker_carried_by_the_archived_policy(
    recorder: _Recorder, pg: FakeAccessControlPg
) -> None:
    # The archive's ``disabled`` field is the authority; the policy's marker is derived from it.
    policy = {"scopes": ["*"], "policy_data": {"disabled": True, "role": "editor"}, "condition": None}
    payload = {"principals": [_principal_entry("p-on", disabled=False, policy=policy)]}
    report = await ac_backup.import_access_control(payload, "skip")
    assert report.errors == []
    assert pg.principal("p-on")["disabled"] is False
    assert pg.policy_body("p-on")["policy_data"] == {"role": "editor"}


async def test_enabled_restore_clears_a_stale_marker_on_a_surviving_policy_row(
    recorder: _Recorder, pg: FakeAccessControlPg
) -> None:
    pg.add_policy("p-live", scopes=["*"], policy_data={"role": "editor", "disabled": True})
    payload = {"principals": [_principal_entry("p-live", disabled=False)]}
    report = await ac_backup.import_access_control(payload, "skip")
    assert report.created == 1
    assert pg.principal("p-live")["disabled"] is False
    assert pg.policy_body("p-live")["policy_data"] == {"role": "editor"}


async def test_existing_principal_restore_writes_nothing_and_does_not_bump(recorder: _Recorder) -> None:
    payload = {"principals": [_principal_entry("owner-1")]}
    report = await ac_backup.import_access_control(payload, "skip")
    assert report.details["skipped_existing"] == 1
    assert recorder.calls == [("get_principal", "owner-1")]


# -- the restore's write records its change ------------------------------------


async def _bumps_of(recorder: _Recorder) -> int:
    return sum(1 for call in recorder.calls if call == ("bump",))


async def test_restore_principal_marks_the_batch_changed(recorder: _Recorder, pg: FakeAccessControlPg) -> None:
    async with policy_version.policy_write_batch():
        await management.restore_principal("w-1", "service", "W One", "owner-1", {"scopes": ["*"]}, True)
        assert await _bumps_of(recorder) == 0
    assert await _bumps_of(recorder) == 1
    assert pg.principal("w-1")["created_by"] == "owner-1"
    assert pg.principal("w-1")["disabled"] is True
    assert pg.policy_body("w-1") == {"scopes": ["*"], "policy_data": {"disabled": True}, "condition": None}


async def test_restore_principal_bumps_once_at_once_outside_a_batch(
    recorder: _Recorder, pg: FakeAccessControlPg
) -> None:
    await management.restore_principal("w-3", "service", "W Three", None, {"scopes": []}, False)
    assert await _bumps_of(recorder) == 1
    assert pg.principal("w-3")["disabled"] is False
    assert pg.policy_body("w-3") == {"scopes": [], "policy_data": {}, "condition": None}


# -- a stored template id a restored condition names -------------------------

_ACL_LINE = "stored id 'jq/acl' at condition is not a stored template"


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> InMemoryBytesStorage:
    """An empty content store installed as the app's provider, serving the store section and the id check."""
    storage = InMemoryBytesStorage()
    monkeypatch.setattr(instance.app._storage_registry, "_provider", storage)
    monkeypatch.setattr(instance.app, "_resource_manager_cache", None)
    install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())
    return storage


def _gated_principal(user_id: str) -> dict[str, Any]:
    return {
        "user_id": user_id,
        "kind": "service",
        "display_name": "Gated",
        "created_by": "owner-1",
        "disabled": False,
        "created_at": None,
        "policy": {"scopes": ["*"], "policy_data": {}, "condition": {"id": "jq/acl"}},
    }


def _gated_token(user_id: str) -> dict[str, Any]:
    return {**_token(user_id), "condition": {"id": "jq/acl"}}


async def test_import_reports_a_token_naming_an_id_the_store_lacks(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, store: InMemoryBytesStorage
) -> None:
    report = await ac_backup.import_access_control({"tokens": [_gated_token("k-gated")]}, "skip")
    assert report.errors == [f"token 'k-gated': {_ACL_LINE}"]
    assert report.skipped == 1
    assert "k-gated" not in provider.identities
    assert pg.policy("k-gated") is None


async def test_import_reports_a_principal_naming_an_id_the_store_lacks(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, store: InMemoryBytesStorage
) -> None:
    report = await ac_backup.import_access_control({"principals": [_gated_principal("owner-2")]}, "skip")
    assert report.errors == [f"principal 'owner-2': {_ACL_LINE}"]
    assert report.skipped == 1
    assert pg.principal("owner-2") is None
    assert pg.policy("owner-2") is None


async def test_import_leaves_no_principal_row_when_its_policy_is_refused(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider
) -> None:
    entry = _principal_entry("owner-2", policy={"scopes": ["no-such-scope"], "policy_data": {}, "condition": None})
    report = await ac_backup.import_access_control({"principals": [entry]}, "skip")
    assert len(report.errors) == 1
    assert report.errors[0].startswith("principal 'owner-2': ")
    assert report.skipped == 1
    assert pg.principal("owner-2") is None
    assert pg.policy("owner-2") is None


def _archive_with_acl(ownership: dict[str, Any]) -> dict[str, Any]:
    """An archive whose principal and token name ``jq/acl``, its storage section carrying it under ``ownership``."""
    return {
        "version": 1,
        "sections": {
            "access_control": {"principals": [_gated_principal("owner-2")], "tokens": [_gated_token("k-gated")]},
            "storage": {
                "jq/acl": {
                    "content_text": ".context.ok",
                    "content_type": "text/plain",
                    "ownership": ownership,
                }
            },
        },
    }


@pytest.fixture
def local_evict(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _local_evict() -> FanoutSummary:
        return FanoutSummary(mode="local-only")

    monkeypatch.setattr(backup_ops, "_evict_templates_fleetwide", _local_evict)


@pytest.mark.usefixtures("process_app_bound")
@pytest.mark.usefixtures("local_evict")
async def test_a_file_shared_with_everyone_in_the_same_archive_restores_before_the_rows_naming_it(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, store: InMemoryBytesStorage
) -> None:
    document = _archive_with_acl({"owner": "owner-1", "visibility": "shared", "shared_with": "*"})
    result = await import_backup(document, ["access_control", "storage"])
    assert result.sections["storage"].errors == []
    assert result.sections["access_control"].errors == []
    assert pg.principal("owner-2") is not None
    assert pg.policy_body("owner-2")["condition"] == {"id": "jq/acl"}
    assert provider.identities["k-gated"] == "restored"


@pytest.mark.usefixtures("local_evict")
@pytest.mark.parametrize(
    "ownership", [{"owner": "owner-1"}, {"owner": "owner-1", "visibility": "shared", "shared_with": ["owner-3"]}]
)
@pytest.mark.usefixtures("process_app_bound")
async def test_a_restored_principal_naming_a_file_the_archive_leaves_not_shared_with_everyone_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    pg: FakeAccessControlPg,
    provider: SpyApiKeyProvider,
    store: InMemoryBytesStorage,
    ownership: dict[str, Any],
) -> None:
    set_ownership_gate(monkeypatch, enable=True)
    result = await import_backup(_archive_with_acl(ownership), ["access_control", "storage"])
    assert result.sections["storage"].errors == []
    assert result.sections["access_control"].errors == [
        "principal 'owner-2': principal owner-2 names file jq/acl, which is not shared with everyone",
        f"token 'k-gated': {_ACL_LINE}",
    ]
    assert pg.principal("owner-2") is None
    assert pg.policy("owner-2") is None
    assert "k-gated" not in provider.identities


@pytest.mark.usefixtures("process_app_bound")
@pytest.mark.usefixtures("local_evict")
async def test_with_access_control_off_a_restored_principal_naming_the_one_principal_s_private_file_restores(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, store: InMemoryBytesStorage
) -> None:
    result = await import_backup(_archive_with_acl({"owner": "deployment"}), ["access_control", "storage"])
    assert result.sections["storage"].errors == []
    assert result.sections["access_control"].errors == []
    assert pg.policy("owner-2") is not None
    assert provider.identities["k-gated"] == "restored"


# -- a principal's restore: its row, its policy and its flag in one guarded transaction ---------


@pytest.fixture
def everyone_acl(monkeypatch: pytest.MonkeyPatch) -> MemoryStoredFileOwnership:
    """``jq/acl`` recorded as ``x``'s stored file shared with everyone, access control on."""
    set_ownership_gate(monkeypatch, enable=True)
    staged = MemoryStoredFileOwnership()
    staged.own("jq/acl", "x", visibility="shared", shared_with="*")
    return staged


async def test_a_restore_whose_hold_s_release_raises_after_its_commit_reports_the_principal_and_logs_the_fault(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    recorder: _Recorder,
    pg: FakeAccessControlPg,
    everyone_acl: MemoryStoredFileOwnership,
) -> None:
    install_stored_file_ownership(monkeypatch, FailingHolds(everyone_acl, "exit"))
    entry = {**_gated_principal("p-gated"), "disabled": True}

    report = await ac_backup.import_access_control({"principals": [entry]}, "skip")

    assert (report.created, report.errors) == (1, [])
    assert FailingHolds.EXIT_ERROR in caplog.text
    assert pg.principal("p-gated")["disabled"] is True
    assert pg.policy_body("p-gated") == {
        "scopes": ["*"],
        "policy_data": {"disabled": True},
        "condition": {"id": "jq/acl"},
    }
    assert await _bumps_of(recorder) == 1


async def test_a_restore_whose_policy_the_hold_refuses_reports_it_and_leaves_nothing_and_no_bump(
    monkeypatch: pytest.MonkeyPatch, recorder: _Recorder, pg: FakeAccessControlPg
) -> None:
    set_ownership_gate(monkeypatch, enable=True)
    private = MemoryStoredFileOwnership()
    private.own("jq/acl", "x")
    install_stored_file_ownership(monkeypatch, private)

    report = await ac_backup.import_access_control({"principals": [_gated_principal("p-gated")]}, "skip")

    assert report.errors == [
        "principal 'p-gated': principal p-gated names file jq/acl, which is not shared with everyone"
    ]
    assert pg.principal("p-gated") is None
    assert pg.policy("p-gated") is None
    assert await _bumps_of(recorder) == 0


async def test_a_restore_of_a_principal_with_no_archived_policy_writes_the_default_policy_and_bumps_once(
    recorder: _Recorder, pg: FakeAccessControlPg
) -> None:
    entry = {**_principal_entry("p-bare"), "policy": None}

    report = await ac_backup.import_access_control({"principals": [entry]}, "skip")

    assert report.errors == []
    assert pg.principal("p-bare") is not None
    assert pg.policy_body("p-bare") == dict(ac_backup.DEFAULT_POLICY_BODY)
    assert await _bumps_of(recorder) == 1


async def test_a_disabled_restore_sets_the_row_and_the_projection(recorder: _Recorder, pg: FakeAccessControlPg) -> None:
    report = await ac_backup.import_access_control({"principals": [_principal_entry("p-off", disabled=True)]}, "skip")

    assert report.errors == []
    assert pg.principal("p-off")["disabled"] is True
    assert pg.policy_body("p-off")["policy_data"] == {"disabled": True}
    assert await _bumps_of(recorder) == 1


async def test_a_restore_whose_flag_write_raises_leaves_neither_its_row_nor_its_policy(
    monkeypatch: pytest.MonkeyPatch, recorder: _Recorder, pg: FakeAccessControlPg
) -> None:
    async def flag_fails(self: Any, user_id: str, disabled: bool) -> dict[str, Any]:
        raise ConnectionError("the flag could not be written")

    monkeypatch.setattr(PrincipalGuard, "set_disabled", flag_fails)

    with pytest.raises(ConnectionError, match="could not be written"):
        await ac_backup.import_access_control({"principals": [_principal_entry("p-off", disabled=True)]}, "skip")

    assert pg.principal("p-off") is None
    assert pg.policy("p-off") is None
    assert await _bumps_of(recorder) == 0
