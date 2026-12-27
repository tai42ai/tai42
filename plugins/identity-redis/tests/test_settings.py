"""The plugin owns its configuration: the key namespace and the Redis connection.

The contract injects neither, so these live in the plugin's ``TAI_IDENTITY_*`` env.
"""

from __future__ import annotations

import asyncio

from tai42_contract.access_control import OWNER_USER_ID_CLAIM
from tai42_kit.loop_bound import release_loop_bound_resources

from tai42_identity_redis import redis_api_key_provider as provider_module
from tai42_identity_redis.redis_api_key_provider import RedisApiKeyProvider
from tai42_identity_redis.settings import RedisIdentitySettings


def test_key_prefix_default_and_override(monkeypatch):
    # The key namespace defaults here, in the plugin's own settings, and roots both entries.
    settings = RedisIdentitySettings()
    assert (settings.record_key("h1"), settings.lookup_key("u1")) == ("ac:key:h1", "ac:management:key:u1")
    monkeypatch.setenv("TAI_IDENTITY_KEY_PREFIX", "tenant-x:")
    settings = RedisIdentitySettings()
    assert (settings.record_key("h1"), settings.lookup_key("u1")) == ("tenant-x:key:h1", "tenant-x:management:key:u1")


def test_redis_url_reads_own_env(monkeypatch):
    monkeypatch.setenv("TAI_IDENTITY_REDIS_URL", "redis://identity-host:6379/3")
    assert RedisIdentitySettings().redis.redis_url == "redis://identity-host:6379/3"


def test_redis_url_falls_back_to_the_shared_default(monkeypatch):
    # Unset, the connection rides the kit-wide default so a single-Redis deployment
    # configures one URL.
    monkeypatch.delenv("TAI_IDENTITY_REDIS_URL", raising=False)
    monkeypatch.setenv("TAI_DEFAULT_REDIS_URL", "redis://shared:6379/0")
    assert RedisIdentitySettings().redis.redis_url == "redis://shared:6379/0"


def test_connection_tunes_the_auth_path_resilience_defaults():
    redis = RedisIdentitySettings().redis
    assert redis.socket_timeout == 5
    assert redis.socket_connect_timeout == 5
    assert redis.retry_on_timeout is True


async def _answer_every_record(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Answer a Redis client: one stored identity to every ``HGETALL``, ``+OK`` to anything else."""
    fields = ("user_id", "alice", OWNER_USER_ID_CLAIM, "owner")
    record = f"*{len(fields)}\r\n" + "".join(f"${len(field)}\r\n{field}\r\n" for field in fields)
    try:
        while header := await reader.readline():
            words = []
            for _ in range(int(header[1:])):
                length = int((await reader.readline())[1:])
                words.append((await reader.readexactly(length + 2))[:-2].upper())
            if words[0] == b"HGETALL":
                # Longer than the pool takes to open its connections, one after another.
                await asyncio.sleep(0.2)
                writer.write(record.encode())
            else:
                writer.write(b"+OK\r\n")
            await writer.drain()
    finally:
        writer.close()


async def test_a_burst_of_valid_keys_past_the_default_cap_is_answered_as_valid(monkeypatch):
    server = await asyncio.start_server(_answer_every_record, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setenv("TAI_IDENTITY_REDIS_URL", f"redis://127.0.0.1:{port}/0")
        settings = RedisIdentitySettings()
        cap = settings.redis.redis_max_connections
        assert cap == 10
        monkeypatch.setattr(provider_module, "redis_identity_settings", lambda: settings)
        provider = RedisApiKeyProvider(object())
        try:
            identities = await asyncio.gather(*(provider.validate_token(f"key-{n}") for n in range(3 * cap)))
        finally:
            await release_loop_bound_resources()
    assert [identity and identity.user_id for identity in identities] == ["alice"] * 3 * cap
