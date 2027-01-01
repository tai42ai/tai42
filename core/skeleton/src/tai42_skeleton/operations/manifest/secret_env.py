"""The combined secret-env + manifest-marker write door and its pointer/key helpers."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, cast

from tai42_contract.app.responses import ApplyResponse
from tai42_contract.errors import UnavailableError
from tai42_contract.secrets import SecretText
from tai42_kit.settings import fold_env_name, unknown_owned_env_keys
from tai42_kit.utils.data.env_markers import format_env_marker

from tai42_skeleton.app.boot_rules import translate_config_invariants
from tai42_skeleton.config.boundary import ENV_KEY_RE, EnvKeyClasses
from tai42_skeleton.config.deployment_env import DeploymentOwnership, known_fleet_env
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.operations import BadRequestError, ConflictError, UpstreamError, operation
from tai42_skeleton.operations._broadcast import apply_response
from tai42_skeleton.operations.errors import translate_orphan_env_write
from tai42_skeleton.settings.env_secret_marks import SECRET_MARKS_ENV_VAR, merge_secret_marks
from tai42_skeleton.settings.owned_settings import register_owned_settings_groups

from .models import _ENV_KEY_START, _NON_ENV_KEY_CHAR, SetMcpSecretEnv


def _parse_manifest_pointer(pointer: str) -> list[str]:
    """Split a slash-delimited, no-leading-slash manifest pointer into segments, enforcing mcp-only authority.

    The HEAD segment MUST be ``mcp`` (a loud 400 like
    ``set_mcp_config``'s), and the pointer must address a leaf UNDER ``mcp`` (at least
    one segment past the head). A leading slash, an empty segment, or a wrong head is a
    loud 400.
    """
    segments = pointer.split("/")
    if not segments or segments[0] != "mcp":
        raise BadRequestError(
            f"manifest_pointer head segment must be 'mcp' (slash-delimited, no leading slash); got {pointer!r}"
        )
    if len(segments) < 2 or any(seg == "" for seg in segments):
        raise BadRequestError(
            f"manifest_pointer must address a leaf under 'mcp' with no empty segments; got {pointer!r}"
        )
    return segments


# The root a generated key moves under when its hint lands under an owned settings prefix.
_GENERATED_KEY_ROOT = "SECRET"


def _derive_secret_env_key(key_hint: str, taken: Callable[[str], bool]) -> str:
    """Derive a valid, unique, writable env KEY from ``key_hint`` (a key_hint-based name).

    The hint is uppercased and reduced to the shell-identifier charset; an empty or
    non-identifier result falls back to ``SECRET``. The name is then made unique against
    ``taken`` (it holds a stored env key, a key the deployment sets, an X-band key and every name
    that sets a registered settings field, all compared folded, as the settings layer matches
    names) by appending ``_2``, ``_3``, … — so a generated key never clobbers an existing key nor
    collides with a name no env write may set. A name the owned-prefix audit would refuse (under
    an owned settings prefix, accepted by no group) is minted under ``SECRET_`` instead; when that
    is refused too, no generated key can be written and a ``ValueError`` asks for an explicit key.
    The value is NEVER derived from the secret and is never returned to the caller.
    """
    base = _NON_ENV_KEY_CHAR.sub("_", key_hint).strip("_").upper()
    if not base or not _ENV_KEY_START.match(base):
        base = f"{_GENERATED_KEY_ROOT}_{base}".rstrip("_") if base else _GENERATED_KEY_ROOT
    register_owned_settings_groups()
    candidate = _unique_env_key(base, taken)
    if unknown_owned_env_keys([candidate]):
        candidate = _unique_env_key(f"{_GENERATED_KEY_ROOT}_{base}", taken)
    if unknown_owned_env_keys([candidate]):
        raise ValueError(
            f"no env key generated from key_hint {key_hint!r} lies outside every owned settings prefix "
            f"(last candidate {candidate!r}); provide an explicit 'key'"
        )
    return candidate


def _unique_env_key(base: str, taken: Callable[[str], bool]) -> str:
    """``base``, or the first ``base_<n>`` (n from 2) ``taken`` does not hold."""
    candidate = base
    suffix = 2
    while taken(candidate):
        candidate = f"{base}_{suffix}"
        suffix += 1
    return candidate


def _resolve_secret_env_key(
    explicit: str | None, hint: str | None, value: str, stored: dict[str, str], ownership: DeploymentOwnership
) -> str:
    """Resolve the env KEY a secret is stored under: exactly one of an EXPLICIT ``explicit`` key or a ``hint``.

    ``hint`` is a base to generate from (``key | key_hint``).
    An explicit key is validated to the shell-identifier charset (an odd value is a loud
    ``ValueError`` → 400) and REFUSED if it collides with an existing stored key holding a
    DIFFERENT value (never a silent overwrite of a live secret; an identical value is an
    idempotent re-send, no collision). A generated key is made unique against the stored keys,
    the keys the deployment sets by ``ownership``, the X band, AND every name that sets a
    registered settings field, so it never clobbers a stored key nor SHADOWS a registered var, and
    lies outside every owned settings prefix so the env write accepts it. Raises
    ``ValueError`` (the op maps it to a 400).
    """
    if (explicit is None) == (hint is None):
        raise ValueError("provide exactly one of 'key' (explicit) or 'key_hint' (to generate from)")
    if explicit is not None:
        if not ENV_KEY_RE.fullmatch(explicit):
            raise ValueError(f"invalid env key {explicit!r}: must match {ENV_KEY_RE.pattern!r}")
        if explicit in stored and stored[explicit] != value:
            raise ValueError(
                f"explicit key {explicit!r} collides with an existing stored env key holding a "
                "different value — refusing to silently overwrite a live secret"
            )
        return explicit
    stored_names = frozenset(fold_env_name(key) for key in stored)
    classes = EnvKeyClasses()

    def taken(key: str) -> bool:
        return (
            fold_env_name(key) in stored_names
            or ownership.owns(key)
            or classes.x_band(key)
            or classes.sets_a_field(key)
        )

    return _derive_secret_env_key(cast("str", hint), taken)


def _set_marker_at_pointer(document: dict[str, Any], segments: list[str], marker: str) -> None:
    """Set ``document`` at the location named by ``segments`` (head ``mcp``) to ``marker``.

    A numeric segment indexes a list (in range, else a loud ``ValueError``); a non-numeric
    segment keys a mapping — a missing mapping key is created (as a list when the next
    segment is numeric, else a mapping) so a NEW leaf under an existing MCP entry can be
    written. Pure / re-runnable: it only edits ``document`` (the external-store 409-replay contract).
    A path that traverses a non-container, or a numeric segment out of range, is a
    ``ValueError`` the door maps to a 400.
    """
    node: Any = document
    for depth, seg in enumerate(segments[:-1]):
        nxt = segments[depth + 1]
        if isinstance(node, list):
            node = node[_pointer_index(node, seg, segments)]
        elif isinstance(node, dict):
            if seg not in node:
                node[seg] = [] if nxt.isdigit() else {}
            node = node[seg]
        else:
            raise ValueError(f"manifest_pointer traverses a non-container at {seg!r} in {'/'.join(segments)!r}")  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour
    last = segments[-1]
    if isinstance(node, list):
        node[_pointer_index(node, last, segments)] = marker
    elif isinstance(node, dict):
        node[last] = marker
    else:
        raise ValueError(f"manifest_pointer traverses a non-container at {last!r} in {'/'.join(segments)!r}")  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour


def _pointer_index(node: list[Any], segment: str, segments: list[str]) -> int:
    """A numeric list-index segment resolved against ``node``.

    A non-numeric or out-of-range segment is a loud ``ValueError`` (→ 400).
    """
    if not segment.isdigit():
        raise ValueError(f"manifest_pointer segment {segment!r} must be a list index in {'/'.join(segments)!r}")
    index = int(segment)
    if index >= len(node):
        raise ValueError(f"manifest_pointer list index {index} out of range in {'/'.join(segments)!r}")
    return index


@operation(
    summary="Write a secret env value and its manifest !ENV marker together, then reload",
    tags=["manifest"],
    destructive=True,
    reload_gated=True,
    holds_writer_exit=True,
    errors=[BadRequestError, ConflictError, UnavailableError, UpstreamError],
    request_model=SetMcpSecretEnv,
    response_model=ApplyResponse,
)
async def set_mcp_secret_env(
    value: SecretText, manifest_pointer: str, key: str | None = None, key_hint: str | None = None
) -> Any:
    """Store a pasted secret as an env value and reference it from the manifest by a marker.

    The env KEY is EITHER an explicit ``key`` OR generated from ``key_hint`` — exactly one
    (``key | key_hint``). Writes the secret ``value`` to the env store under that key AND
    marks the key secret (adding it to ``TAI_ENV_SECRET_KEYS``), and writes an ``!ENV ${KEY}``
    MARKER at ``manifest_pointer`` — all through the combined
    ``ConfigService.apply_env_and_change`` pipeline so the env write and the manifest mutate
    stay consistent. Partial-failure: a manifest-persist failure after the env write does
    NO rollback — the env write stands as an inert, re-runnable orphan and the op raises
    loudly. An explicit ``key`` colliding with an existing stored key holding a DIFFERENT value
    is a loud 400 naming the key; a generated key never shadows a registered settings
    ``env_var`` nor takes a name the deployment sets. The pointer's HEAD segment MUST be ``mcp``
    (loud 400 otherwise). The response is the ``reloadConfigResult`` shape; the resolved key is
    NEVER returned. A dangling
    ``!ENV`` / X-band refusal (the shared boundary validator, same as ``POST /api/mcp-config``)
    and a value its settings group refuses surface as a loud 400 naming the key, or the group
    where it refuses its settings as a whole. An explicit ``key`` that is a recycle-class
    setting rolls a worker recycle as every env write does (the response's ``recycle``; this
    worker recycles itself after replying when the roll converged and it needs its own restart).
    An ``mcp`` selection list whose ``!ENV`` marker would resolve so that a tool something still
    uses stops being picked is refused with a 409 naming the holders, a 503 with ``code``
    ``mcp-server-starting`` while the server's start is in progress or ``mcp-server-not-loaded``
    while this worker has not loaded the server, or a 502 with the recorded cause when this worker
    holds no listing for the server and its last start or bind failed, before anything is written.
    """
    segments = _parse_manifest_pointer(manifest_pointer)  # loud 400 on a non-mcp head

    service = ConfigService.from_app()

    async def prepare(stored: dict[str, str]) -> tuple[dict[str, str], Callable[[dict[str, Any]], None]]:
        # Runs INSIDE the ConfigService config-write lock, against the stored env read once
        # under that lock — so the key resolution and the secret-marks append are read-then-
        # write against a snapshot no concurrent combined op can clobber.
        #
        # Resolve the key: an explicit key (collision-refused) or generated from the hint
        # (unique against stored keys, the deployment's keys, the X band, and every registered
        # env_var). A bad key is a ValueError the op maps to a 400 below (raised before any write).
        # The pipeline resolved the fleet's ownership just before this call and nothing was
        # awaited since, so the fleet as last read is the one it judges the write by.
        ownership = DeploymentOwnership(*known_fleet_env())
        key_resolved = _resolve_secret_env_key(key, key_hint, value, stored, ownership)

        # Mark the new key secret: APPEND to the current marks read from the STORED env —
        # never the settings cache, which is stale until a reload and would clobber a mark a
        # prior op just added. Read→append→fold into the same write_env merge, order-stable.
        changes = {
            key_resolved: value,
            SECRET_MARKS_ENV_VAR: merge_secret_marks(stored.get(SECRET_MARKS_ENV_VAR), [key_resolved]),
        }
        marker = format_env_marker(key_resolved)

        def mutator(document: dict[str, Any]) -> None:
            _set_marker_at_pointer(document, segments, marker)

        return changes, mutator

    with translate_orphan_env_write(), translate_config_invariants(BadRequestError):
        try:
            result = await service.apply_env_and_change(prepare, manifest_pointer=manifest_pointer)
        except ValueError as exc:
            # A bad/colliding key from _resolve_secret_env_key (raised inside prepare, before
            # any write) or a boundary refusal (X-band / dangling marker) — a loud 400 either
            # way. A manifest-persist failure after the env write is the OrphanEnvWriteError
            # the surrounding context manager maps to a loud 500.
            raise BadRequestError(str(exc)) from exc
        return apply_response(result)
