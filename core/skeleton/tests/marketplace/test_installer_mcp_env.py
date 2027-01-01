"""The mcp-server install/update/uninstall env pipeline over faked seams.

An mcp-server install routes through the COMBINED env+manifest pipeline: the required
``!ENV`` values land in the env store in the same transaction that writes the
``{title, config}`` entry (never deferred). This pins:

* a missing required var → a typed :class:`InstallEnvError` naming the var + pointer;
* the happy combined transaction (values + entry land together);
* a manifest-persist failure leaves NO orphan env write of either kind (the
  installer-unwind deletes exactly the value keys this install wrote AND drops the marks
  it added to the ``TAI_ENV_SECRET_KEYS`` marks var, atop the pipeline's orphan
  contract);
* the unwind's env revert keeps every write another door landed meanwhile, and refuses
  loudly to revert a value key another door rewrote;
* an upgrade to a version adding a required var is refused unless supplied;
* uninstall LEAVES the stored env values and surfaces the orphaned vars via the notes.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, cast

import pytest
from tai42_contract.plugins import PluginSpec

from tai42_skeleton.config.service import OrphanEnvWriteError
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace.errors import InstallEnvError, InstallStateError, InstallUnwindError
from tai42_skeleton.marketplace.manifest_patch import apply_provides
from tai42_skeleton.operations._broadcast import FleetBroadcastError
from tai42_skeleton.settings.env_secret_marks import SECRET_MARKS_ENV_VAR, merge_secret_marks

from ._installer_env_fakes import Harness
from ._specs import make_resolved, make_spec


def _mcp_spec(*, version: str = "1.0.0", env: dict[str, str] | None = None) -> PluginSpec:
    mcp: dict[str, Any] = {"command": "pg-mcp-server"}
    if env is not None:
        mcp["env"] = env
    return PluginSpec.model_validate(
        {
            "spec_version": 1,
            "namespace": "tai42",
            "name": "pg-mcp",
            "package": "tai42-pg-mcp",
            "version": version,
            "description": "A managed Postgres MCP server.",
            "license": "Apache-2.0",
            "categories": ["dev"],
            "provides": [{"kind": "mcp-server", "name": "postgres", "mcp": mcp, "description": "d"}],
        }
    )


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GUARD_PG_PW", raising=False)
    monkeypatch.delenv("GUARD_PG_USER", raising=False)


async def test_install_missing_required_var_is_a_typed_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # With nothing supplied, the installer's early env pre-check (before any pip work)
    # fails loudly naming the required var, ahead of the pipeline's authoritative refusal.
    spec = _mcp_spec(env={"PGPASSWORD": "!ENV ${GUARD_PG_PW}"})
    h = Harness()
    h.registry.resolved = make_resolved(spec)
    with pytest.raises(InstallStateError, match="GUARD_PG_PW"):
        await h.installer().install(spec.ref)
    # Nothing persisted: no env key, no manifest entry, no attribution row.
    assert h.cm._env == {}
    assert h.cm._manifest.get("mcp", []) == []
    assert h.store.rows == {}


async def test_combined_transaction_lands_values_and_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _mcp_spec(env={"PGPASSWORD": "!ENV ${GUARD_PG_PW}"})
    h = Harness()
    h.registry.resolved = make_resolved(spec)
    result = await h.installer().install(spec.ref, env={"GUARD_PG_PW": "s3cret"}, secret_keys=["GUARD_PG_PW"])
    # The value landed in the env store, marked secret; the entry landed in the manifest.
    assert h.cm._env["GUARD_PG_PW"] == "s3cret"
    assert h.cm._env["TAI_ENV_SECRET_KEYS"] == "GUARD_PG_PW"
    assert h.cm._manifest["mcp"][0]["title"] == "postgres"
    assert h.store.rows[spec.ref].version == "1.0.0"
    assert any("mounted MCP server 'postgres'" in note for note in result["notes"])


async def test_env_accepted_when_all_markers_carry_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    # A marker with a DEFAULT (``!ENV ${VAR:x}``) is not REQUIRED, so required_env is empty —
    # but the spec still ACCEPTS env (a marker is present). Supplying env for that var is
    # written in one apply with the mcp entry.
    from tai42_kit.plugins import accepts_env, required_env_for_spec

    spec = _mcp_spec(env={"PGPASSWORD": "!ENV ${GUARD_PG_PW:x}"})
    assert list(required_env_for_spec(spec)) == []  # the marker's default makes it non-required
    assert accepts_env(spec) is True  # yet the spec accepts env (a marker is present)

    h = Harness()
    h.registry.resolved = make_resolved(spec)
    result = await h.installer().install(spec.ref, env={"GUARD_PG_PW": "supplied"}, secret_keys=["GUARD_PG_PW"])
    # The supplied value landed via the combined env+manifest route, marked
    # secret, alongside the mcp entry.
    assert h.cm._env["GUARD_PG_PW"] == "supplied"
    assert h.cm._env["TAI_ENV_SECRET_KEYS"] == "GUARD_PG_PW"
    assert h.cm._manifest["mcp"][0]["title"] == "postgres"
    assert any("mounted MCP server 'postgres'" in note for note in result["notes"])


async def test_manifest_persist_failure_leaves_no_orphan_env_write(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _mcp_spec(env={"PGPASSWORD": "!ENV ${GUARD_PG_PW}"})
    h = Harness()
    h.registry.resolved = make_resolved(spec)
    h.svc.fail_persist = True
    with pytest.raises(OrphanEnvWriteError):
        await h.installer().install(spec.ref, env={"GUARD_PG_PW": "s3cret"})
    # The pipeline leaves the env standing, but the installer-unwind deletes
    # exactly the keys THIS install wrote — no orphan remains at the installer layer.
    assert h.cm._env == {}
    assert h.store.rows == {}


async def test_persist_failure_restores_prior_secret_marks(monkeypatch: pytest.MonkeyPatch) -> None:
    # A secret_keys-bearing install whose manifest-persist FAILS must leave NO orphan of
    # either kind: the secret VALUE key deleted AND the TAI_ENV_SECRET_KEYS marks var back
    # to its PRIOR value — restoring an operator's OTHER marks, never leaving this install's
    # appended key standing.
    spec = _mcp_spec(env={"PGPASSWORD": "!ENV ${GUARD_PG_PW}"})
    h = Harness(env={"TAI_ENV_SECRET_KEYS": "OTHER_KEY"})
    h.registry.resolved = make_resolved(spec)
    h.svc.fail_persist = True
    with pytest.raises(OrphanEnvWriteError):
        await h.installer().install(spec.ref, env={"GUARD_PG_PW": "s3cret"}, secret_keys=["GUARD_PG_PW"])
    # The secret value key is gone; the marks var is back to exactly the operator's prior
    # mark (this install's appended GUARD_PG_PW is not left behind).
    assert h.cm._env == {"TAI_ENV_SECRET_KEYS": "OTHER_KEY"}
    assert h.store.rows == {}


async def test_persist_failure_deletes_marks_var_absent_before(monkeypatch: pytest.MonkeyPatch) -> None:
    # When TAI_ENV_SECRET_KEYS did not exist before the install, a persist failure deletes
    # the marks var this install created outright — no orphan marks var left standing.
    spec = _mcp_spec(env={"PGPASSWORD": "!ENV ${GUARD_PG_PW}"})
    h = Harness()
    h.registry.resolved = make_resolved(spec)
    h.svc.fail_persist = True
    with pytest.raises(OrphanEnvWriteError):
        await h.installer().install(spec.ref, env={"GUARD_PG_PW": "s3cret"}, secret_keys=["GUARD_PG_PW"])
    assert h.cm._env == {}
    assert h.store.rows == {}


async def test_persist_failure_restores_prior_store_value_not_this_installs(monkeypatch: pytest.MonkeyPatch) -> None:
    # Over-revert / data-loss guard: a supplied env key that ALREADY EXISTS in the config
    # store (value present, NOT in os.environ) and that this install merely OVERWRITES must,
    # on a manifest-persist failure, be restored to its PRIOR store value — never blind-
    # deleted (which would lose the operator's pre-existing value) and never left at this
    # install's value.
    spec = _mcp_spec(env={"PGPASSWORD": "!ENV ${GUARD_PG_PW}"})
    h = Harness(env={"GUARD_PG_PW": "prior-value"})
    h.registry.resolved = make_resolved(spec)
    h.svc.fail_persist = True
    with pytest.raises(OrphanEnvWriteError):
        await h.installer().install(spec.ref, env={"GUARD_PG_PW": "new-value"})
    # The operator's prior store value survives the unwind — not "", not "new-value".
    assert h.cm._env == {"GUARD_PG_PW": "prior-value"}
    assert h.store.rows == {}


def _the_reload_fails_after(h: Harness, another_door: Callable[[], Awaitable[object]]) -> None:
    """The install's change lands, ``another_door`` writes, then the change's propagation fails."""
    apply = h.svc.apply_env_and_change

    async def _apply(*args: Any, **kwargs: Any) -> Any:
        h.svc.apply_env_and_change = apply  # type: ignore[method-assign]
        result = await apply(*args, **kwargs)
        await another_door()
        raise FleetBroadcastError("reload_config", result.fleet, RuntimeError("reload failed"))

    h.svc.apply_env_and_change = _apply  # type: ignore[method-assign]


async def test_an_install_env_revert_keeps_a_secret_mark_another_door_appended(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _mcp_spec(env={"PGPASSWORD": "!ENV ${GUARD_PG_PW}"})
    h = Harness(env={"TAI_ENV_SECRET_KEYS": "OTHER_KEY"})
    h.registry.resolved = make_resolved(spec)

    async def _append_a_secret() -> None:
        marks = merge_secret_marks(h.cm.read_env().get(SECRET_MARKS_ENV_VAR), ["NEW_SECRET"])
        await h.svc.apply_env_change({"NEW_SECRET": "v", SECRET_MARKS_ENV_VAR: marks})

    _the_reload_fails_after(h, _append_a_secret)
    with pytest.raises(FleetBroadcastError, match="reload failed"):
        await h.installer().install(spec.ref, env={"GUARD_PG_PW": "s3cret"}, secret_keys=["GUARD_PG_PW"])
    assert h.cm._env == {"TAI_ENV_SECRET_KEYS": "OTHER_KEY,NEW_SECRET", "NEW_SECRET": "v"}
    assert h.cm._manifest.get("mcp", []) == []
    # The undo wrote the env and the manifest back as one unit: the one env change is the other door's.
    assert h.svc.env_change_calls == 1


async def test_an_install_env_revert_refuses_a_value_another_door_rewrote(monkeypatch: pytest.MonkeyPatch) -> None:
    # The install wrote GUARD_PG_PW; another door rewrote it before the unwind, so restoring
    # the prior value would drop that door's write: the unwind fails loudly and leaves it.
    spec = _mcp_spec(env={"PGPASSWORD": "!ENV ${GUARD_PG_PW}"})
    h = Harness()
    h.registry.resolved = make_resolved(spec)
    _the_reload_fails_after(h, lambda: h.svc.apply_env_change({"GUARD_PG_PW": "rotated"}))
    with pytest.raises(InstallUnwindError, match="GUARD_PG_PW") as raised:
        await h.installer().install(spec.ref, env={"GUARD_PG_PW": "s3cret"})
    assert isinstance(raised.value.step_error, FleetBroadcastError)
    # The undo is one write, so the manifest entry that reads the rotated value stays with it.
    assert h.cm._env == {"GUARD_PG_PW": "rotated"}
    assert [entry["title"] for entry in h.cm._manifest["mcp"]] == ["postgres"]


async def test_pre_persist_refusal_writes_nothing_and_broadcasts_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    # Both required var KEYS are supplied (so the early presence pre-check passes), but one
    # carries an EMPTY value — the store drops empties, so the pipeline's dangling-marker
    # validation refuses it BEFORE anything persists. The unwind must not fire a fleet
    # broadcast on that no-op: nothing landed in the store, so the env-revert diff is empty
    # and no apply_env_change runs.
    spec = _mcp_spec(env={"PGPASSWORD": "!ENV ${GUARD_PG_PW}", "PGUSER": "!ENV ${GUARD_PG_USER}"})
    h = Harness()
    h.registry.resolved = make_resolved(spec)
    with pytest.raises(InstallEnvError, match="GUARD_PG_USER"):
        await h.installer().install(
            spec.ref, env={"GUARD_PG_PW": "s3cret", "GUARD_PG_USER": ""}, secret_keys=["GUARD_PG_PW"]
        )
    # Byte-identical store (nothing written) AND zero env-change broadcasts.
    assert h.cm._env == {}
    assert h.cm._manifest.get("mcp", []) == []
    assert h.store.rows == {}
    assert h.svc.env_change_calls == 0


async def test_pre_persist_refusal_leaves_stored_marks_in_their_written_form(monkeypatch: pytest.MonkeyPatch) -> None:
    # The stored marks var lists its names with a space after the comma; the refusal persisted
    # nothing, so the unwind leaves the var as written and fires no env change.
    spec = _mcp_spec(env={"PGPASSWORD": "!ENV ${GUARD_PG_PW}", "PGUSER": "!ENV ${GUARD_PG_USER}"})
    h = Harness(env={"TAI_ENV_SECRET_KEYS": "OTHER_KEY, X"})
    h.registry.resolved = make_resolved(spec)
    with pytest.raises(InstallEnvError, match="GUARD_PG_USER"):
        await h.installer().install(
            spec.ref, env={"GUARD_PG_PW": "s3cret", "GUARD_PG_USER": ""}, secret_keys=["GUARD_PG_PW"]
        )
    assert h.cm._env == {"TAI_ENV_SECRET_KEYS": "OTHER_KEY, X"}
    assert h.svc.env_change_calls == 0


async def test_env_lands_with_the_install_of_a_spec_that_references_none() -> None:
    # A plugin reads its own settings from the env, so any install takes env values: they are
    # stored and marked in the same unit that writes the provides entry.
    spec = make_spec()  # a plain tool-kind spec: no ``!ENV`` marker, no connector env
    h = Harness(env={"TAI_ENV_SECRET_KEYS": "OTHER_KEY"})
    h.registry.resolved = make_resolved(spec)
    result = await h.installer().install(
        spec.ref, env={"SOME_TOKEN": "s3cret", "SOME_URL": "https://example.com"}, secret_keys=["SOME_TOKEN"]
    )
    assert h.cm._env == {
        "SOME_TOKEN": "s3cret",
        "SOME_URL": "https://example.com",
        "TAI_ENV_SECRET_KEYS": "OTHER_KEY,SOME_TOKEN",
    }
    assert h.svc.env_change_calls == 0  # one unit with the manifest, no second env write
    assert h.store.rows[spec.ref].version == "1.0.0"
    assert "stored env SOME_TOKEN, SOME_URL" in result["notes"]
    assert "s3cret" not in str(result["notes"])


async def test_env_lands_with_the_update_of_a_spec_that_references_none() -> None:
    old, new = make_spec(version="1.0.0"), make_spec(version="2.0.0")
    h = Harness()
    h.registry.resolved = make_resolved(old)
    await h.installer().install(old.ref)
    h.registry.resolved = make_resolved(new, version="2.0.0")
    result = await h.installer().update(old.ref, env={"SOME_TOKEN": "s3cret"}, secret_keys=["SOME_TOKEN"])
    assert h.cm._env == {"SOME_TOKEN": "s3cret", "TAI_ENV_SECRET_KEYS": "SOME_TOKEN"}
    assert h.store.rows[old.ref].version == "2.0.0"
    assert "stored env SOME_TOKEN" in result["notes"]


async def test_upgrade_adding_a_required_var_is_refused_without_it(monkeypatch: pytest.MonkeyPatch) -> None:
    old = _mcp_spec(version="1.0.0")  # no markers
    new = _mcp_spec(version="2.0.0", env={"PGPASSWORD": "!ENV ${GUARD_PG_PW}"})
    h = Harness(manifest={"mcp": [{"title": "postgres", "config": {"command": "pg-mcp-server"}}]})
    h.store.preload(old)
    h.registry.resolved = make_resolved(new, version="2.0.0")
    # The early env pre-check fires (the new required var is neither supplied nor stored).
    with pytest.raises(InstallStateError, match="GUARD_PG_PW"):
        await h.installer().update(old.ref)
    # Refused before persist: the manifest still carries the OLD entry, the row is unchanged.
    assert h.store.rows[old.ref].version == "1.0.0"


async def test_an_update_writes_a_new_value_for_a_stored_key_the_process_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Every boot and reload applies the stored env to the process env, so a stored key is in
    # os.environ; a value the update supplies for it still lands in the store.
    old = _mcp_spec(version="1.0.0", env={"PGPASSWORD": "!ENV ${GUARD_PG_PW}"})
    new = _mcp_spec(version="2.0.0", env={"PGPASSWORD": "!ENV ${GUARD_PG_PW}"})
    entry = {"title": "postgres", "config": {"command": "pg-mcp-server", "env": {"PGPASSWORD": "!ENV ${GUARD_PG_PW}"}}}
    h = Harness(manifest={"mcp": [entry]}, env={"GUARD_PG_PW": "old"})
    monkeypatch.setenv("GUARD_PG_PW", "old")
    h.store.preload(old)
    h.registry.resolved = make_resolved(new, version="2.0.0")

    await h.installer().update(old.ref, env={"GUARD_PG_PW": "new"})

    assert h.cm._env["GUARD_PG_PW"] == "new"
    assert h.store.rows[old.ref].version == "2.0.0"


async def test_an_install_writes_a_new_value_for_a_stored_key_the_process_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = _mcp_spec(env={"PGPASSWORD": "!ENV ${GUARD_PG_PW}"})
    h = Harness(env={"GUARD_PG_PW": "old"})
    monkeypatch.setenv("GUARD_PG_PW", "old")
    h.registry.resolved = make_resolved(spec)

    await h.installer().install(spec.ref, env={"GUARD_PG_PW": "new"})

    assert h.cm._env["GUARD_PG_PW"] == "new"


async def test_uninstall_leaves_env_and_surfaces_orphans(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _mcp_spec(env={"PGPASSWORD": "!ENV ${GUARD_PG_PW}"})
    entry = {"title": "postgres", "config": {"command": "pg-mcp-server", "env": {"PGPASSWORD": "!ENV ${GUARD_PG_PW}"}}}
    h = Harness(manifest={"mcp": [entry]}, env={"GUARD_PG_PW": "s3cret"})
    h.store.preload(spec)
    result = await h.installer().uninstall(spec.ref)
    # The entry is gone from the manifest, but the stored secret is LEFT untouched.
    assert h.cm._manifest["mcp"] == []
    assert h.cm._env["GUARD_PG_PW"] == "s3cret"
    assert h.store.rows == {}
    assert any("GUARD_PG_PW" in note for note in result["notes"])


def test_sanity_apply_provides_entry_validates() -> None:
    # The written entry mounts as a valid TaiMCPConfig would (a default-bearing marker
    # resolves without an env), so the manifest schema accepts it.
    import os

    from tai42_kit.utils.data import dump_manifest, parse_manifest_expanded

    spec = _mcp_spec(env={"PGPASSWORD": "!ENV ${GUARD_PG_PW:x}"})
    manifest: dict = {}
    apply_provides(manifest, spec)
    resolved = parse_manifest_expanded(dump_manifest(cast("Any", manifest)))
    Manifest.model_validate(resolved)
    assert os.environ
