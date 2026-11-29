"""Fakes for the redis-backed hooks feature.

``FakeRedis`` covers the hash + pipeline operations ``RedisHooksManager`` calls
(``hset``/``hdel``/``hget``/``hgetall`` direct and queued through a pipeline) plus
the two atomic register/unregister ``eval`` scripts; and the STRING operations the
trigger-link store calls (``set`` with ``ex=``, ``get``, ``delete``, ``exists``,
``mget``, paging ``scan``) with an INJECTABLE CLOCK so ``ex=`` expiry is simulated
deterministically, plus the four atomic trigger create/revoke/restore/tombstone
``eval`` scripts. ``bound_app`` binds a fake ``tai42_app`` impl exposing the template
manager + tool runner the firing path reaches.

``lua_redis`` is a Lua-executing fake Redis for the scripts ``FakeRedis`` does not emulate
(the hook-run store's).

``execution_gate_off`` short-circuits the runs_as machinery, so these oracles
read hook/link behavior rather than a policy store.
"""

from __future__ import annotations

import fnmatch
import json
from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from fakeredis import aioredis
from tai42_contract.app import tai42_app
from tai42_contract.template import TemplateNotFoundError

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.authz import execution as execution_module

from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_file_ownership import install_held_stored_files


def _bind_app_and_load_tool_runs() -> None:
    """Bind the process app singleton and import the tool-run operation module at
    collection, mirroring the operations/routers conftests.

    The hook firing path lazily imports ``operations.tool_runs`` (for ``run_recorded``),
    and that module registers an app-lifecycle shutdown handler at import — so its ONE-time
    import must land under a real app, never mid-fire under a test's fake ``tai42_app``."""
    from tai42_skeleton.app import instance

    tai42_app.bind(instance.build_app())
    import tai42_skeleton.operations.tool_runs  # noqa: F401


_bind_app_and_load_tool_runs()


@pytest.fixture(autouse=True)
def execution_gate_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Access control OFF, so the fire's identity bind and the restore's evaluability
    assertion short-circuit and these oracles stay on hook/link behavior. A test needing
    the gate ON re-patches the same seam."""
    monkeypatch.setattr(execution_module, "access_control_settings", lambda: AccessControlSettings(enable=False))
    set_ownership_gate(monkeypatch, enable=False)


class _FakePipeline:
    """Queues commands; ``execute`` runs them in order and returns their results,
    matching how ``RedisHooksManager`` builds register/unregister/list batches."""

    def __init__(self, redis: FakeRedis) -> None:
        self._r = redis
        self._queue: list = []

    def hset(self, *a, **k):
        self._queue.append(("hset", a, k))
        return self

    def hdel(self, *a, **k):
        self._queue.append(("hdel", a, k))
        return self

    def hget(self, *a, **k):
        self._queue.append(("hget", a, k))
        return self

    async def execute(self) -> list:
        results = [getattr(self._r, "_" + name)(*a, **k) for name, a, k in self._queue]
        self._queue.clear()
        return results


# The fake pages SCAN deliberately small (ignoring the caller's ``count`` hint, as a
# real server may) so a first-page-only cursor bug surfaces on any multi-key set.
_SCAN_PAGE = 10


class FakeRedis:
    def __init__(self) -> None:
        self._hashes: dict[str, dict[str, str]] = {}
        # key -> (value, expire_at | None); expiry is simulated against ``_now``.
        self._strings: dict[str, tuple[str, float | None]] = {}
        self._now: float = 0.0

    # -- injectable clock ----------------------------------------------------
    def advance(self, seconds: float) -> None:
        """Move the simulated clock forward so ``ex=`` records expire on schedule."""
        self._now += seconds

    def _is_expired(self, key) -> bool:
        entry = self._strings.get(key)
        if entry is None:
            return True
        _value, expire_at = entry
        if expire_at is not None and self._now >= expire_at:
            del self._strings[key]
            return True
        return False

    # -- internal string impls ----------------------------------------------
    def _set_str(self, key, value, ex=None) -> None:
        expire_at = (self._now + ex) if ex is not None else None
        self._strings[key] = (str(value), expire_at)

    def _get_str(self, key):
        if self._is_expired(key):
            return None
        return self._strings[key][0]

    def _del(self, *keys) -> int:
        return sum(1 for k in keys if self._strings.pop(k, None) is not None)

    def _exists(self, key) -> int:
        return 0 if self._is_expired(key) else 1

    # -- direct string surface ----------------------------------------------
    async def set(self, key, value, ex=None, nx=False):
        # SET ... NX: set only when the key is absent (or expired). Returns True on a
        # successful set, None when NX declined — matching redis-py's return contract,
        # which the replay-claim path relies on (truthy == first claimant).
        if nx and not self._is_expired(key):
            return None
        self._set_str(key, value, ex=ex)
        return True

    async def get(self, key):
        return self._get_str(key)

    async def delete(self, *keys) -> int:
        return self._del(*keys)

    async def exists(self, key) -> int:
        return self._exists(key)

    async def mget(self, keys) -> list:
        return [self._get_str(k) for k in keys]

    async def scan(self, cursor=0, match=None, count=None):
        live = sorted(
            k for k in list(self._strings) if not self._is_expired(k) and (match is None or fnmatch.fnmatch(k, match))
        )
        start = int(cursor)
        page = live[start : start + _SCAN_PAGE]
        nxt = start + _SCAN_PAGE
        return (nxt if nxt < len(live) else 0), page

    # internal command impls shared by direct calls + pipeline
    def _hset(self, key, field=None, value=None, **_kw) -> int:
        self._hashes.setdefault(key, {})[str(field)] = str(value)
        return 1

    def _hdel(self, key, *fields) -> int:
        h = self._hashes.get(key, {})
        return sum(1 for f in fields if h.pop(f, None) is not None)

    def _hget(self, key, field):
        return self._hashes.get(key, {}).get(field)

    # direct async surface
    async def hget(self, key, field):
        return self._hget(key, field)

    async def hgetall(self, key) -> dict:
        return dict(self._hashes.get(key, {}))

    async def hset(self, key, field=None, value=None, **kw) -> int:
        return self._hset(key, field, value, **kw)

    async def hdel(self, key, *fields) -> int:
        return self._hdel(key, *fields)

    async def eval(self, script: str, numkeys: int, *keys_and_args) -> Any:
        """Emulate the atomic register/unregister Lua scripts.

        The real manager runs them server-side; the fake recognizes each by its
        marker comment and runs the equivalent Python — atomic here because the
        fake is single-threaded async. Signature-compatible with
        ``redis.eval(script, numkeys, *keys, *args)``.
        """
        if "hooks:register:atomic" in script:
            map_key, prefix, topic, name, hook_json = keys_and_args
            prev = self._hget(map_key, name)
            if prev and prev != topic:
                self._hdel(f"{prefix}:topic:{prev}", name)
            self._hset(f"{prefix}:topic:{topic}", name, hook_json)
            self._hset(map_key, name, topic)
            return 1
        if "hooks:unregister:atomic" in script:
            map_key, prefix, name = keys_and_args
            topic = self._hget(map_key, name)
            if not topic:
                return 0
            removed = self._hdel(f"{prefix}:topic:{topic}", name)
            removed_map = self._hdel(map_key, name)
            return 1 if (removed > 0 or removed_map > 0) else 0
        if "trigger:create:atomic" in script:
            name_key, rec_prefix, token_hash, record_json, ttl = keys_and_args
            ttl = int(ttl)
            if self._exists(name_key) == 1:
                return 0
            rec_key = f"{rec_prefix}{token_hash}"
            ex = ttl if ttl > 0 else None
            self._set_str(name_key, token_hash, ex=ex)
            self._set_str(rec_key, record_json, ex=ex)
            return 1
        if "trigger:revoke:atomic" in script:
            name_key, rec_prefix, tomb_prefix = keys_and_args
            token_hash = self._get_str(name_key)
            if not token_hash:
                return None
            self._del(f"{rec_prefix}{token_hash}")
            self._del(name_key)
            self._set_str(f"{tomb_prefix}{token_hash}", "1")
            return token_hash
        if "trigger:restore:atomic" in script:
            name_key, rec_prefix, tomb_prefix, token_hash, record_json, ttl = keys_and_args
            ttl = int(ttl)
            if self._exists(f"{tomb_prefix}{token_hash}") == 1:
                return "skipped_tombstoned"
            rec_key = f"{rec_prefix}{token_hash}"
            current = self._get_str(name_key)
            ex = ttl if ttl > 0 else None

            def _write_pair() -> None:
                self._set_str(name_key, token_hash, ex=ex)
                self._set_str(rec_key, record_json, ex=ex)

            if current == token_hash:
                _write_pair()
                return "updated"
            if self._exists(rec_key) == 1:
                return "hash_conflict"
            if current:
                self._del(f"{rec_prefix}{current}")
                _write_pair()
                return "updated"
            _write_pair()
            return "created"
        if "trigger:tombstone:atomic" in script:
            tomb_key, rec_prefix, name_prefix, token_hash = keys_and_args
            self._set_str(tomb_key, "1")
            rec_key = f"{rec_prefix}{token_hash}"
            record = self._get_str(rec_key)
            if not record:
                return 0
            self._del(rec_key)
            name = json.loads(record).get("name")
            if name:
                name_key = f"{name_prefix}{name}"
                if self._get_str(name_key) == token_hash:
                    self._del(name_key)
            return 1
        raise NotImplementedError("FakeRedis.eval only emulates the register/unregister/trigger scripts")

    def pipeline(self) -> _FakePipeline:
        return _FakePipeline(self)


def make_client_ctx(fake: FakeRedis):
    @asynccontextmanager
    async def _ctx(client_cls, settings=None, *, fresh=False, **kwargs):
        yield fake

    return _ctx


@pytest.fixture
def fake_redis() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
async def lua_redis(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[aioredis.FakeRedis]:
    """A Lua-executing fake Redis behind ``RedisHooksManager``'s ``client_ctx`` seam.

    It runs the manager's real scripts (the hook-run store's included) and decodes responses as
    the kit's real client does.
    """
    from tai42_skeleton.hooks.managers import redis_hooks_manager as redis_module

    client = aioredis.FakeRedis(decode_responses=True)

    @asynccontextmanager
    async def _ctx(client_cls, settings=None, *, fresh=False, **kwargs):
        yield client

    monkeypatch.setattr(redis_module, "client_ctx", _ctx)
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
def make_ctx():
    return make_client_ctx


class _FakeResourceManager:
    """Renders by returning inline ``content`` (or a per-id mapping), recording
    every call so a test can assert the firing path rendered condition + expr. An
    unmapped id is the loud not-found the real manager raises."""

    def __init__(self, by_id: dict | None = None) -> None:
        self._by_id = by_id or {}
        self.calls: list = []

    async def render_templated_text(self, text, locale=None):
        self.calls.append((text.content, text.id, text.kwargs))
        if text.id is not None:
            if text.id not in self._by_id:
                raise TemplateNotFoundError(
                    f"references stored id {text.id!r}, which could not be fetched: Template {text.id!r} not found."
                )
            return self._by_id[text.id]
        return text.content


class _FakeTools:
    def __init__(self, raise_for: set[str] | None = None) -> None:
        self.runs: list = []
        self.extras: list = []
        self._raise_for = raise_for or set()

    async def run_tool(self, name, tool_input, *, offload_sync=False, extras=None):
        self.runs.append((name, tool_input))
        self.extras.append(dict(extras or {}))
        if name in self._raise_for:
            raise RuntimeError(f"tool {name} failed")
        return {"ok": True}


class _FakeInteractions:
    """The interactions facade the hook door drives through: a fake ``visit`` that deposits the door
    binding around ``start`` alone, notifies ``on_act`` before a start as the real visit does, and
    an empty ``$parked`` source. ``settle_visit_claim`` answers the ids a test lists in ``gone``."""

    def __init__(self) -> None:
        self.visit_calls: list = []
        self.parked: list = []
        self.gone: set[str] = set()
        self.settle_calls: list = []

    async def settle_visit_claim(self, act):
        self.settle_calls.append(act)
        return tuple(i for i in act.interaction_ids if i in self.gone)

    async def list_parked_for(self, context):
        return list(self.parked)

    async def visit(
        self, *, target_name, cancel, resume, start, extras, state_binding=None, receives_outcome=True, on_act=None
    ):
        from tai42_contract.interactions import VisitAct, VisitOutcome
        from tai42_contract.tools import (
            ToolInvocation,
            reset_current_tool_invocation,
            set_current_tool_invocation,
        )

        self.visit_calls.append(
            SimpleNamespace(
                target_name=target_name,
                cancel=cancel,
                resume=resume,
                extras=dict(extras),
                state_binding=state_binding,
                receives_outcome=receives_outcome,
                started=start is not None,
            )
        )
        result = None
        if start is not None:
            if on_act is not None:
                await on_act(VisitAct(action="start", interaction_ids=(), phase="before"))
            token = (
                set_current_tool_invocation(ToolInvocation(tool_name=target_name, state_binding=state_binding))
                if state_binding is not None
                else None
            )
            try:
                result = await start(extras)
            finally:
                if token is not None:
                    reset_current_tool_invocation(token)
        return VisitOutcome(
            action="started" if start is not None else "none",
            kind="result" if start is not None else "none",
            result=result,
        )


class _FakeStorage:
    def __init__(self, resource_manager: _FakeResourceManager) -> None:
        self.resource_manager = resource_manager


class _FakeApp:
    def __init__(self, *, by_id: dict | None = None, raise_tools: set[str] | None = None) -> None:
        self.resource_manager = _FakeResourceManager(by_id)
        self.storage = _FakeStorage(self.resource_manager)
        self.tools = _FakeTools(raise_tools)
        self.interactions = _FakeInteractions()


@pytest.fixture
def make_app(monkeypatch: pytest.MonkeyPatch):
    """Factory binding a fake ``tai42_app`` impl for the test. Each binding is SCOPED,
    so teardown restores what another suite had bound rather than unbinding outright.

    The ``by_id`` resources are also what the storage provider holds, so the register
    door's stored-id check finds them."""
    from tai42_contract.app import tai42_app
    from tests._fakes.recording_storage import MappedStorage

    with ExitStack() as stack:

        def _make(*, by_id: dict | None = None, raise_tools: set[str] | None = None) -> _FakeApp:
            app = _FakeApp(by_id=by_id, raise_tools=raise_tools)
            install_held_stored_files(monkeypatch, MappedStorage(dict(by_id or {})))
            stack.enter_context(tai42_app.bound(app))
            return app

        yield _make
