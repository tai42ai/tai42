"""The KEK re-encrypt sweep: full-table enumeration (incl. expired rows), compare-and-set
write-back of the blob alone under the connection's lock, skip-already-current, and failure counting."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable, Collection
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial

import pytest
from tai42_contract.connectors.store import StoredConnection
from tai42_contract.variables import Variable
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.clients.testing import client_ctx_by_class
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import poll_until

import tai42_skeleton.connectors.runtime.locks as locks
import tai42_skeleton.connectors.store.reencrypt as reencrypt
from tai42_skeleton.connectors.oauth import crypto
from tai42_skeleton.connectors.store.client_store import open_row, seal_credentials
from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore
from tai42_skeleton.connectors.store.reencrypt import reencrypt_connection_tokens
from tai42_skeleton.variables import store as variable_store
from tai42_skeleton.variables.store import SealedValue, StoredVariable

from ._connections_pg import FakePg, stored, wire_store
from .client_store_fake import FakeClientStore
from .conftest import CID, CID2, TEST_KEK_B64

# A second, unrelated 32-byte key the rotation moves TO (current), keeping A as previous.
_KEY_B_B64 = base64.b64encode(bytes(range(96, 128))).decode("ascii")
# A key no ring ever holds — a blob under it can be opened by nobody.
_ORPHAN_KEY = base64.b64encode(bytes([7]) * 32).decode("ascii")


type _Peer = Callable[[], Awaitable[object]]


@pytest.fixture
def pg(monkeypatch: pytest.MonkeyPatch) -> FakePg:
    redis, pg = wire_store(monkeypatch)
    monkeypatch.setattr(locks, "client_ctx", client_ctx_by_class({RedisClient: redis}))
    return pg


@pytest.fixture(autouse=True)
def variables(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes | None]:
    """The secret variables that stand, each name's sealed value, behind the store's own functions."""
    held: dict[str, bytes | None] = {}
    now = datetime.now(UTC)

    async def list_sealed_values() -> list[SealedValue]:
        return [SealedValue(name, held[name]) for name in sorted(held)]

    async def read_variables(names: Collection[str]) -> dict[str, StoredVariable]:
        return {
            name: StoredVariable(
                Variable(name=name, owner="alice", secret=True, value=None, created_at=now, updated_at=now), held[name]
            )
            for name in names
            if name in held
        }

    async def rewrite_sealed_value(name: str, sealed_value: bytes, *, expected: bytes) -> bool:
        if held.get(name) != expected:
            return False
        held[name] = sealed_value
        return True

    monkeypatch.setattr(variable_store, "list_sealed_values", list_sealed_values)
    monkeypatch.setattr(variable_store, "read_variables", read_variables)
    monkeypatch.setattr(variable_store, "rewrite_sealed_value", rewrite_sealed_value)
    return held


@pytest.fixture
def peers(monkeypatch: pytest.MonkeyPatch) -> list[_Peer]:
    """Concurrent writers, each run just before one rewrite of the sweep reaches the store."""
    queue: list[_Peer] = []
    rewrite = RedisPgConnectorTokenStore.rewrite_blob

    async def _after_the_peer(self, connection: StoredConnection, blob: bytes) -> bool:
        if queue:
            await queue.pop(0)()
        return await rewrite(self, connection, blob)

    monkeypatch.setattr(RedisPgConnectorTokenStore, "rewrite_blob", _after_the_peer)
    return queue


def _writes(connection: StoredConnection) -> _Peer:
    return partial(RedisPgConnectorTokenStore().put, connection)


def _rotate_to_b(monkeypatch) -> None:
    """Rotate the current KEK to B, keeping A (the crypto_env default) as previous."""
    monkeypatch.setenv("CONNECTORS_KEK", _KEY_B_B64)
    monkeypatch.setenv("CONNECTORS_KEK_PREVIOUS", TEST_KEK_B64)
    reset_all_settings()


def _decrypts_under_b_alone(blob: bytes, connection_id: str, monkeypatch) -> bytes:
    """Decrypt with B as the ONLY ring key (previous dropped), proving convergence."""
    monkeypatch.setenv("CONNECTORS_KEK", _KEY_B_B64)
    monkeypatch.delenv("CONNECTORS_KEK_PREVIOUS", raising=False)
    reset_all_settings()
    return crypto.decrypt(blob, aad=connection_id)


async def test_sweep_reencrypts_stale_and_skips_current(pg: FakePg, monkeypatch):
    stale = stored(CID, crypto.encrypt(b"token-1", aad=CID))  # under A (crypto_env default)
    _rotate_to_b(monkeypatch)
    current = stored(CID2, crypto.encrypt(b"token-2", aad=CID2), owner="user:bob")  # under B (now current)
    pg.keep(stale, current)

    result = await reencrypt_connection_tokens()

    assert (result["scanned"], result["reencrypted"], result["skipped"], result["failed"]) == (2, 1, 1, 0)
    assert result["failed_connection_ids"] == []
    # The stale row was rewritten (a new ciphertext) and now opens under B alone.
    rewritten = pg.held(CID)
    assert rewritten.blob != stale.blob
    assert _decrypts_under_b_alone(rewritten.blob, CID, monkeypatch) == b"token-1"
    assert pg.held(CID2) == current


async def test_sweep_includes_expired_rows(pg: FakePg, monkeypatch):
    past = datetime.now(UTC) - timedelta(days=1)
    stale = stored(CID, crypto.encrypt(b"token-exp", aad=CID), past)  # under A
    _rotate_to_b(monkeypatch)
    pg.keep(stale)

    result = await reencrypt_connection_tokens()

    # A lapsed row nothing has deleted yet is covered, so dropping A is safe.
    assert (result["scanned"], result["reencrypted"], result["skipped"]) == (1, 1, 0)
    assert pg.held(CID) == replace(stale, blob=pg.held(CID).blob)


async def test_a_session_moved_on_meanwhile_keeps_its_new_end(pg: FakePg, peers: list[_Peer], monkeypatch):
    before, after = datetime.now(UTC) + timedelta(days=1), datetime.now(UTC) + timedelta(days=30)
    stale = stored(CID, crypto.encrypt(b"token", aad=CID), before)
    _rotate_to_b(monkeypatch)
    pg.keep(stale)
    peers.append(_writes(replace(stale, session_expires_at=after)))  # a use, which moves the end alone

    result = await reencrypt_connection_tokens()

    assert result["reencrypted"] == 1
    assert pg.held(CID).session_expires_at == after
    assert await RedisPgConnectorTokenStore().get(CID) == pg.held(CID)


async def test_a_retried_rewrite_is_of_the_connection_read_again(pg: FakePg, peers: list[_Peer], monkeypatch):
    stale = stored(CID, crypto.encrypt(b"token", aad=CID))
    peer = stored(CID, crypto.encrypt(b"peer-token", aad=CID), state="expired", state_text="refused")
    _rotate_to_b(monkeypatch)
    pg.keep(stale)
    peers.append(_writes(peer))

    result = await reencrypt_connection_tokens()

    assert (result["reencrypted"], result["cas_retries"]) == (1, 1)
    assert pg.held(CID) == replace(peer, blob=pg.held(CID).blob)
    assert await RedisPgConnectorTokenStore().get(CID) == pg.held(CID)


async def test_a_refresh_running_meanwhile_keeps_its_new_tokens(pg: FakePg, monkeypatch):
    stale = stored(CID, crypto.encrypt(b"old-tokens", aad=CID))
    _rotate_to_b(monkeypatch)
    pg.keep(stale)
    refreshed = replace(stale, blob=crypto.encrypt(b"new-tokens", aad=CID))

    async with locks.connection_lock(CID):
        sweep = asyncio.create_task(reencrypt_connection_tokens())
        await poll_until(lambda: any(sql.startswith("SELECT") for sql, _ in pg.executed))
        await asyncio.sleep(0.2)
        # The refresh writes back against the blob it began with.
        assert await RedisPgConnectorTokenStore().put(refreshed, expected_blob=stale.blob) is True
    result = await sweep

    assert (result["skipped"], result["cas_retries"], result["failed"]) == (1, 1, 0)
    assert pg.held(CID) == refreshed


async def test_an_ended_connection_has_nothing_to_reencrypt(pg: FakePg):
    ended = stored(CID, b"", state="revoked", state_text="Acme was changed", single=False)
    pg.keep(ended)
    result = await reencrypt_connection_tokens()
    assert (result["scanned"], result["skipped"], result["failed"]) == (1, 1, 0)
    assert pg.held(CID) == ended


async def test_sweep_counts_undecryptable_as_failed(pg: FakePg, monkeypatch, caplog):
    # A blob under a key no ring holds: encrypt under an orphan current key, then rotate
    # to B/prev A so neither ring key can open it.
    monkeypatch.setenv("CONNECTORS_KEK", _ORPHAN_KEY)
    monkeypatch.delenv("CONNECTORS_KEK_PREVIOUS", raising=False)
    reset_all_settings()
    orphan = stored(CID, crypto.encrypt(b"unreadable", aad=CID))
    _rotate_to_b(monkeypatch)
    pg.keep(orphan)

    result = await reencrypt_connection_tokens()

    assert (result["scanned"], result["reencrypted"], result["failed"]) == (1, 0, 1)
    assert result["failed_connection_ids"] == [CID]
    assert f"cannot decrypt connection {CID}" in caplog.text
    # The unreadable blob is left as-is, never a partial/lossy rewrite.
    assert pg.held(CID) == orphan


async def test_sweep_missing_kek_propagates(pg: FakePg, monkeypatch):
    pg.keep(stored(CID, crypto.encrypt(b"token", aad=CID)))  # under A
    # A missing KEK is a deployment fault for EVERY row — it must propagate, not be
    # counted as a per-row failure.
    monkeypatch.delenv("CONNECTORS_KEK", raising=False)
    monkeypatch.delenv("CONNECTORS_KEK_PREVIOUS", raising=False)
    reset_all_settings()
    with pytest.raises(crypto.ConnectorEncryptionConfigError):
        await reencrypt_connection_tokens()


async def test_sweep_cas_miss_reread_already_current_is_skipped(pg: FakePg, peers: list[_Peer], monkeypatch):
    # A concurrent writer leaves the row ALREADY under the current key: the sweep re-reads and skips,
    # counting the retry, never rewriting a converged blob.
    stale = stored(CID, crypto.encrypt(b"token", aad=CID))  # under A
    _rotate_to_b(monkeypatch)
    current = replace(stale, blob=crypto.encrypt(b"token", aad=CID))
    pg.keep(stale)
    peers.append(_writes(current))

    result = await reencrypt_connection_tokens()

    assert (result["scanned"], result["reencrypted"], result["skipped"], result["failed"]) == (1, 0, 1, 0)
    assert result["cas_retries"] == 1
    assert pg.held(CID) == current


async def test_sweep_cas_miss_reread_deleted_row_is_skipped(pg: FakePg, peers: list[_Peer], monkeypatch):
    # A concurrent disconnect deletes the row between the sweep's read and its write: nothing to converge.
    pg.keep(stored(CID, crypto.encrypt(b"token", aad=CID)))  # under A
    _rotate_to_b(monkeypatch)
    peers.append(partial(RedisPgConnectorTokenStore().delete, CID))

    result = await reencrypt_connection_tokens()

    assert (result["scanned"], result["reencrypted"], result["skipped"], result["failed"]) == (1, 0, 1, 0)
    assert result["cas_retries"] == 1
    assert CID not in pg.rows


async def test_sweep_sustained_cas_contention_fails_after_max_retries(pg: FakePg, peers: list[_Peer], monkeypatch):
    # Every rewrite loses to a peer that writes a fresh still-stale (previous-key) blob, so none ever
    # commits: the bounded budget runs out and the row is reported failed, never a silent give-up.
    stale = stored(CID, crypto.encrypt(b"token-0", aad=CID))  # under A
    for i in range(reencrypt._MAX_CAS_RETRIES + 1):
        peers.append(_writes(replace(stale, blob=crypto.encrypt(f"token-{i + 1}".encode(), aad=CID))))
    _rotate_to_b(monkeypatch)
    pg.keep(stale)

    result = await reencrypt_connection_tokens()

    assert (result["scanned"], result["reencrypted"], result["skipped"], result["failed"]) == (1, 0, 0, 1)
    assert result["failed_connection_ids"] == [CID]
    # One miss per attempt across the bounded budget (initial try + _MAX_CAS_RETRIES).
    assert result["cas_retries"] == reencrypt._MAX_CAS_RETRIES + 1


# -- the stored OAuth client rows -----------------------------------------------------------


def _client_row(store: FakeClientStore):
    return store.add_row(connector_id="remote", issuer="https://as.example.com", client_id="dyn", source="dynamic")


async def test_the_sweep_rewrites_stale_client_rows_and_reports_them(pg: FakePg, monkeypatch, client_store_fake):
    stale = _client_row(client_store_fake)
    _rotate_to_b(monkeypatch)
    current = _client_row(client_store_fake)

    result = await reencrypt_connection_tokens()

    assert (result["clients_scanned"], result["clients_reencrypted"], result["clients_skipped"]) == (2, 1, 1)
    assert (result["clients_failed"], result["failed_client_row_ids"]) == (0, [])
    rewritten = client_store_fake.row(stale.client_row_id)
    assert rewritten.encrypted_blob != stale.encrypted_blob
    assert client_store_fake.row(current.client_row_id).encrypted_blob == current.encrypted_blob
    assert "rewrite_blob" in client_store_fake.calls
    monkeypatch.delenv("CONNECTORS_KEK_PREVIOUS")
    reset_all_settings()
    assert open_row(rewritten).client_secret == "stored-secret"


async def test_an_unreadable_client_row_is_counted_and_named(pg: FakePg, monkeypatch, client_store_fake):
    row = _client_row(client_store_fake)
    client_store_fake.rows[0] = replace(row, encrypted_blob=crypto.encrypt(b"x", aad="elsewhere"))

    result = await reencrypt_connection_tokens()

    assert result["clients_failed"] == 1
    assert result["failed_client_row_ids"] == [row.client_row_id]


async def test_a_client_row_changed_meanwhile_is_reread_once(pg: FakePg, monkeypatch, client_store_fake):
    stale = _client_row(client_store_fake)
    _rotate_to_b(monkeypatch)
    peer = seal_credentials(stale.client_row_id, "peer-secret", "client_secret_post")
    original = client_store_fake.rewrite_blob

    async def _peer_wins_first(client_row_id, new_blob, *, expected_blob):
        if expected_blob == stale.encrypted_blob:
            client_store_fake.rows[0] = replace(stale, encrypted_blob=peer)
            return False
        return await original(client_row_id, new_blob, expected_blob=expected_blob)

    monkeypatch.setattr(client_store_fake, "rewrite_blob", _peer_wins_first)
    result = await reencrypt_connection_tokens()
    # The peer's write is already under the current key: skipped after one re-read.
    assert (result["clients_skipped"], result["cas_retries"]) == (1, 1)
    assert client_store_fake.row(stale.client_row_id).encrypted_blob == peer


async def test_a_client_row_deleted_meanwhile_is_skipped(pg: FakePg, monkeypatch, client_store_fake):
    stale = _client_row(client_store_fake)
    _rotate_to_b(monkeypatch)

    async def _gone(client_row_id, new_blob, *, expected_blob):
        client_store_fake.rows.clear()
        return False

    monkeypatch.setattr(client_store_fake, "rewrite_blob", _gone)
    result = await reencrypt_connection_tokens()
    assert (result["clients_skipped"], result["clients_failed"]) == (1, 0)
    assert stale.client_row_id not in result["failed_client_row_ids"]


async def test_sustained_contention_on_a_client_row_fails_it(pg: FakePg, monkeypatch, client_store_fake):
    stale = _client_row(client_store_fake)
    _rotate_to_b(monkeypatch)
    _rotate_back = TEST_KEK_B64

    async def _always_lose(client_row_id, new_blob, *, expected_blob):
        # A peer keeps writing a blob still under the previous key.
        monkeypatch.setenv("CONNECTORS_KEK", _rotate_back)
        reset_all_settings()
        client_store_fake.rows[0] = replace(
            stale, encrypted_blob=seal_credentials(stale.client_row_id, "s", "client_secret_post")
        )
        _rotate_to_b(monkeypatch)
        return False

    monkeypatch.setattr(client_store_fake, "rewrite_blob", _always_lose)
    result = await reencrypt_connection_tokens()
    assert result["failed_client_row_ids"] == [stale.client_row_id]
    assert result["cas_retries"] == reencrypt._MAX_CAS_RETRIES + 1


async def test_a_missing_kek_on_a_client_row_propagates(pg: FakePg, monkeypatch, client_store_fake):
    _client_row(client_store_fake)
    monkeypatch.delenv("CONNECTORS_KEK")
    reset_all_settings()
    with pytest.raises(crypto.ConnectorEncryptionConfigError):
        await reencrypt_connection_tokens()


# -- the secret variables -------------------------------------------------------------------


def _variable_counts(result: dict) -> tuple[int, int, int, int, list[str]]:
    return (
        result["variables_scanned"],
        result["variables_reencrypted"],
        result["variables_skipped"],
        result["variables_failed"],
        result["failed_variable_names"],
    )


async def test_the_sweep_rewrites_stale_secret_variables_and_reports_them(
    pg: FakePg, monkeypatch, variables: dict[str, bytes | None]
):
    stale = crypto.encrypt(b"s3cret", aad="TOKEN")
    _rotate_to_b(monkeypatch)
    current = crypto.encrypt(b"other", aad="CURRENT")
    variables.update(TOKEN=stale, CURRENT=current, EMPTIED=None)

    result = await reencrypt_connection_tokens()

    assert _variable_counts(result) == (3, 1, 2, 0, [])
    assert (result["scanned"], result["clients_scanned"], result["cas_retries"]) == (0, 0, 0)
    assert (variables["CURRENT"], variables["EMPTIED"]) == (current, None)
    rewritten = variables["TOKEN"]
    assert rewritten is not None
    assert _decrypts_under_b_alone(rewritten, "TOKEN", monkeypatch) == b"s3cret"


async def test_an_unreadable_variable_is_counted_and_named(
    pg: FakePg, monkeypatch, variables: dict[str, bytes | None], caplog
):
    unreadable = crypto.encrypt(b"x", aad="ELSEWHERE")
    variables.update(BROKEN=unreadable, TOKEN=crypto.encrypt(b"s3cret", aad="TOKEN"))
    _rotate_to_b(monkeypatch)

    result = await reencrypt_connection_tokens()

    assert _variable_counts(result) == (2, 1, 0, 1, ["BROKEN"])
    assert variables["BROKEN"] == unreadable
    assert "cannot decrypt variable BROKEN" in caplog.text


@pytest.mark.parametrize("peer", ["replaced", "emptied", "deleted"])
async def test_a_variable_changed_meanwhile_keeps_the_change(
    pg: FakePg, monkeypatch, variables: dict[str, bytes | None], peer: str
):
    variables["TOKEN"] = crypto.encrypt(b"old", aad="TOKEN")
    _rotate_to_b(monkeypatch)
    after = {"replaced": {"TOKEN": crypto.encrypt(b"new", aad="TOKEN")}, "emptied": {"TOKEN": None}, "deleted": {}}
    rewrite = variable_store.rewrite_sealed_value

    async def _after_the_peer(name: str, sealed_value: bytes, *, expected: bytes) -> bool:
        variables.clear()
        variables.update(after[peer])
        return await rewrite(name, sealed_value, expected=expected)

    monkeypatch.setattr(variable_store, "rewrite_sealed_value", _after_the_peer)
    result = await reencrypt_connection_tokens()

    assert _variable_counts(result) == (1, 0, 1, 0, [])
    assert result["cas_retries"] == 1
    assert variables == after[peer]


async def test_a_missing_kek_on_a_variable_propagates(pg: FakePg, monkeypatch, variables: dict[str, bytes | None]):
    variables["TOKEN"] = crypto.encrypt(b"s3cret", aad="TOKEN")
    monkeypatch.delenv("CONNECTORS_KEK")
    reset_all_settings()
    with pytest.raises(crypto.ConnectorEncryptionConfigError):
        await reencrypt_connection_tokens()
