"""The ``access_control`` backup section: principals, route mappings, patterns and api-key tokens.

The export carries every route mapping (public ones included), the dynamic-route
patterns, every principal with its own policy row, and every provisioned key merged with
its policy. The import restores the route mappings first, as one change of the route table (so every
scope a policy names has its routes, and a scope whose url the archive moves is stripped from no
key), then the principals (so a token's owner exists), then the tokens, through
:mod:`~tai42_skeleton.access_control.management` and (for the keys)
:mod:`~tai42_skeleton.access_control.api_key_lifecycle`.
The whole import runs inside :func:`~tai42_skeleton.access_control.policy_version.policy_write_batch`,
so the policy cache is invalidated once at the end — and still when a write part-way raises.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Any, Final

from pydantic import ValidationError
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM
from tai42_contract.backup import BackupSectionReport
from tai42_contract.template import TemplatedText
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.access_control import api_key_lifecycle, management, policy_version
from tai42_skeleton.access_control.deployment import DEPLOYMENT_KIND
from tai42_skeleton.access_control.policy_store import ac_policy_store
from tai42_skeleton.access_control.store import RouteRow
from tai42_skeleton.access_control.user import DeploymentPrincipalAdminError
from tai42_skeleton.backup.registry import BackupMode, _empty_report

# The policy a principal with no policy row exports, and the body a restored principal
# gets when its archive entry carries none. Copied with ``dict(...)`` at each use.
DEFAULT_POLICY_BODY: Final[Mapping[str, Any]] = MappingProxyType({"scopes": [], "policy_data": {}, "condition": None})


def _default_policy_body() -> dict[str, Any]:
    """A fresh mutable copy of :data:`DEFAULT_POLICY_BODY` (its list and dict copied too)."""
    body = dict(DEFAULT_POLICY_BODY)
    body["scopes"] = list(body["scopes"])
    body["policy_data"] = dict(body["policy_data"])
    return body


async def export_access_control() -> dict[str, Any]:
    """The section's export: ``scopes``, ``patterns``, ``principals`` and ``tokens``."""
    # Principals travel WITH their own policy row (the fingerprint-less role policy), so a
    # restore recreates the identity roster before re-minting the keys that belong to it.
    principals: list[dict[str, Any]] = []
    for principal in await management.list_principals():
        policy = await management.get_policy_body(principal["user_id"])
        created_at = principal.get("created_at")
        principals.append(
            {
                "user_id": principal["user_id"],
                "kind": principal["kind"],
                "display_name": principal["display_name"],
                "created_by": principal["created_by"],
                "disabled": principal["disabled"],
                "created_at": created_at.isoformat() if created_at is not None else None,
                "policy": policy or _default_policy_body(),
            }
        )

    return {
        # EVERY route mapping url -> value, public routes included (value
        # ``public_resource_id``), not the non-public-only ``get_all_existing_scopes``:
        # a public route must not restore as protected.
        "scopes": await management.get_all_route_mappings(),
        "patterns": await management.get_all_existing_patterns(),
        "principals": principals,
        "tokens": await management.get_all_existing_tokens_payload(),
    }


async def _standing_owner_id() -> str | None:
    """The id of the deployment's owner, the principal nobody created; ``None`` where none stands."""
    for principal in await management.list_principals():
        if principal["created_by"] is None and principal["kind"] != DEPLOYMENT_KIND:
            return principal["user_id"]
    return None


async def _restore_principals(payload: dict[str, Any], report: BackupSectionReport) -> None:
    """Restore the principals, so the token restore finds every owner provisioned.

    Each principal's own policy row (the fingerprint-less role policy) travels with it, and its
    row, its policy and its ``disabled`` flag land in one transaction. An existing principal is
    identity and is never overwritten; a missing/empty id or a store failure is a loud
    per-principal error. A policy the store refuses (a scope with no live route, a condition
    naming a stored template id the store lacks or a stored file not shared with everyone, read
    against the files as the storage section leaves them), a reserved identity, and an admin policy
    on the deployment's own principal leave nothing of the principal. The deployment's own
    principal restores from its archive row as any other.

    A deployment has one owner, the principal nobody created. Where one stands, the archive's
    owner restores as a principal the standing owner added, with its own policy and keys.

    A principal whose policy row already exists in Postgres (but whose principal row does
    not — a Redis-only loss recovered from a surviving Postgres) keeps the live policy: the
    policy rows in Postgres are the source of truth, matching the token restore, so the
    principal row is created and the exported policy body is not re-written. The archived
    ``disabled`` flag is then applied with the raw flip (no last-admin count), enabled or
    disabled: it is the authority, and the flip writes the policy's ``disabled`` projection
    from it whatever the archived or surviving policy carried. The flag lands with the
    principal, before the token step, so a later failure never leaves an archived
    disabled principal enabled; the token restore re-mints its keys onto it while it stays
    disabled.
    """
    archived = payload.get("principals") or []
    owner_id = await _standing_owner_id() if archived else None
    for principal in archived:
        user_id = principal.get("user_id")
        if not isinstance(user_id, str) or not user_id:
            report.errors.append(f"principal with missing or empty user_id: {user_id!r}")
            report.skipped += 1
            continue
        if await management.get_principal(user_id) is not None:
            report.details["skipped_existing"] += 1
            continue
        created_by = principal.get("created_by")
        names_owner = created_by is None and principal.get("kind") != DEPLOYMENT_KIND
        try:
            await management.restore_principal(
                user_id,
                principal["kind"],
                principal["display_name"],
                owner_id if names_owner else created_by,
                principal.get("policy") or _default_policy_body(),
                bool(principal.get("disabled")),
            )
        except (ValueError, KeyError, DeploymentPrincipalAdminError) as exc:
            report.errors.append(f"principal {user_id!r}: {exc}")
            report.skipped += 1
            continue
        if names_owner and owner_id is None:
            owner_id = user_id
        report.created += 1


def _canonical_archive_urls(urls: Iterable[str]) -> dict[str, str]:
    """Each archive route url mapped to its canonical form, refusing two urls with one canonical form.

    The route table holds canonical urls, so two archive rows that reduce to one url would
    overwrite each other — the archive is refused before the first write rather than restored
    with a row silently dropped. A url with no canonical form raises its ``MalformedPathError``.
    """
    from tai42_skeleton.access_control.path_canon import canonicalize_path

    canonical: dict[str, str] = {}
    seen: dict[str, str] = {}
    for url in urls:
        form = canonicalize_path(url)
        if form in seen:
            raise ValueError(
                f"access_control archive maps {seen[form]!r} and {url!r} to one canonical route {form!r}; "
                "refusing to restore"
            )
        seen[form] = url
        canonical[url] = form
    return canonical


async def _restore_routes(payload: dict[str, Any], mode: BackupMode, report: BackupSectionReport) -> None:
    """Restore the route mappings, public pins among them, as one change of the route table.

    They go before the principals and the tokens, which name scopes: a scope with no route is refused.
    A mapping its writer refuses (a page under a reserved prefix, a route public by its own
    declaration, the universal grant, a pattern that does not compile) is a loud per-url error; the
    rest restores. ``details["rewritten_keys"]`` counts the policies a scope the change emptied was
    stripped from, each recorded as a new policy version.
    """
    scopes = payload.get("scopes") or {}
    if not scopes:
        return
    patterns = payload.get("patterns") or {}
    canonical = _canonical_archive_urls(scopes)
    existing_urls = (await management.get_all_route_mappings()).keys()
    routes: list[RouteRow] = []
    for url, value in scopes.items():
        existed = canonical[url] in existing_urls
        if existed and mode == "skip":
            report.details["skipped_existing"] += 1
            continue
        try:
            routes.append(management.checked_route(value, url, patterns.get(url)))
        except ValueError as exc:
            report.errors.append(f"route {url!r}: {exc}")
            report.skipped += 1
            continue
        if existed:
            report.updated += 1
        else:
            report.created += 1
    if not routes:
        return
    change = await management.place_routes(routes)
    for user_id, body in change.rewritten.items():
        await ac_policy_store().write(user_id, body)
    report.details["rewritten_keys"] = len(change.rewritten)


async def import_access_control(payload: dict[str, Any], mode: BackupMode) -> BackupSectionReport:
    """Restore the section's export under ``mode`` and return its report.

    ``skip`` leaves an already-mapped route url as it stands; ``overwrite`` re-maps it.
    Principals and tokens are create-only under both modes.
    """
    report = _empty_report()
    report.details["new_api_keys"] = []
    report.details["rewritten_keys"] = 0

    # Every write below records its change; the policy cache is invalidated once at the end,
    # and still when a write part-way raises.
    async with policy_version.policy_write_batch():
        await _restore_routes(payload, mode, report)
        await _restore_principals(payload, report)
        await _restore_tokens(payload, report)
    return report


async def _restore_token(token: dict[str, Any], report: BackupSectionReport) -> None:
    """Restore one exported api-key token, minting a fresh key and recording its plaintext.

    A user id with a live key or an account row is a clean ``skipped_existing``; an orphaned
    policy row (its identity record gone) is re-minted onto the surviving policy; a user id
    with no policy row is minted fresh with the owner threaded from the token's management
    home and with the archived fingerprint, so what was bound to the key runs as the restored
    one. A token with no owner claim is an ownerless key row — a loud per-token error,
    never re-minted ownerless.
    """
    user_id = token.get("user_id")
    if not isinstance(user_id, str) or not user_id:
        report.errors.append(f"token with missing or empty user_id: {user_id!r}")
        report.skipped += 1
        return
    description = token.get("description", "")
    state = await management.api_key_state(user_id)
    if state in ("live", "account"):
        report.details["skipped_existing"] += 1
        return
    owner_user_id = (token.get("policy_data") or {}).get(OWNER_USER_ID_CLAIM)
    if state != "orphaned" and not (isinstance(owner_user_id, str) and owner_user_id):
        report.errors.append(f"token {user_id!r}: no owner claim (ownerless key; re-initialize the deployment)")
        report.skipped += 1
        return
    try:
        if state == "orphaned":
            api_key = await api_key_lifecycle.remint_orphaned_api_key(user_id, description)
        else:
            assert isinstance(owner_user_id, str)  # noqa: S101 — narrowed by the guard above
            stored_condition = token.get("condition")
            # Parse the stored templated-text document back through the contract so a
            # malformed one is refused here, never restored as a silently dropped condition.
            try:
                condition = TemplatedText.model_validate(stored_condition) if stored_condition is not None else None
            except ValidationError as exc:
                report.errors.append(f"token {user_id!r}: {refusals_text(TemplatedText, exc)}")
                report.skipped += 1
                return
            api_key, _committed_body, _fingerprint = await api_key_lifecycle.add_user_api_key(
                user_id,
                description,
                token.get("scopes") or [],
                token.get("policy_data"),
                condition,
                owner_user_id=owner_user_id,
                # A key outlives its owner being disabled, so an archive can hold a disabled
                # owner's key: it is re-minted onto the owner as restored, still disabled.
                owner_may_be_disabled=True,
                key_fingerprint=(token.get("policy_data") or {}).get(KEY_FINGERPRINT_CLAIM),
            )
    except ValueError as exc:
        # Per-token failure (collided id, absent scope, bad condition) surfaced loudly.
        report.errors.append(f"token {user_id!r}: {exc}")
        report.skipped += 1
        return
    report.created += 1
    report.details["new_api_keys"].append({"user_id": user_id, "description": description, "api_key": api_key})


async def _restore_tokens(payload: dict[str, Any], report: BackupSectionReport) -> None:
    """Restore every exported api-key token (see :func:`_restore_token`).

    API-key hashes are one-way, so a restore mints BRAND-NEW keys and surfaces each
    plaintext in ``new_api_keys``.
    """
    for token in payload.get("tokens") or []:
        await _restore_token(token, report)
