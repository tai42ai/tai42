"""The ``webhooks`` import refusals: per-item malformations, the
token-free-evaluable rule at the import door, and old-shape / malformed envelopes."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM
from tai42_contract.hooks import HookParams
from tai42_kit.clients.redis_text import redis_text

from tai42_skeleton.app import instance
from tai42_skeleton.backup import webhooks_section
from tai42_skeleton.hooks import trigger_link_backup

from .._fakes.memory_storage import InMemoryTextStorage
from .conftest import _link_record

# -- per-item malformations ---------------------------------------------------


@pytest.mark.parametrize(
    "record",
    [
        {
            "name": "g",
            "topic": "t",
            "runs_as": None,
            "runs_as_fingerprint": None,
            "created_at": "2026-07-21T00:00:00+00:00",
            "expires_at": "garbage",
        },
        {
            "name": "g",
            "topic": "",
            "runs_as": None,
            "runs_as_fingerprint": None,
            "created_at": "2026-07-21T00:00:00+00:00",
            "expires_at": None,
        },
        # A link record naming no runs_as key has no bounded authority to fire under.
        {"name": "g", "topic": "t", "runs_as": "", "created_at": "2026-07-21T00:00:00+00:00", "expires_at": None},
        {"name": "g", "topic": "t", "created_at": "2026-07-21T00:00:00+00:00", "expires_at": None},
        {
            "name": "g",
            "topic": "t",
            "runs_as": None,
            "runs_as_fingerprint": None,
            "tool_kwargs": [1],
            "created_at": "2026-07-21T00:00:00+00:00",
            "expires_at": None,
        },
    ],
)
async def test_per_item_malformation_error_and_skipped_rest_proceeds(store, record) -> None:
    doc = {
        "hooks": [
            {
                "name": "h",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": None,
                "runs_as_fingerprint": None,
            }
        ],
        "trigger_links": [{"name": "g", "token_hash": "f" * 64, "record": record}],
        "topic_verifiers": {},
        "tombstones": [],
    }
    report = await webhooks_section._import_webhooks(doc)
    assert report.errors  # the malformed item is surfaced
    assert report.skipped == 1
    assert report.created == 1  # the hook still restored
    assert set(await store.manager.list_hooks()) == {"h"}


async def test_a_hook_and_a_link_record_breaking_their_models_are_reported_naming_the_rule_never_the_row(
    store,
) -> None:
    doc = {
        "hooks": [
            {"name": "h", "topic": "t", "target_kind": "tool", "target_name": "notify", "webhook_secret": "s3cr3t"}
        ],
        "trigger_links": [
            {
                "name": "g",
                "token_hash": "f" * 64,
                "record": {
                    "name": "g",
                    "topic": "t",
                    "runs_as": None,
                    "runs_as_fingerprint": None,
                    "tool_kwargs": "s3cr3t-kwargs",
                    "created_at": "2026-07-21T00:00:00+00:00",
                    "expires_at": None,
                },
            }
        ],
        "topic_verifiers": {},
        "tombstones": [],
    }
    report = await webhooks_section._import_webhooks(doc)
    hook_error, link_error = report.errors
    assert hook_error.startswith("hook 'h': ")
    assert link_error.startswith("trigger link 'g': invalid trigger link record: ")
    for error in (hook_error, link_error):
        assert "s3cr3t" not in error
        assert "input_value=" not in error
        assert "errors.pydantic.dev" not in error


async def test_a_topic_verifier_breaking_its_model_is_reported_naming_the_rule_never_the_binding(store) -> None:
    doc = {
        "hooks": [],
        "trigger_links": [],
        "topic_verifiers": {"t": {"verifier": "", "config": {"secret_env": "S3CR3T_ENV"}}},
        "tombstones": [],
    }
    report = await webhooks_section._import_webhooks(doc)
    assert report.errors == ["topic verifier 't': verifier: String should have at least 1 character"]
    assert report.skipped == 1
    assert await store.manager.get_topic_verifier("t") is None


async def test_import_with_access_control_off_rejects_a_keyed_row_per_record_and_restores_a_keyless_one(
    store,
) -> None:
    # With access control off the owner is the deployment, which holds no key: a row naming
    # one is refused PER RECORD with the write rule's text, never aborting the rest; a row
    # naming none restores and fires as the deployment.
    doc = {
        "hooks": [
            {
                "name": "keyed",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": "k-fire",
                "runs_as_fingerprint": "fp",
            },
            {"name": "keyless", "topic": "t", "owner": "deployment", "target_kind": "tool", "target_name": "notify"},
        ],
        "trigger_links": [
            {"name": "keyed-link", "token_hash": "a" * 64, "record": _link_record("keyed-link", "k-fire")},
            {
                "name": "keyless-link",
                "token_hash": "b" * 64,
                "record": {**_link_record("keyless-link", "k-fire"), "runs_as": None, "runs_as_fingerprint": None},
            },
        ],
        "topic_verifiers": {},
        "tombstones": [],
    }
    report = await webhooks_section._import_webhooks(doc)

    assert report.errors == [
        "hook 'keyed': runs_as names a key the owner does not hold",
        "trigger link 'keyed-link': runs_as names a key the owner does not hold",
    ]
    assert report.skipped == 2
    assert report.created == 2
    hooks = await store.manager.list_hooks()
    assert set(hooks) == {"keyless"}
    assert hooks["keyless"].runs_as is None
    assert hooks["keyless"].runs_as_fingerprint is None
    assert set(await trigger_link_backup.bound_hashes_by_name()) == {"keyless-link"}


async def test_non_string_name_or_hash_per_item_error_valid_entries_restored(store) -> None:
    # A JSON-valid but ill-typed triple (non-str name, non-str token_hash) must
    # become a per-item report error + skipped — never an uncaught TypeError that
    # aborts the whole import after the hook and earlier records were written.
    good = {
        "name": "good",
        "topic": "t",
        "runs_as": None,
        "runs_as_fingerprint": None,
        "require_api_key": False,
        "tool_kwargs": None,
        "owner": "deployment",
        "visibility": "private",
        "shared_with": None,
        "enabled": True,
        "created_at": "2026-07-21T00:00:00+00:00",
        "expires_at": None,
    }
    doc = {
        "hooks": [
            {
                "name": "h",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": None,
                "runs_as_fingerprint": None,
            }
        ],
        "trigger_links": [
            {"name": 123, "token_hash": "a" * 64, "record": {**good, "name": "x"}},
            {"name": "y", "token_hash": 456, "record": {**good, "name": "y"}},
            {"name": "good", "token_hash": "b" * 64, "record": good},
        ],
        "topic_verifiers": {},
        "tombstones": [],
    }
    report = await webhooks_section._import_webhooks(doc)
    assert len(report.errors) == 2  # both ill-typed rows surfaced per-item
    assert report.skipped == 2
    assert report.created == 2  # the hook + the one valid trigger link
    # The hook and the valid trigger link were restored despite the two bad rows.
    assert set(await store.manager.list_hooks()) == {"h"}
    assert store.settings.trigger_record_key("b" * 64) in store.redis._strings
    assert redis_text(store.redis._get_str(store.settings.trigger_name_key("good"))) == "b" * 64


async def test_non_string_tombstone_per_item_error_section_proceeds(store) -> None:
    # A JSON-valid but ill-typed tombstone entry (non-str) must become a per-item
    # report error + skipped — never an uncaught TypeError that aborts the whole
    # webhooks section after the hooks and earlier tombstones were written.
    good = {
        "name": "good",
        "topic": "t",
        "runs_as": None,
        "runs_as_fingerprint": None,
        "require_api_key": False,
        "tool_kwargs": None,
        "owner": "deployment",
        "visibility": "private",
        "shared_with": None,
        "enabled": True,
        "created_at": "2026-07-21T00:00:00+00:00",
        "expires_at": None,
    }
    doc = {
        "hooks": [
            {
                "name": "h",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": None,
                "runs_as_fingerprint": None,
            }
        ],
        "trigger_links": [{"name": "good", "token_hash": "b" * 64, "record": good}],
        "topic_verifiers": {},
        "tombstones": [123, "a" * 64],
    }
    report = await webhooks_section._import_webhooks(doc)
    # The bad tombstone is surfaced per-item and skipped; the section does NOT abort.
    assert len(report.errors) == 1
    assert report.skipped == 1
    assert report.created == 2  # the hook + the one valid trigger link
    # The hook, the valid trigger link, and the valid tombstone were all applied.
    assert set(await store.manager.list_hooks()) == {"h"}
    assert store.settings.trigger_record_key("b" * 64) in store.redis._strings
    assert store.redis._get_str(store.settings.trigger_tomb_key("a" * 64)) is not None


@pytest.mark.usefixtures("process_app_bound")
async def test_hook_with_non_compiling_jq_per_record_rest_restored(store) -> None:
    # An inline jq that does not compile is a bad RECORD: refused per hook, never an
    # abort that leaves earlier hooks written while the router reports nothing created.
    doc = {
        "hooks": [
            {
                "name": "broken",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": None,
                "runs_as_fingerprint": None,
                "start_expr": {"content": ".foo |"},
            },
            {
                "name": "sound",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": None,
                "runs_as_fingerprint": None,
            },
        ],
        "trigger_links": [],
        "topic_verifiers": {},
        "tombstones": [],
    }
    report = await webhooks_section._import_webhooks(doc)

    assert len(report.errors) == 1
    assert "broken" in report.errors[0]
    assert "start_expr is refused" in report.errors[0]
    assert report.skipped == 1
    assert report.created == 1
    assert set(await store.manager.list_hooks()) == {"sound"}


async def test_hook_naming_a_stored_id_the_store_lacks_per_record_rest_restored(store, monkeypatch) -> None:
    monkeypatch.setattr(instance.app._storage_registry, "_provider", InMemoryTextStorage({}))
    doc = {
        "hooks": [
            {
                "name": "h",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": None,
                "runs_as_fingerprint": None,
                "condition": {"id": "jq/gate"},
            },
            {
                "name": "sound",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": None,
                "runs_as_fingerprint": None,
            },
        ],
        "trigger_links": [],
        "topic_verifiers": {},
        "tombstones": [],
    }
    report = await webhooks_section._import_webhooks(doc)

    assert report.errors == ["hook 'h': stored id 'jq/gate' at condition is not a stored template"]
    assert report.skipped == 1
    assert report.created == 1
    assert set(await store.manager.list_hooks()) == {"sound"}


# -- the token-free-evaluable rule at the import door -------------------------

# Evaluable / unevaluable by a tokenless fire: under the reduced claim set any identity
# claim beyond ``.identity.owner_user_id`` is absent.
_EVALUABLE = '.sub != "banned"'
_UNEVALUABLE = '.identity.description == "ops"'


async def test_import_refuses_records_bound_to_a_key_no_fire_can_evaluate(store, policy_store) -> None:
    # BOTH import writers assert token-free-evaluability: a hook and a trigger link
    # naming an unevaluable key are each refused per record into ``errors``.
    policy_store.add_policy("k-blind", condition={"content": _UNEVALUABLE}, policy_data={KEY_FINGERPRINT_CLAIM: "fp"})
    policy_store.add_policy("k-fire", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "fp"})
    doc = {
        "hooks": [
            {
                "name": "blind",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": "k-blind",
                "runs_as_fingerprint": "fp",
            },
            {
                "name": "bound",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": "k-fire",
                "runs_as_fingerprint": "fp",
            },
        ],
        "trigger_links": [
            {"name": "blind", "token_hash": "a" * 64, "record": _link_record("blind", "k-blind")},
            {"name": "bound", "token_hash": "b" * 64, "record": _link_record("bound", "k-fire")},
        ],
        "topic_verifiers": {},
        "tombstones": [],
    }
    report = await webhooks_section._import_webhooks(doc)

    assert len(report.errors) == 2
    assert all("k-blind" in error and "unusable at a fire" in error for error in report.errors)
    assert report.skipped == 2
    assert report.created == 2  # the hook and the link bound to the evaluable key
    assert set(await store.manager.list_hooks()) == {"bound"}
    assert store.settings.trigger_record_key("a" * 64) not in store.redis._strings
    assert store.settings.trigger_record_key("b" * 64) in store.redis._strings


async def test_import_refuses_records_bound_to_a_key_with_no_policy_row(store, policy_store) -> None:
    # The EXISTENCE half of the gate: a key with no policy row passes the evaluable half
    # vacuously, so both writers must refuse it per record or store a dead record.
    policy_store.add_policy("k-fire", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "fp"})
    doc = {
        "hooks": [
            {
                "name": "ghost",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": "k-ghost",
                "runs_as_fingerprint": "fp",
            },
            {
                "name": "bound",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": "k-fire",
                "runs_as_fingerprint": "fp",
            },
        ],
        "trigger_links": [
            {"name": "ghost", "token_hash": "a" * 64, "record": _link_record("ghost", "k-ghost")},
            {"name": "bound", "token_hash": "b" * 64, "record": _link_record("bound", "k-fire")},
        ],
        "topic_verifiers": {},
        "tombstones": [],
    }
    report = await webhooks_section._import_webhooks(doc)

    assert len(report.errors) == 2
    assert all("k-ghost" in error and "has no policy" in error for error in report.errors)
    assert report.skipped == 2
    assert report.created == 2
    assert set(await store.manager.list_hooks()) == {"bound"}
    assert store.settings.trigger_record_key("a" * 64) not in store.redis._strings


async def test_import_refuses_a_record_whose_bound_fingerprint_no_longer_matches(store, policy_store) -> None:
    # A remint writes a fresh per-mint fingerprint: a record bound to the OLD one is
    # refused per record, so a stale record is never revived as the reminted key.
    policy_store.add_policy("svc", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "F2"})
    stale_link = _link_record("stale", "svc")
    stale_link["runs_as_fingerprint"] = "F1"
    fresh_link = _link_record("fresh", "svc")
    fresh_link["runs_as_fingerprint"] = "F2"
    doc = {
        "hooks": [
            {
                "name": "stale",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": "svc",
                "runs_as_fingerprint": "F1",
            },
            {
                "name": "fresh",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": "svc",
                "runs_as_fingerprint": "F2",
            },
        ],
        "trigger_links": [
            {"name": "stale", "token_hash": "a" * 64, "record": stale_link},
            {"name": "fresh", "token_hash": "b" * 64, "record": fresh_link},
        ],
        "topic_verifiers": {},
        "tombstones": [],
    }
    report = await webhooks_section._import_webhooks(doc)

    assert len(report.errors) == 2
    assert all("no longer matches the bound identity" in error for error in report.errors)
    assert report.skipped == 2
    assert report.created == 2  # the hook and the link carrying the current fingerprint
    assert set(await store.manager.list_hooks()) == {"fresh"}
    assert store.settings.trigger_record_key("a" * 64) not in store.redis._strings
    assert store.settings.trigger_record_key("b" * 64) in store.redis._strings


async def test_a_corrupt_stored_policy_fails_the_section_instead_of_blaming_the_record(store, policy_store) -> None:
    # A policy-store integrity fault is not a bad record: it propagates as the section's
    # own failure, not a per-hook rejection blaming an intact backup.
    policy_store.add_policy("k-corrupt", policy_data=[1])
    doc = {
        "hooks": [
            {
                "name": "h",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": "k-corrupt",
                "runs_as_fingerprint": "fp",
            }
        ],
        "trigger_links": [],
        "topic_verifiers": {},
        "tombstones": [],
    }
    with pytest.raises(ValidationError):
        await webhooks_section._import_webhooks(doc)

    assert await store.manager.list_hooks() == {}


async def test_one_runs_as_key_is_read_once_for_the_whole_import(store, policy_store) -> None:
    # Each DISTINCT runs_as key is asserted once, so the policy read and condition
    # render do not repeat per record.
    policy_store.add_policy("k-fire", condition={"content": _EVALUABLE}, policy_data={KEY_FINGERPRINT_CLAIM: "fp"})
    doc = {
        "hooks": [
            {
                "name": "h1",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": "k-fire",
                "runs_as_fingerprint": "fp",
            },
            {
                "name": "h2",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": "k-fire",
                "runs_as_fingerprint": "fp",
            },
        ],
        "trigger_links": [
            {"name": "l1", "token_hash": "a" * 64, "record": _link_record("l1", "k-fire")},
            {"name": "l2", "token_hash": "b" * 64, "record": _link_record("l2", "k-fire")},
        ],
        "topic_verifiers": {},
        "tombstones": [],
    }
    report = await webhooks_section._import_webhooks(doc)

    assert report.created == 4
    assert report.errors == []
    assert [text.content for text in policy_store.rendered] == [_EVALUABLE]


async def test_a_refused_key_is_read_once_and_refuses_every_record_naming_it(store, policy_store) -> None:
    # Caching the verdict must not merge the refusals: every record naming the unusable
    # key still gets its own error, off one read and one render.
    policy_store.add_policy("k-bad", condition={"content": _UNEVALUABLE}, policy_data={KEY_FINGERPRINT_CLAIM: "fp"})
    doc = {
        "hooks": [
            {
                "name": "h1",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": "k-bad",
                "runs_as_fingerprint": "fp",
            },
            {
                "name": "h2",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": "k-bad",
                "runs_as_fingerprint": "fp",
            },
        ],
        "trigger_links": [
            {"name": "l1", "token_hash": "a" * 64, "record": _link_record("l1", "k-bad")},
        ],
        "topic_verifiers": {},
        "tombstones": [],
    }
    report = await webhooks_section._import_webhooks(doc)

    assert report.created == 0
    assert len(report.errors) == 3
    assert all("unusable at a fire" in error for error in report.errors)
    assert [text.content for text in policy_store.rendered] == [_UNEVALUABLE]


async def test_keys_of_one_owner_read_the_owner_row_once_for_the_batch(store, policy_store) -> None:
    # The batch reads through the process's ONE enforcer, so the OWNER row two distinct execution
    # keys share is fetched once for the whole restore instead of once per key.
    owner_claim = {"owner_user_id": "acct", KEY_FINGERPRINT_CLAIM: "fp"}
    policy_store.add_policy("acct", scopes=["hooks"], condition={"content": _EVALUABLE})
    policy_store.add_policy("k-one", scopes=["hooks"], policy_data=owner_claim)
    policy_store.add_policy("k-two", scopes=["hooks"], policy_data=owner_claim)
    doc = {
        "hooks": [
            {
                "name": "h1",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": "k-one",
                "runs_as_fingerprint": "fp",
            },
            {
                "name": "h2",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": "k-two",
                "runs_as_fingerprint": "fp",
            },
        ],
        "topic_verifiers": {},
        "trigger_links": [],
        "tombstones": [],
    }
    report = await webhooks_section._import_webhooks(doc)

    assert report.created == 2
    assert report.errors == []
    selects = [sql for sql in policy_store.executed if sql.startswith("SELECT") and "access_control_policies" in sql]
    assert len(selects) == 3  # k-one, k-two, and the owner ONCE


async def test_a_tombstoned_record_skips_benignly_before_its_key_is_read(store, policy_store) -> None:
    # The tombstone check runs BEFORE the key assertion: a tombstoned record is a benign
    # skip, not an import error over something nothing can revive.
    policy_store.add_policy("k-blind", condition={"content": _UNEVALUABLE}, policy_data={KEY_FINGERPRINT_CLAIM: "fp"})
    doc = {
        "hooks": [],
        "trigger_links": [{"name": "dead", "token_hash": "a" * 64, "record": _link_record("dead", "k-blind")}],
        "topic_verifiers": {},
        "tombstones": ["a" * 64],
    }
    report = await webhooks_section._import_webhooks(doc)

    assert report.errors == []
    assert report.details["not_restored_links"] == [{"name": "dead", "reason": "revoked"}]
    assert (report.skipped, report.created) == (0, 0)
    assert policy_store.rendered == []
    assert store.settings.trigger_record_key("a" * 64) not in store.redis._strings


# -- malformed envelope ------------------------------------------------------


@pytest.mark.parametrize("payload", [[], "x", None])
async def test_non_envelope_payload_whole_section_refusal_zero_written(store, payload) -> None:
    await store.manager.register(
        HookParams(
            owner="deployment",
            name="pre",
            topic="t",
            target_kind="tool",
            target_name="notify",
            runs_as=None,
            runs_as_fingerprint=None,
        )
    )
    with pytest.raises(ValueError, match="must be an envelope dict"):
        await webhooks_section._import_webhooks(payload)
    assert set(await store.manager.list_hooks()) == {"pre"}


@pytest.mark.parametrize("missing", ["hooks", "topic_verifiers", "trigger_links", "tombstones"])
async def test_envelope_missing_key_raises(store, missing) -> None:
    doc = {"hooks": [], "topic_verifiers": {}, "trigger_links": [], "tombstones": []}
    del doc[missing]
    with pytest.raises(ValueError, match="missing the required"):
        await webhooks_section._import_webhooks(doc)


@pytest.mark.parametrize(("key", "value"), [("hooks", {}), ("tombstones", "x")])
async def test_envelope_non_list_key_whole_section_refusal_zero_written(store, key, value) -> None:
    # A hand-edited envelope with a NON-LIST value for a required key is a loud
    # whole-section refusal naming the key, BEFORE any write — never a silent
    # degrade (an empty dict iterating to nothing) or an ungraceful failure deeper in.
    await store.manager.register(
        HookParams(
            owner="deployment",
            name="pre",
            topic="t",
            target_kind="tool",
            target_name="notify",
            runs_as=None,
            runs_as_fingerprint=None,
        )
    )
    doc = {"hooks": [], "topic_verifiers": {}, "trigger_links": [], "tombstones": []}
    doc[key] = value
    with pytest.raises(ValueError, match=f"{key!r} must be a list"):
        await webhooks_section._import_webhooks(doc)
    # Zero keys written — the pre-existing hook is untouched.
    assert set(await store.manager.list_hooks()) == {"pre"}


async def test_envelope_non_mapping_topic_verifiers_whole_section_refusal_zero_written(store) -> None:
    # The bindings ride as a MAPPING; a hand-edited list is a loud whole-section
    # refusal before any write, exactly as a non-list required key is.
    await store.manager.register(
        HookParams(
            owner="deployment",
            name="pre",
            topic="t",
            target_kind="tool",
            target_name="notify",
            runs_as=None,
            runs_as_fingerprint=None,
        )
    )
    doc = {"hooks": [], "topic_verifiers": [], "trigger_links": [], "tombstones": []}
    with pytest.raises(ValueError, match="'topic_verifiers' must be a mapping"):
        await webhooks_section._import_webhooks(doc)
    assert set(await store.manager.list_hooks()) == {"pre"}


async def test_an_admin_s_restore_of_a_hook_naming_another_maker_s_private_file_restores_it(store, monkeypatch) -> None:
    from .._fakes.caller_identity import bound_caller_identity
    from .._fakes.stored_file_ownership import stage_another_makers_private_file

    stage_another_makers_private_file(monkeypatch, "x/gate")
    doc = {
        "hooks": [
            {
                "name": "h",
                "topic": "t",
                "owner": "deployment",
                "target_kind": "tool",
                "target_name": "notify",
                "runs_as": None,
                "runs_as_fingerprint": None,
                "condition": {"id": "x/gate"},
            },
        ],
        "trigger_links": [],
        "topic_verifiers": {},
        "tombstones": [],
    }
    with bound_caller_identity("root", is_admin=True):
        report = await webhooks_section._import_webhooks(doc)

    assert report.errors == []
    assert set(await store.manager.list_hooks()) == {"h"}
