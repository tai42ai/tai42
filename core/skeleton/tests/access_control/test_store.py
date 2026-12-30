"""Behavior of :class:`PostgresAccessControlStore` against a stateful fake Postgres.

Covers every policy-store op — scope/route CRUD, the scope-strip cascade, the
public-marker semantics (public excluded from scope enumeration, ``remove_scope``
of the marker rejected, backup round-trips public mappings), the
cascade return shapes, policy body read/restore, and the OIDC-subject case
(identifiers with ``:``/``@``/unicode round-trip, since Postgres identities are
parameterized column values, not key-name fragments). Concurrency is proven by
transaction isolation (a fault mid-cascade rolls the whole mutation back), not a
watched set.
"""

from __future__ import annotations

import pytest
from psycopg.errors import UniqueViolation
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM

from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.access_control.store import (
    KEEP_PATTERN,
    RouteChange,
    access_control_store,
    public_route,
    scope_route,
)

from .conftest import FakeAccessControlPg

STORE = access_control_store
PUBLIC = access_control_settings().public_resource_id


# -- route / scope CRUD ------------------------------------------------------


async def test_a_placed_route_is_enumerated(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/a")])
    assert await STORE().get_all_existing_scopes() == {"/a": "scope-a"}
    assert pg.route("/a")["scope_id"] == "scope-a"


async def test_the_scope_enumeration_is_ordered_by_url(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/b")])
    await STORE().place_routes([scope_route("scope-a", "/a")])
    assert list(await STORE().get_all_existing_scopes()) == ["/a", "/b"]


async def test_public_route_excluded_from_scope_enumeration(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/a")])
    await STORE().place_routes([scope_route(PUBLIC, "/open")])
    # The public marker names no scope, so a public route is filtered out of the
    # scope enumeration but present in the full route mapping a backup needs.
    assert await STORE().get_all_existing_scopes() == {"/a": "scope-a"}
    assert await STORE().get_all_route_mappings() == {"/a": "scope-a", "/open": PUBLIC}


@pytest.mark.parametrize(
    ("written", "stored"),
    [
        ("/a/", "/a"),
        ("/a%20b", "/a b"),
        ("//a//b", "/a/b"),
        ("/a/./b", "/a/b"),
        ("/a/x/../b", "/a/b"),
    ],
)
async def test_add_url_stores_the_canonical_form(pg: FakeAccessControlPg, written: str, stored: str) -> None:
    await STORE().place_routes([scope_route("scope-a", written)])
    assert [row["url"] for row in pg.routes] == [stored]
    assert await STORE().fetch_route(stored) == "scope-a"


@pytest.mark.parametrize("url", ["/a%00b", "/a\\b"])
async def test_route_writers_refuse_a_url_with_no_canonical_form(pg: FakeAccessControlPg, url: str) -> None:
    from tai42_skeleton.access_control.path_canon import MalformedPathError

    with pytest.raises(MalformedPathError):
        await STORE().place_routes([scope_route("scope-a", url)])
    with pytest.raises(MalformedPathError):
        await STORE().place_routes([public_route(url)])
    with pytest.raises(MalformedPathError):
        await STORE().remove_url_from_scope(url)
    with pytest.raises(MalformedPathError):
        await STORE().unpin_public_route(url)
    assert pg.routes == []


async def test_remove_and_unpin_address_a_row_by_any_spelling_of_its_canonical_url(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/a/b")])
    assert await STORE().remove_url_from_scope("/a/./b/") is not None
    await STORE().place_routes([public_route("/open")])
    assert await STORE().unpin_public_route("//open/") is True
    assert pg.routes == []


async def test_add_url_with_pattern_registers_dynamic_pattern(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/events/{id}", pattern=r"/events/\d+")])
    assert await STORE().get_all_existing_patterns() == {"/events/{id}": r"/events/\d+"}
    assert await STORE().fetch_dynamic_patterns() == [(r"/events/\d+", "/events/{id}")]


async def test_dynamic_patterns_answer_every_row_of_one_pattern_by_url(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/events/{id}", pattern=r"/events/\d+")])
    await STORE().place_routes([public_route("/events/{event}", pattern=r"/events/\d+")])
    assert await STORE().fetch_dynamic_patterns() == [
        (r"/events/\d+", "/events/{event}"),
        (r"/events/\d+", "/events/{id}"),
    ]


async def test_repoint_url_replaces_scope_and_pattern(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/x", pattern=r"/x/\d+")])
    await STORE().place_routes([scope_route("scope-b", "/x")])
    # The upsert replaces both the scope and the (now dropped) pattern — no orphan.
    assert pg.route("/x")["scope_id"] == "scope-b"
    assert pg.route("/x")["pattern"] is None
    assert await STORE().get_all_existing_scopes() == {"/x": "scope-b"}
    assert await STORE().get_all_existing_patterns() == {}


async def test_a_repoint_told_to_keep_the_pattern_moves_the_url_with_it(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/x", pattern=r"/x/\d+")])
    await STORE().place_routes([scope_route("scope-b", "/x", pattern=KEEP_PATTERN)])
    assert pg.route("/x")["scope_id"] == "scope-b"
    assert await STORE().get_all_existing_patterns() == {"/x": r"/x/\d+"}


async def test_a_kept_pattern_of_a_url_with_no_row_is_none(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/new", KEEP_PATTERN)])
    assert pg.route("/new")["scope_id"] == "scope-a"
    assert pg.route("/new")["pattern"] is None


async def test_fetch_route_unknown_is_none(pg: FakeAccessControlPg) -> None:
    assert await STORE().fetch_route("/nope") is None


# -- remove_url_from_scope ---------------------------------------------------


async def test_remove_unmapped_url_answers_none(pg: FakeAccessControlPg) -> None:
    assert await STORE().remove_url_from_scope("/ghost") is None


async def test_remove_url_cascades_scope_out_of_token_policies(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/a")])
    pg.add_policy("u1", scopes=["scope-a", "keep"])
    # The scope lost its last url, so it is stripped from every token that held it,
    # and the committed body is returned for the caller's version record.
    assert await STORE().remove_url_from_scope("/a") == RouteChange(
        emptied_scopes=("scope-a",),
        rewritten={"u1": {"scopes": ["keep"], "policy_data": {}, "condition": None}},
    )
    assert pg.policy("u1")["scopes"] == ["keep"]


async def test_remove_url_keeps_scope_with_remaining_urls(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/a")])
    await STORE().place_routes([scope_route("scope-a", "/b")])
    pg.add_policy("u1", scopes=["scope-a"])
    # The scope still has /b, so no cascade fires and the token keeps the scope.
    assert await STORE().remove_url_from_scope("/a") == RouteChange()
    assert pg.policy("u1")["scopes"] == ["scope-a"]


async def test_a_scope_route_rejects_the_universal_scope_and_writes_nothing(pg: FakeAccessControlPg) -> None:
    # A route mapped to "*" would let removing its last url cascade "*" out of every admin's grant.
    pg.add_policy("admin", scopes=["*"])
    with pytest.raises(ValueError, match="universal grant"):
        await STORE().place_routes([scope_route("*", "/x")])
    assert pg.routes == []
    assert pg.policy("admin")["scopes"] == ["*"]


async def test_remove_public_url_skips_cascade(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route(PUBLIC, "/open")])
    pg.add_policy("u1", scopes=[PUBLIC])
    assert await STORE().remove_url_from_scope("/open") == RouteChange()
    # A public url owns no scope, so no token policy is touched.
    assert pg.policy("u1")["scopes"] == [PUBLIC]


# -- a scope a route write leaves with no address ----------------------------


async def test_a_url_mapped_elsewhere_strips_the_scope_it_emptied(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/a")])
    pg.add_policy("u1", scopes=["scope-a", "keep"])
    pg.add_policy("u2", scopes=["keep"])
    change = await STORE().place_routes([scope_route("scope-b", "/a")])
    assert pg.policy("u1")["scopes"] == ["keep"]
    assert change == RouteChange(
        emptied_scopes=("scope-a",),
        rewritten={"u1": {"scopes": ["keep"], "policy_data": {}, "condition": None}},
    )


async def test_a_url_pinned_public_strips_the_scope_it_emptied(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/a")])
    pg.add_policy("u1", scopes=["scope-a", "keep"])
    change = await STORE().place_routes([public_route("/a")])
    assert pg.policy("u1")["scopes"] == ["keep"]
    assert change.emptied_scopes == ("scope-a",)
    assert list(change.rewritten) == ["u1"]


async def test_a_scope_with_an_address_left_keeps_its_keys_when_a_url_moves(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/a")])
    await STORE().place_routes([scope_route("scope-a", "/b")])
    pg.add_policy("u1", scopes=["scope-a"])
    assert await STORE().place_routes([scope_route("scope-b", "/a")]) == RouteChange()
    assert pg.policy("u1")["scopes"] == ["scope-a"]


async def test_a_url_mapped_again_to_its_own_scope_empties_nothing(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/a")])
    pg.add_policy("u1", scopes=["scope-a"])
    assert await STORE().place_routes([scope_route("scope-a", "/a", pattern="/a/.*")]) == RouteChange()
    assert pg.route("/a")["pattern"] == "/a/.*"
    assert pg.policy("u1")["scopes"] == ["scope-a"]


async def test_an_emptied_scope_no_key_held_is_answered_with_nothing_rewritten(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/a")])
    assert await STORE().place_routes([scope_route("scope-b", "/a")]) == RouteChange(emptied_scopes=("scope-a",))


async def test_a_public_url_mapped_to_a_scope_empties_no_scope(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([public_route("/a")])
    pg.add_policy("u1", scopes=[PUBLIC])
    assert await STORE().place_routes([scope_route("scope-a", "/a")]) == RouteChange()
    assert pg.policy("u1")["scopes"] == [PUBLIC]


async def test_routes_placed_together_strip_only_a_scope_the_whole_change_emptied(pg: FakeAccessControlPg) -> None:
    pg.add_route("/a", "moved")
    pg.add_route("/b", "gone-1")
    pg.add_route("/c", "gone-2")
    pg.add_policy("u1", scopes=["moved", "gone-1", "gone-2"])
    change = await STORE().place_routes(
        [
            scope_route("other", "/a"),
            public_route("/b"),
            scope_route("other", "/c"),
            scope_route("moved", "/d", "/d/.*"),
        ]
    )
    # ``moved`` changed its address, so the key keeps it; the two emptied scopes leave the key in one rewrite.
    assert change == RouteChange(
        emptied_scopes=("gone-1", "gone-2"),
        rewritten={"u1": {"scopes": ["moved"], "policy_data": {}, "condition": None}},
    )
    assert await STORE().get_all_route_mappings() == {"/a": "other", "/b": PUBLIC, "/c": "other", "/d": "moved"}
    assert await STORE().get_all_existing_patterns() == {"/d": "/d/.*"}


async def test_a_fault_in_the_strip_leaves_the_url_where_it_was(pg: FakeAccessControlPg) -> None:
    pg.add_route("/a", "scope-a")
    pg.add_policy("u1", scopes=["scope-a"])
    pg.fault = ("UPDATE access_control_policies SET scopes = array_remove", RuntimeError("pg down"))
    with pytest.raises(RuntimeError, match="pg down"):
        await STORE().place_routes([scope_route("scope-b", "/a")])
    assert pg.route("/a")["scope_id"] == "scope-a"
    assert pg.policy("u1")["scopes"] == ["scope-a"]


# -- public route pins -------------------------------------------------------


async def test_a_public_pin_writes_marker(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([public_route("/open")])
    assert pg.route("/open")["scope_id"] == PUBLIC
    # No scope-membership row for the marker — it is not a scope.
    assert await STORE().get_all_existing_scopes() == {}
    assert await STORE().get_public_route_pins() == ["/open"]


async def test_a_public_pin_repoints_off_scope_and_clears_pattern(pg: FakeAccessControlPg) -> None:
    # A previously scope-mapped url (with a dynamic pattern) is re-pointed OFF its
    # scope to the marker, and its prior pattern is cleared by the same upsert.
    await STORE().place_routes([scope_route("scope-a", "/x", pattern=r"/x/\d+")])
    await STORE().place_routes([public_route("/x")])
    assert pg.route("/x")["scope_id"] == PUBLIC
    assert pg.route("/x")["pattern"] is None
    assert await STORE().get_all_existing_scopes() == {}
    assert await STORE().get_public_route_pins() == ["/x"]


async def test_a_public_pin_told_to_keep_the_pattern_keeps_it(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/x", pattern=r"/x/\d+")])
    await STORE().place_routes([public_route("/x", KEEP_PATTERN)])
    assert pg.route("/x")["scope_id"] == PUBLIC
    assert await STORE().get_all_existing_patterns() == {"/x": r"/x/\d+"}


async def test_a_public_pin_with_pattern_registers_it(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([public_route("/events/{id}", pattern=r"/events/\d+")])
    assert pg.route("/events/{id}")["scope_id"] == PUBLIC
    assert await STORE().fetch_dynamic_patterns() == [(r"/events/\d+", "/events/{id}")]


async def test_a_public_pin_stores_the_canonical_form(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([public_route("//open/./x/")])
    assert pg.route("/open/x") is not None
    assert await STORE().get_public_route_pins() == ["/open/x"]


async def test_a_public_pin_rejects_a_reserved_prefix_reached_through_dot_segments(
    pg: FakeAccessControlPg,
) -> None:
    # The reserved-prefix test runs on the canonical url, so a spelling that only resolves
    # under the control plane after its dot segments are removed is refused too.
    with pytest.raises(ValueError, match="reserved"):
        await STORE().place_routes([public_route("/api/x/../auth/api-keys")])
    assert pg.routes == []


async def test_a_public_pin_rejects_reserved_management_prefix(pg: FakeAccessControlPg) -> None:
    # The control plane must not be pinnable public. The sole public-pin writer rejects
    # a reserved-prefix url loudly and writes nothing — the invariant holds for every
    # caller (router, backup restore), not just the HTTP door.
    with pytest.raises(ValueError, match="reserved"):
        await STORE().place_routes([public_route("/api/auth/api-keys")])
    with pytest.raises(ValueError, match="reserved"):
        await STORE().place_routes([public_route("/api/auth")])
    assert pg.routes == []
    # A sibling prefix that only shares a string boundary is NOT reserved.
    await STORE().place_routes([public_route("/api/authorized")])
    assert await STORE().get_public_route_pins() == ["/api/authorized"]


async def test_get_public_route_pins_returns_only_marker_urls_sorted(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/a")])
    await STORE().place_routes([public_route("/z")])
    await STORE().place_routes([public_route("/m")])
    assert await STORE().get_public_route_pins() == ["/m", "/z"]
    # Public pins are excluded from scope enumeration but present in the full mapping.
    assert await STORE().get_all_existing_scopes() == {"/a": "scope-a"}
    assert await STORE().get_all_route_mappings() == {"/a": "scope-a", "/m": PUBLIC, "/z": PUBLIC}


async def test_get_public_route_pins_empty(pg: FakeAccessControlPg) -> None:
    assert await STORE().get_public_route_pins() == []


async def test_unpin_public_route_removes_route_and_pattern(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([public_route("/open", pattern=r"/open/\d+")])
    assert await STORE().unpin_public_route("/open") is True
    assert pg.route("/open") is None
    assert await STORE().get_public_route_pins() == []
    assert await STORE().fetch_dynamic_patterns() == []


async def test_unpin_scope_mapped_url_is_false_and_leaves_scope_row(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/a")])
    assert await STORE().unpin_public_route("/a") is False
    # A scope-mapped url is not unpinnable through this path; its row is untouched.
    assert pg.route("/a")["scope_id"] == "scope-a"


async def test_unpin_absent_url_is_false(pg: FakeAccessControlPg) -> None:
    assert await STORE().unpin_public_route("/ghost") is False


async def test_remove_url_from_scope_on_marker_deletes_route_only(pg: FakeAccessControlPg) -> None:
    # The generic DELETE door on a marker-valued url is a single guarded delete:
    # the mapping existed and emptied no scope, the route row gone, and every
    # scope row / policy untouched.
    await STORE().place_routes([public_route("/open")])
    pg.add_policy("u1", scopes=[PUBLIC])
    assert await STORE().remove_url_from_scope("/open") == RouteChange()
    assert pg.route("/open") is None
    assert pg.policy("u1")["scopes"] == [PUBLIC]


# -- remove_scope ------------------------------------------------------------


async def test_remove_scope_rejects_public_marker(pg: FakeAccessControlPg) -> None:
    with pytest.raises(ValueError, match="public marker"):
        await STORE().remove_scope(PUBLIC)


async def test_remove_scope_rejects_the_universal_scope_and_writes_nothing(pg: FakeAccessControlPg) -> None:
    pg.add_policy("admin", scopes=["*"])
    pg.add_policy("holder", scopes=["*"], condition={"content": "true", "id": None, "kwargs": {}})
    with pytest.raises(ValueError, match="universal grant"):
        await STORE().remove_scope("*")
    assert pg.policy("admin")["scopes"] == ["*"]
    assert pg.policy("holder")["scopes"] == ["*"]


async def test_remove_scope_strips_policies_and_returns_count(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("scope-a", "/a")])
    await STORE().place_routes([scope_route("scope-a", "/b")])
    pg.add_policy("u1", scopes=["scope-a", "other"])
    deleted, affected = await STORE().remove_scope("scope-a")
    # 2 route rows deleted + 1 policy stripped.
    assert deleted == 3
    assert affected == {"u1": {"scopes": ["other"], "policy_data": {}, "condition": None}}
    assert pg.policy("u1")["scopes"] == ["other"]
    assert pg.scope_urls("scope-a") == set()


async def test_remove_unknown_scope_returns_zero(pg: FakeAccessControlPg) -> None:
    deleted, affected = await STORE().remove_scope("nope")
    assert deleted == 0
    assert affected == {}


async def test_remove_scope_inconsistent_state_reports_mutation(pg: FakeAccessControlPg) -> None:
    # A scope referenced by a token but with NO url mapping still strips the
    # reference, so the count is non-zero and the caller treats it as found.
    pg.add_policy("u1", scopes=["scope-a"])
    deleted, affected = await STORE().remove_scope("scope-a")
    assert deleted == 1
    assert affected == {"u1": {"scopes": [], "policy_data": {}, "condition": None}}


# -- policy body read / write ------------------------------------------------


async def test_get_policy_body_reads_stored_policy(pg: FakeAccessControlPg) -> None:
    pg.add_policy("u1", scopes=["admin"], policy_data={"plan_limit": 100}, condition={"content": ".x", "kwargs": {}})
    assert await STORE().get_policy_body("u1") == {
        "scopes": ["admin"],
        "policy_data": {"plan_limit": 100},
        "condition": {"content": ".x", "kwargs": {}},
    }


async def test_get_policy_body_unknown_user_is_none(pg: FakeAccessControlPg) -> None:
    assert await STORE().get_policy_body("missing") is None


async def test_create_policy_writes_row(pg: FakeAccessControlPg) -> None:
    pg.add_route("/s", "s")  # the granted scope must have a live route
    body = await STORE().create_policy("u1", ["s"], {"k": 1}, {"content": ".c", "id": None, "kwargs": {"a": 2}})
    assert body == {
        "scopes": ["s"],
        "policy_data": {"k": 1},
        "condition": {"content": ".c", "id": None, "kwargs": {"a": 2}},
    }
    assert await STORE().get_policy_body("u1") == body


async def test_create_policy_duplicate_user_raises(pg: FakeAccessControlPg) -> None:
    await STORE().create_policy("u1", [])
    with pytest.raises(UniqueViolation):
        await STORE().create_policy("u1", [])


async def test_create_policy_rejects_unrouted_scope(pg: FakeAccessControlPg) -> None:
    # A minted key cannot be granted a scope with no live route — the grant-side
    # lock-and-validate rejects it (mirroring the edit path) and writes no row.
    with pytest.raises(ValueError, match="does not exist"):
        await STORE().create_policy("u1", ["ghost"])
    assert await STORE().get_policy_body("u1") is None


async def test_wildcard_scope_exempt_from_route_validation(pg: FakeAccessControlPg) -> None:
    # The universal ``"*"`` is the read-side wildcard, not a concrete route scope, so
    # it is exempt from route validation on both the create and update write paths.
    await STORE().create_policy("u1", ["*"])
    assert await STORE().get_policy_body("u1") is not None
    assert await STORE().update_policy_fields("u1", {"scopes": ["*"]}) is not None


async def test_wildcard_mixed_with_unrouted_scope_still_raises(pg: FakeAccessControlPg) -> None:
    # ``"*"`` is exempt, but every OTHER scope in the list is still validated: a bogus
    # concrete scope alongside the wildcard is rejected and no row is written.
    with pytest.raises(ValueError, match="does not exist"):
        await STORE().create_policy("u1", ["*", "ghost"])
    assert await STORE().get_policy_body("u1") is None


async def test_empty_policy_drops_every_right_and_keeps_the_owner_and_the_fingerprint(pg: FakeAccessControlPg) -> None:
    anchors = {KEY_FINGERPRINT_CLAIM: "fp", OWNER_USER_ID_CLAIM: "owner"}
    pg.add_policy("u1", scopes=["*"], policy_data={"tier": "x", **anchors}, condition={"content": "true"})
    emptied = {"scopes": [], "policy_data": anchors, "condition": None}
    assert await STORE().empty_policy("u1") == emptied
    assert pg.policy_body("u1") == emptied


async def test_empty_policy_of_an_unknown_user_writes_nothing(pg: FakeAccessControlPg) -> None:
    assert await STORE().empty_policy("ghost") is None
    assert pg.policies == []


async def test_delete_policy(pg: FakeAccessControlPg) -> None:
    pg.add_policy("u1")
    assert await STORE().delete_policy("u1", fingerprint=None) is True
    assert await STORE().delete_policy("u1", fingerprint=None) is False


async def test_delete_policy_deletes_only_the_row_of_the_named_key(pg: FakeAccessControlPg) -> None:
    pg.add_policy("u1", policy_data={KEY_FINGERPRINT_CLAIM: "new"})
    assert await STORE().delete_policy("u1", fingerprint="old") is False
    assert await STORE().delete_policy("u1", fingerprint=None) is False
    assert await STORE().delete_policy("u1", fingerprint="new") is True
    assert pg.policies == []


# -- update_policy_fields (the policy half of edit) --------------------------


async def test_update_scopes_only_preserves_other_fields(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("s2", "/b")])
    pg.add_policy("u1", scopes=["s1"], policy_data={"k": 1}, condition={"content": ".c", "kwargs": {}})
    body = await STORE().update_policy_fields("u1", {"scopes": ["s2"]})
    assert body == {
        "scopes": ["s2"],
        "policy_data": {"k": 1},
        "condition": {"content": ".c", "kwargs": {}},
    }


async def test_update_explicit_clear(pg: FakeAccessControlPg) -> None:
    pg.add_policy("u1", scopes=["s1"], policy_data={"k": 1}, condition={"content": ".c", "kwargs": {}})
    body = await STORE().update_policy_fields("u1", {"policy_data": None, "condition": None})
    assert body is not None
    assert body["policy_data"] == {}
    assert body["condition"] is None
    assert body["scopes"] == ["s1"]


async def test_update_forces_live_fingerprint_over_a_client_supplied_one(pg: FakeAccessControlPg) -> None:
    # The fingerprint is server-owned: an edit carries the stored one forward and drops any
    # client value, so it can never rewrite the anchor a fire resolves against.
    pg.add_policy("u1", scopes=["s1"], policy_data={"k": 1, KEY_FINGERPRINT_CLAIM: "live"})
    body = await STORE().update_policy_fields("u1", {"policy_data": {"k": 2, KEY_FINGERPRINT_CLAIM: "forged"}})
    assert body is not None
    assert body["policy_data"] == {"k": 2, KEY_FINGERPRINT_CLAIM: "live"}


async def test_update_onto_never_minted_row_drops_a_client_supplied_fingerprint(pg: FakeAccessControlPg) -> None:
    # A row provisioned without a mint stays without a fingerprint, so a client edit cannot
    # forge one that would resurrect a stale binding.
    pg.add_policy("u1", scopes=["s1"], policy_data={"k": 1})
    body = await STORE().update_policy_fields("u1", {"policy_data": {"k": 2, KEY_FINGERPRINT_CLAIM: "forged"}})
    assert body is not None
    assert KEY_FINGERPRINT_CLAIM not in body["policy_data"]
    assert body["policy_data"] == {"k": 2}


async def test_update_unknown_user_returns_none(pg: FakeAccessControlPg) -> None:
    assert await STORE().update_policy_fields("missing", {"condition": ".c"}) is None


async def test_update_rejects_unknown_scope(pg: FakeAccessControlPg) -> None:
    pg.add_policy("u1", scopes=[])
    with pytest.raises(ValueError, match="does not exist"):
        await STORE().update_policy_fields("u1", {"scopes": ["ghost"]})


# -- restore_policy_body -----------------------------------------------------


async def test_restore_policy_body_writes_body(pg: FakeAccessControlPg) -> None:
    pg.add_policy("u1", scopes=["old"])
    body = {
        "scopes": ["new"],
        "policy_data": {"k": 1},
        "condition": {"content": ".c", "id": None, "kwargs": {}},
    }
    restored = await STORE().restore_policy_body("u1", body)
    assert restored == body
    assert pg.policy("u1")["scopes"] == ["new"]


async def test_restore_policy_body_unknown_user_returns_none(pg: FakeAccessControlPg) -> None:
    assert await STORE().restore_policy_body("missing", {"scopes": []}) is None


async def test_restore_does_not_revalidate_scopes(pg: FakeAccessControlPg) -> None:
    # A historical body restores verbatim even if a scope's route was removed after
    # the version was saved (unlike an edit, which re-validates).
    pg.add_policy("u1", scopes=[])
    restored = await STORE().restore_policy_body("u1", {"scopes": ["route-less-scope"]})
    assert restored is not None
    assert pg.policy("u1")["scopes"] == ["route-less-scope"]


# -- OIDC-subject identifiers (charset allowlist dropped for Postgres) --------


@pytest.mark.parametrize("user_id", ["auth0|abc:123", "user@example.com", "naïve-Ünïcode"])
async def test_oidc_subject_round_trips(pg: FakeAccessControlPg, user_id: str) -> None:
    # Postgres identities are parameterized column values, so a subject containing
    # ``:``/``@``/unicode works natively — no charset guard rejects it.
    pg.add_route("/s", "s")  # the granted scope must have a live route
    await STORE().create_policy(user_id, ["s"])
    assert await STORE().get_policy_body(user_id) is not None
    body = await STORE().get_policy_body(user_id)
    assert body is not None
    assert body["scopes"] == ["s"]


async def test_scope_id_with_metacharacters_round_trips(pg: FakeAccessControlPg) -> None:
    await STORE().place_routes([scope_route("team:read@x", "/a")])
    assert await STORE().get_all_existing_scopes() == {"/a": "team:read@x"}
    assert await STORE().fetch_route("/a") == "team:read@x"


# -- transaction isolation / atomicity (no watched set) ----------------------


async def test_remove_scope_cascade_is_atomic_on_fault(pg: FakeAccessControlPg) -> None:
    # A fault mid-cascade rolls the WHOLE mutation back: the route delete that ran
    # first is undone, so the scope survives intact rather than being half-removed.
    await STORE().place_routes([scope_route("scope-a", "/a")])
    pg.add_policy("u1", scopes=["scope-a"])
    pg.fault = ("UPDATE access_control_policies SET scopes = array_remove", RuntimeError("boom"))
    with pytest.raises(RuntimeError, match="boom"):
        await STORE().remove_scope("scope-a")
    assert pg.route("/a") is not None
    assert pg.policy("u1")["scopes"] == ["scope-a"]


async def test_grant_after_remove_is_fail_closed(pg: FakeAccessControlPg) -> None:
    # No reverse index: after a scope is removed, re-adding a route for the same
    # scope id leaves it referenced by NO policy (derived membership), so nobody is
    # authorized — fail-closed, never a corrupt index.
    await STORE().place_routes([scope_route("scope-a", "/a")])
    pg.add_policy("u1", scopes=["scope-a"])
    await STORE().remove_scope("scope-a")
    await STORE().place_routes([scope_route("scope-a", "/a-again")])
    assert await STORE().get_all_existing_scopes() == {"/a-again": "scope-a"}
    assert pg.policy("u1")["scopes"] == []
