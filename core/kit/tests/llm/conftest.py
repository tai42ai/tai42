"""Shared helpers and fixtures for the LLM test suites.

The kit builds the checkpoint saver's redis client itself from a resolved URL and
injects it, so the checkpoint suites assert two things: where an injected client
points, and how many times it is closed. The ``noop_monitoring`` fixture binds an
app whose monitoring writer is a fail-safe no-op with no live trace, so a test
that invokes a classifier (which records every call as a model call) or a saver
the kit hands out (which times its store waits inside a live trace) has the
monitoring facet available without asserting on it; the ``writer`` fixture binds
a real OTel writer over the ``exporter`` fixture instead, for a test that reads
what it recorded.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from importlib import import_module
from types import SimpleNamespace
from typing import Any

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from tai42_contract.monitoring import MonitoringObservation

from tai42_kit.monitoring.otel import OtelWriter
from tai42_kit.monitoring.testing import span_to_observation

from ..bound_monitoring import bound_monitoring_writer
from ._provider_stub import ProviderStub, running_provider_stub

# The probe checkpoint stores register at import, so every registry-wide parametrisation sees them.
import_module(".probe_store", __package__)


class _NoopSpan:
    @property
    def id(self) -> str:
        return "noop-span"

    def update(self, **_: Any) -> None:
        pass

    def set_trace_metadata(self, **_: Any) -> None:
        pass


class _NoopMonitoringWriter:
    """A monitoring writer whose ``start_span`` yields a no-op span handle and that holds no live trace."""

    def current_trace_id(self) -> None:
        return None

    @contextmanager
    def start_span(self, **_: Any) -> Iterator[_NoopSpan]:
        yield _NoopSpan()


@pytest.fixture
def exporter() -> InMemorySpanExporter:
    """An in-memory span exporter the test reads its finished spans from."""
    return InMemorySpanExporter()


@pytest.fixture
def writer(monkeypatch: pytest.MonkeyPatch, exporter: InMemorySpanExporter) -> Iterator[OtelWriter]:
    """An OTel writer over ``exporter`` with its processor self-metrics on, the bound app's active monitoring writer."""
    monkeypatch.setenv("OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED", "true")
    w = OtelWriter(exporter=exporter)
    with bound_monitoring_writer(w):
        yield w
    w.shutdown()


def finished_observations(writer: OtelWriter, exporter: InMemorySpanExporter) -> list[MonitoringObservation]:
    """Each span ``writer`` finished into ``exporter``, read as a monitoring observation."""
    writer.flush()
    return [span_to_observation(s) for s in exporter.get_finished_spans()]


@pytest.fixture
def noop_monitoring() -> Iterator[None]:
    """Bind an app exposing a no-op monitoring writer for the test's duration."""
    with bound_monitoring_writer(_NoopMonitoringWriter()):
        yield


@pytest.fixture
def restored_checkpoint_providers() -> Iterator[None]:
    """Restore the checkpoint provider registry, and the instances it built, after a test that registers its own."""
    from tai42_kit.llm.checkpoint import providers

    with providers.registrations_kept():
        yield


class NodeFailureError(Exception):
    """A step's failure carrying the id of the step that raised it and whatever else is ``held`` by name."""

    def __init__(self, message: str, node_id: str, **held: Any) -> None:
        super().__init__(message)
        self.node_id = node_id
        vars(self).update(held)


def install_counting_encode(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Note one entry for each value the msgpack value encoding encodes; the encoding itself still runs."""
    from tai42_kit.llm.checkpoint.value_encoding import MsgpackValueEncoding

    encodes: list[int] = []
    original_encode = MsgpackValueEncoding.encode

    def counting_encode(self: Any, value: Any) -> Any:
        encodes.append(1)
        return original_encode(self, value)

    monkeypatch.setattr(MsgpackValueEncoding, "encode", counting_encode)
    return encodes


#: The metadata a test checkpoint is put with, its ``step`` set per put.
CHECKPOINT_METADATA: dict[str, Any] = {"source": "loop", "step": 0, "parents": {}}


async def put_checkpoint(
    saver: Any, config: Any, previous: Any, values: dict[str, Any], changed: dict[str, Any]
) -> Any:
    """Put through ``saver`` the checkpoint after ``previous`` (``None``: the first) holding ``values``, its
    ``changed`` channels at their new versions; returns the saved config and ``(checkpoint, step)``, the next
    put's ``previous``."""
    from langgraph.checkpoint.base import create_checkpoint, empty_checkpoint

    checkpoint = empty_checkpoint() if previous is None else create_checkpoint(previous[0], None, previous[1] + 1)
    versions = dict(previous[0]["channel_versions"]) if previous is not None else {}
    versions.update(changed)
    checkpoint["channel_values"] = values
    checkpoint["channel_versions"] = versions
    step = 0 if previous is None else previous[1] + 1
    saved = await saver.aput(config, checkpoint, {**CHECKPOINT_METADATA, "step": step}, changed)
    return saved, (checkpoint, step)


def client_target(client: Any) -> str:
    """The ``host:port/db`` an (unconnected) redis-py client is pointed at.

    redis-py records only the components the URL named, so the redis defaults
    fill in the rest — exactly as the client itself would resolve them.
    """
    kwargs = client.connection_pool.connection_kwargs
    return f"{kwargs.get('host', 'localhost')}:{kwargs.get('port', 6379)}/{kwargs.get('db', 0)}"


class SpyClient:
    """Stands in for the redis client the kit builds, counting its closes."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.closes = 0

    async def aclose(self) -> None:
        self.closes += 1


def install_spy_client(monkeypatch) -> list[SpyClient]:
    """Make the kit's async Redis client builder hand back close-counting spies."""
    from tai42_kit.clients.impl import redis as redis_impl

    built: list[SpyClient] = []

    def _from_url(url: str, **kwargs: Any) -> SpyClient:
        client = SpyClient(url)
        built.append(client)
        return client

    monkeypatch.setattr(redis_impl, "async_redis_from_url", _from_url)
    return built


def install_fake_named_pool(monkeypatch) -> tuple[dict[str, Any], list[bool]]:
    """Route ``_open_named_pool`` through fakes so a postgres checkpoint test can
    assert the pool build (conninfo, sizes, name, per-connection kwargs) and its awaited
    fill without a live server.

    The checkpoint factories build their pool through
    ``tai42_kit.clients.impl.postgres._open_named_pool``, which probes the first
    connection with the real driver before it builds the pool. Faking the driver's
    ``connect`` and the kit pool class on that module exercises the shared seam
    (probe, ``wait=True`` fill, checkout-time check, close-on-failure) end to end.

    Returns the pool's captured build kwargs (including ``open_wait``) and a close log.
    """
    from tai42_kit.clients.impl import postgres as pg

    captured: dict[str, Any] = {}
    closed: list[bool] = []

    class _FakeProbe:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def _fake_connect(conninfo):
        captured["probe_dsn"] = conninfo
        return _FakeProbe()

    class _FakeCursor:
        async def fetchone(self):
            return {"locked": True}

    class _FakeConn:
        # Answers the setup lock's statements: the try-lock is granted, the unlock accepted.
        async def execute(self, query, params=None):
            return _FakeCursor()

    class _FakeConnCtx:
        async def __aenter__(self):
            return _FakeConn()

        async def __aexit__(self, *a):
            return False

    class _FakePool:
        @staticmethod
        async def check_connection(conn):
            pass

        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def open(self, *, wait=False, timeout=None):
            captured["open_wait"] = wait

        def connection(self):
            return _FakeConnCtx()

        async def close(self):
            closed.append(True)

    monkeypatch.setattr(pg.AsyncConnection, "connect", _fake_connect)
    monkeypatch.setattr(pg, "_CancelSurfacingPool", _FakePool)
    return captured, closed


def install_refusing_probe(monkeypatch, refusals: int) -> list[str]:
    """Make the first ``refusals`` first-connection probes fail as a down server does.

    Call after :func:`install_fake_named_pool`: each probe is recorded, the first
    ``refusals`` raise ``psycopg.OperationalError`` and the rest reach the fake probe.
    Returns the DSN of every probe made.
    """
    import psycopg

    from tai42_kit.clients.impl import postgres as pg

    fake_connect = pg.AsyncConnection.connect
    attempts: list[str] = []

    async def _connect(conninfo):
        attempts.append(conninfo)
        if len(attempts) <= refusals:
            raise psycopg.OperationalError("connection refused")
        return await fake_connect(conninfo)

    monkeypatch.setattr(pg.AsyncConnection, "connect", _connect)
    return attempts


def redis_retry_of(client: Any) -> Any:
    """The retry the kit attached to an (unconnected) redis-py client's connections."""
    return client.connection_pool.connection_kwargs.get("retry")


@pytest.fixture
def stub() -> Iterator[ProviderStub]:
    """A running stand-in for every provider's API, the kit's model caches empty around it."""
    with running_provider_stub() as server:
        yield server


@pytest.fixture
def mistral_token_count_by_length(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mistral's embedding model counts tokens with the library's own offline stand-in, not a downloaded tokenizer."""
    from langchain_mistralai import embeddings

    offline = SimpleNamespace(from_pretrained=lambda _name: embeddings.DummyTokenizer())
    monkeypatch.setattr(embeddings, "Tokenizer", offline)
