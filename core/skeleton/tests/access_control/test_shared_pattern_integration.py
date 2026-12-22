"""Route rows that share one pattern, on a REAL Postgres: every row counts at the gate, whichever was written last.

``url`` is the table's only unique key, so two rows may carry one pattern. The real middleware chain runs here over the
real store: a request path both rows cover resolves to both scopes, and deny wins.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a
live Postgres. Selected without them, the tests fail."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route
from tai42_contract.access_control import OWNER_USER_ID_CLAIM
from tai42_identity_redis.settings import redis_identity_settings
from tai42_kit.db import apply_migrations
from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.data.string_util import hash_api_key
from tests._store_sql import execute_store_sql

from tai42_skeleton.access_control import backup, management
from tai42_skeleton.access_control.adapter import AuthAdapter
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.access_control.store import PostgresAccessControlStore
from tai42_skeleton.db import skeleton_entry

from .._env_gated_tiers import require_real_pg
from .conftest import FakeRedis, install_access_control_redis

pytestmark = pytest.mark.integration

_SERVED = "served"


async def _served(request: Request) -> Response:
    return PlainTextResponse(_SERVED)


class _SharedPattern:
    """One deployment whose rows on ``pattern`` guard ``path``, with a key per scope set."""

    def __init__(self, token: str, redis: FakeRedis) -> None:
        self.token = token
        self.pattern = rf"^/{token}/things/[a-z]+/state$"
        self.path = f"/{token}/things/abc/state"
        self.first_url = f"/{token}/things/{{name}}/state"
        self.last_url = f"/{token}/things/{{thing}}/state"
        self._redis = redis

    def scope(self, name: str) -> str:
        return f"scope-{self.token}-{name}"

    async def map_scope(self, name: str, url: str) -> None:
        await management.add_url_to_scope(self.scope(name), url, self.pattern)

    async def pin_public(self, url: str) -> None:
        await management.pin_route_public(url, self.pattern)

    async def key(self, *names: str) -> str:
        """A key holding the scopes ``names``, each scope mapped to a route already."""
        store = PostgresAccessControlStore()
        user_id = f"{self.token}-{'-'.join(names)}"
        owner = f"{user_id}-owner"
        await store.create_policy(owner, ["*"])
        await store.create_policy(user_id, [self.scope(name) for name in names], {OWNER_USER_ID_CLAIM: owner})
        api_key = f"key-{user_id}"
        await self._redis.hset(
            f"{redis_identity_settings().key_prefix}{hash_api_key(api_key)}",
            mapping={"user_id": user_id, "description": "", "owner_user_id": owner},
        )
        return api_key

    async def status(self, api_key: str | None = None) -> int:
        """What a server started now answers a ``GET`` of the path with."""
        app = Starlette(
            routes=[Route("/{rest:path}", _served)], middleware=AuthAdapter(AccessControlSettings()).get_middleware()
        )
        headers = {"X-Api-Key": api_key} if api_key is not None else {}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            answer = await client.get(self.path, headers=headers)
        assert (answer.text == _SERVED) is (answer.status_code == 200)
        return answer.status_code

    async def archive(self) -> dict[str, dict[str, str]]:
        """The access-control export's route part, narrowed to this deployment's rows."""
        exported = await backup.export_access_control()
        return {
            part: {url: value for url, value in exported[part].items() if self.token in url}
            for part in ("scopes", "patterns")
        }


async def _wipe_routes(token: str) -> None:
    await execute_store_sql("DELETE FROM access_control_routes WHERE url LIKE %s", (f"%{token}%",))


async def _wipe(token: str) -> None:
    """Delete every row this run wrote: each carries the per-run token, so a shared database stays isolated."""
    await _wipe_routes(token)
    await execute_store_sql("DELETE FROM access_control_policies WHERE user_id LIKE %s", (f"%{token}%",))


@pytest.fixture
async def shared(monkeypatch: pytest.MonkeyPatch, bound_app: object) -> AsyncIterator[_SharedPattern]:
    require_real_pg("the row order a real table answers in")
    reset_all_settings()
    await apply_migrations([skeleton_entry()])
    redis = install_access_control_redis(monkeypatch, FakeRedis())
    token = f"it{uuid.uuid4().hex[:12]}"
    await _wipe(token)
    yield _SharedPattern(token, redis)
    await _wipe(token)


async def test_the_store_answers_every_row_of_one_pattern_by_url(shared: _SharedPattern) -> None:
    await shared.map_scope("read", shared.last_url)
    await shared.map_scope("restricted", shared.first_url)

    rows = await PostgresAccessControlStore().fetch_dynamic_patterns()

    assert [row for row in rows if shared.token in row[1]] == [
        (shared.pattern, shared.first_url),
        (shared.pattern, shared.last_url),
    ]


@pytest.mark.parametrize("public_last", [True, False], ids=["restricted-then-public", "public-then-restricted"])
async def test_a_public_row_never_opens_the_restricted_row_of_its_pattern(
    shared: _SharedPattern, public_last: bool
) -> None:
    if public_last:
        await shared.map_scope("restricted", shared.first_url)
        await shared.pin_public(shared.last_url)
    else:
        await shared.pin_public(shared.first_url)
        await shared.map_scope("restricted", shared.last_url)
    await management.add_url_to_scope(shared.scope("read"), f"/{shared.token}/elsewhere")

    assert await shared.status() == 401
    assert await shared.status(await shared.key("read")) == 403
    assert await shared.status(await shared.key("restricted")) == 200


@pytest.mark.parametrize("written", [("restricted", "read"), ("read", "restricted")], ids="-then-".join)
async def test_two_scopes_on_one_pattern_are_both_required(shared: _SharedPattern, written: tuple[str, str]) -> None:
    await shared.map_scope(written[0], shared.first_url)
    await shared.map_scope(written[1], shared.last_url)

    assert await shared.status() == 401
    assert await shared.status(await shared.key("read")) == 403
    assert await shared.status(await shared.key("restricted")) == 403
    assert await shared.status(await shared.key("read", "restricted")) == 200


async def test_a_restored_backup_guards_a_shared_pattern_as_the_exported_deployment_did(
    shared: _SharedPattern,
) -> None:
    # The export lists rows by url, so the restore writes the public row last where the deployment wrote it first.
    await shared.pin_public(shared.last_url)
    await shared.map_scope("restricted", shared.first_url)
    restricted_key = await shared.key("restricted")
    assert await shared.status() == 401

    archive = await shared.archive()
    await _wipe_routes(shared.token)
    report = await backup.import_access_control(archive, "skip")

    assert (report.created, report.errors) == (2, [])
    assert await shared.archive() == archive
    assert await shared.status() == 401
    assert await shared.status(restricted_key) == 200


async def test_templates_differing_in_a_parameter_s_name_alone_are_two_rows_that_both_count(
    shared: _SharedPattern,
) -> None:
    await shared.map_scope("restricted", f"/{shared.token}/things/{{thing}}/state")
    await shared.map_scope("read", f"/{shared.token}/things/{{name}}/state")
    read_key = await shared.key("read")

    assert await shared.status(read_key) == 403
    assert await shared.status(await shared.key("restricted")) == 403

    await management.remove_url_from_scope(f"/{shared.token}/things/{{thing}}/state")
    assert await shared.status(read_key) == 200
