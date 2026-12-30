"""Settings and job (de)serializers for the arq backend.

``ArqSettings`` reads the ``ARQ_`` env group, carries its Redis connection as
:class:`ArqRedisSettings` (the kit's connection settings under ``ARQ_``), and mixes in
:class:`~tai42_kit.backend.BackendDispatchSettings`, the surface the host and
every execution backend must agree on for tool dispatch to meet
(``manifest_key`` / ``task_timeout`` / ``tool_name_arg``): the names, defaults
and reload classes are declared once there, under this group's own prefix.

The job (de)serializers define this backend's JSON wire format. A result payload
may carry values JSON cannot encode (above all the exception arq stores as a
failed job's result), so the serializer describes such a value in place as a
tagged mapping and the deserializer revives a failed result's tag into an
exception (``asyncio.CancelledError`` for a stored abort, ``RunTerminalFailed`` for a run that
failed with an outcome, stored beside the tag, :class:`TaskFailedError` otherwise). A result that is
a run's typed end is stored beside that type's name and revived as it. Job payloads stay strict: an
unserializable argument raises.

The key helpers cover only this backend's own Redis namespace (schedule hashes
and locks); arq's own keys use its public constants and ``Job`` API.
"""

from __future__ import annotations

import asyncio
import traceback
from collections.abc import Callable
from typing import Any

from arq.constants import default_queue_name
from pydantic import Field
from pydantic_core import to_jsonable_python
from pydantic_settings import SettingsConfigDict
from tai42_contract.interactions import RunTerminalFailed
from tai42_contract.secrets import SecretValue
from tai42_kit.backend import BackendDispatchSettings
from tai42_kit.backend.job_end import revived_end, revived_failure, stored_failure, typed_end_name
from tai42_kit.clients import RedisConnectionSettingsBase
from tai42_kit.settings import TaiBaseSettings, settings_cache
from tai42_kit.utils.json_bytes import json_bytes
from tai42_kit.utils.json_loads import platform_json_loads

# Marker key of the tagged in-place description an unserializable value serializes to.
UNSERIALIZABLE_KEY = "__tai_unserializable__"

# The fields a tagged description always carries besides the marker key.
_TAG_FIELDS = frozenset({"type", "repr", "cancelled", "traceback"})

# The full key set of arq's ``serialize_result`` payload dict; a job payload
# carries only a subset, so the full set identifies the result-store path.
_RESULT_PAYLOAD_KEYS = frozenset({"t", "f", "a", "k", "et", "s", "r", "st", "ft", "q", "id"})

# The keys of a stored result payload naming the typed end its result is, and holding the failed end of a
# run that failed with one. They lie beside the result, never in it, so no value a tool returns can pose as one.
_TYPED_END_KEY = "typed_end"
_RUN_FAILURE_KEY = "run_failure"


class TaskFailedError(Exception):
    """A task's stored failure, revived from the tagged description its exception serialized to.

    Carries the original exception's type name, ``repr``, and formatted traceback text when one
    was attached.
    """

    def __init__(self, error_type: str, error_repr: str, traceback_text: str | None) -> None:
        """Record the revived failure's ``error_type``, ``error_repr`` and optional ``traceback_text``."""
        super().__init__(error_repr if traceback_text is None else f"{error_repr}\n{traceback_text}")
        self.error_type = error_type
        self.error_repr = error_repr
        self.traceback_text = traceback_text


def _describe_unserializable(value: Any) -> dict[str, Any]:
    """The tagged in-place description of a value JSON cannot encode.

    A ``SecretValue`` refuses every transport by design: tagging it would leak a
    secret into the result store as a normal-looking value, so it raises instead.
    """
    if isinstance(value, SecretValue):
        raise TypeError("SecretValue refuses serialization transport")
    is_exception = isinstance(value, BaseException)
    return {
        UNSERIALIZABLE_KEY: True,
        "type": type(value).__qualname__,
        "repr": repr(value),
        "cancelled": isinstance(value, asyncio.CancelledError),
        "traceback": (
            "".join(traceback.format_exception(value)) if is_exception and value.__traceback__ is not None else None
        ),
    }


def _is_result_payload(payload: Any) -> bool:
    return isinstance(payload, dict) and payload.keys() >= _RESULT_PAYLOAD_KEYS


def _is_tagged(value: Any) -> bool:
    return isinstance(value, dict) and value.get(UNSERIALIZABLE_KEY) is True


def _revive_failure(tag: dict[str, Any]) -> BaseException:
    """Revive a failed result's tagged description into an exception instance."""
    missing = _TAG_FIELDS - tag.keys()
    if missing:
        raise ValueError(f"tagged unserializable result is missing fields {sorted(missing)}: {tag}")
    if tag["cancelled"]:
        return asyncio.CancelledError(tag["repr"])
    return TaskFailedError(tag["type"], tag["repr"], tag["traceback"])


def stored_json(value: Any, *, fallback: Callable[[Any], Any] | None = None, any_int: bool = False) -> bytes:
    """``value`` as the JSON bytes this backend stores, pydantic-aware; a value with no JSON form raises.

    So does an integer outside 64 bits, unless ``any_int``.
    """
    return json_bytes(to_jsonable_python(value, fallback=fallback), any_int=any_int)


def job_serializer(payload: Any) -> bytes:
    """Serialize a job payload to JSON bytes (pydantic-aware).

    In a result payload, a failed job's exception and any value JSON cannot encode
    serialize to their tagged description, an integer of any size is written whole,
    and beside the result a run's typed end is named and the outcome of a failed run
    stored. Job payloads stay strict: an unserializable argument raises (arq's
    ``SerializationError`` at enqueue).
    """
    if _is_result_payload(payload):
        result = payload["r"]
        if (name := typed_end_name(result)) is not None:
            payload = {**payload, _TYPED_END_KEY: name}
        elif not payload["s"] and isinstance(result, BaseException):
            # Described by hand: the encoder writes an exception of a type it knows, a dataclass, as bare fields.
            payload = {**payload, "r": _describe_unserializable(result)}
            if isinstance(result, RunTerminalFailed):
                payload[_RUN_FAILURE_KEY] = stored_failure(result)
        return stored_json(payload, fallback=_describe_unserializable, any_int=True)
    return stored_json(payload)


def job_deserializer(data: bytes) -> Any:
    """Deserialize JSON job bytes produced by :func:`job_serializer`.

    A failed result whose stored result is a tagged description is revived into
    an exception (``asyncio.CancelledError`` for a stored abort,
    :class:`TaskFailedError` otherwise); a malformed tag raises. A failed run's is
    its ``RunTerminalFailed``, with the :class:`TaskFailedError` as its cause. A tagged
    description inside a successful result is left as the mapping itself. A result
    stored as a run's typed end is revived as that end.
    """
    payload = platform_json_loads(data)
    if not _is_result_payload(payload):
        return payload
    if not payload["s"] and _is_tagged(payload["r"]):
        payload["r"] = _revive_failure(payload["r"])
        if _RUN_FAILURE_KEY in payload:
            failure = revived_failure(payload[_RUN_FAILURE_KEY])
            failure.__cause__ = payload["r"]
            payload["r"] = failure
    elif _TYPED_END_KEY in payload:
        payload["r"] = revived_end(payload[_TYPED_END_KEY], payload["r"])
    return payload


class ArqRedisSettings(RedisConnectionSettingsBase):
    """The arq backend's Redis connection, composed from the kit connection shape under ``ARQ_``.

    ``ARQ_REDIS_URL`` / ``ARQ_REDIS_MAX_CONNECTIONS`` fall back to the shared
    ``TAI_DEFAULT_*`` namespace when unset; the retry and the socket timeouts
    (``ARQ_RETRY_ATTEMPTS``, ``ARQ_RETRY_ON_TIMEOUT``, ``ARQ_SOCKET_TIMEOUT``,
    ``ARQ_SOCKET_CONNECT_TIMEOUT``) are read from ``ARQ_*`` alone.
    """

    model_config = SettingsConfigDict(env_prefix="ARQ_")

    # A running worker keeps the pool it built at boot.
    redis_url: str | None = Field(
        default="redis://localhost:6379/0",
        description=(
            "Redis URL of the arq task queue; unset falls back to TAI_DEFAULT_REDIS_URL, and with neither set the "
            "default applies."
        ),
        json_schema_extra={"reload": "recycle"},
    )
    socket_connect_timeout: float | None = Field(
        default=1,
        gt=0,
        description="Seconds a connect to the arq task queue Redis may take before the operation fails.",
    )


class ArqSettings(BackendDispatchSettings, TaiBaseSettings):
    """The ``ARQ_*`` backend config: the Redis connection, queue name, drain timeouts and key namespace."""

    model_config = SettingsConfigDict(
        env_prefix="ARQ_",
    )

    # The Redis connection both sides use, composed from the kit (a field, not a base).
    redis: ArqRedisSettings = Field(default_factory=ArqRedisSettings)
    # A running worker consumes the queue it started on.
    queue_name: str = Field(
        default=default_queue_name,
        description=(
            "Redis key of the arq queue the host sends tasks to and a worker started without a label consumes; a "
            "labelled queue is <queue_name>.<label>. Deployments sharing one Redis database set distinct values, none "
            "another's value followed by .<label>."
        ),
        json_schema_extra={"reload": "recycle"},
    )
    callback_timeout: int = Field(
        default=5, description="Seconds a callback task waits for the task before it to complete."
    )

    job_completion_wait: int = Field(
        default=300,
        description=(
            "Seconds a worker told to stop lets running tasks finish before it exits; 0 cancels them at once. Cover "
            "the longest task, and keep the deployment's termination grace period at least this long."
        ),
    )

    @property
    def arq_queue_registry_key(self) -> str:
        """The Redis set of derived queues this deployment has sent tasks to; the settings queue is implied."""
        return f"{self.queue_name}:queues"

    # -- own schedule namespace ------------------------------------------------

    @property
    def arq_schedule_hash(self) -> str:
        """The Redis hash key prefix for this plugin's schedule entries."""
        return f"{self.queue_name}:schedule:"

    def arq_schedule_key(self, name: str) -> str:
        """The Redis key for the schedule entry named ``name``."""
        return f"{self.arq_schedule_hash}{name}"

    @property
    def arq_schedule_pattern(self) -> str:
        """The Redis ``SCAN`` glob matching every schedule entry key."""
        return f"{self.arq_schedule_hash}*"

    def arq_schedule_lock_key(self, name: str) -> str:
        """The Redis lock key serializing writers of the schedule named ``name``."""
        return f"{self.queue_name}:lock:schedule:{name}"


@settings_cache
def arq_settings() -> ArqSettings:
    """The process-cached :class:`ArqSettings`."""
    return ArqSettings()
