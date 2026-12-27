"""Login rate limiting — failures-only, Redis-backed, fail-closed.

Only a FAILED attempt records against the counters, so a correct login is never
blocked and an attacker cannot lock a victim out. Two dimensions:

- per-account: a consecutive-failure counter; past the backoff threshold each
  further failure is answered with a wait, a capped exponential. A success clears it.
- per-IP: a fixed-window failure count across all emails from one source.

A failure's counts and the ends of their counters are written in one transaction, so
no counter is left without an end.

Every key carries the per-deployment ``redis_key_prefix`` namespace. A Redis
failure propagates (fail closed). The per-IP key is the kit's client bucket: the
direct peer unless the deployment declares its proxies
(``TAI_RATE_LIMIT_TRUSTED_PROXIES`` / ``TAI_RATE_LIMIT_TRUSTED_HOPS``), in which case
the forwarded client; an IPv6 client is bucketed by its /64.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_kit.clients import RedisConnectionSettings, client_ctx
from tai42_kit.clients.impl.redis import RedisClient, queue_window_count

if TYPE_CHECKING:
    from tai42_accounts_postgres.settings import AccountsSettings


class RateLimitedError(Exception):
    """Login throttled. ``retry_after`` is whole seconds until the next attempt."""

    def __init__(self, retry_after: int) -> None:
        """Store ``retry_after`` (whole seconds until the next attempt)."""
        super().__init__(f"login throttled; retry after {retry_after}s")
        self.retry_after = retry_after


class RateLimiter:
    """Failures-only login throttle over the injected Redis."""

    def __init__(self, redis_settings: RedisConnectionSettings, settings: AccountsSettings) -> None:
        """Bind the throttle to ``redis_settings`` and the accounts ``settings``."""
        self._redis_settings = redis_settings
        self._settings = settings

    def _redis(self) -> RedisConnectionSettings:
        return self._redis_settings

    def _account_key(self, email: str) -> str:
        return f"{self._settings.key_prefix}:acc:login:fail:{email}"

    def _ip_key(self, ip: str) -> str:
        return f"{self._settings.key_prefix}:acc:login:ip:{ip}"

    async def record_failure(self, email: str | None, ip: str) -> None:
        """Count a failed attempt and raise :class:`RateLimitedError` if over-limit.

        The per-IP dimension always applies; the per-account dimension applies only
        when ``email`` is given (password login). A route with no account behind the
        attempt (invite accept) passes ``email=None``, throttling per IP only.

        A Redis failure propagates (fail closed).
        """
        threshold = self._settings.login_backoff_threshold
        cap = self._settings.login_backoff_cap_seconds
        ip_max = self._settings.login_ip_max_attempts
        ip_window = self._settings.login_ip_window_seconds

        ip_key = self._ip_key(ip)

        async with client_ctx(RedisClient, self._redis()) as r, r.pipeline(transaction=True) as pipe:
            queue_window_count(pipe, ip_key, ip_window)
            pipe.ttl(ip_key)
            if email is not None:
                account_key = self._account_key(email)
                pipe.incr(account_key)
                # Counter decays after ``cap`` of inactivity so a dormant account
                # is not permanently escalated.
                pipe.expire(account_key, cap)
            ip_failures, _, ip_ttl, *account_results = await pipe.execute()

        retry_after = 0
        if account_results and account_results[0] > threshold:
            # The first wait lands on the failure after the threshold is crossed:
            # exponent starts at zero (1 s), doubling each failure, capped.
            retry_after = min(2 ** (account_results[0] - threshold - 1), cap)
        if ip_failures > ip_max:
            # Redis rounds the last half second of the window down to zero.
            retry_after = max(retry_after, ip_ttl, 1)

        if retry_after > 0:
            raise RateLimitedError(retry_after)

    async def clear(self, email: str) -> None:
        """Reset the per-account failure counter after a successful login.

        A Redis failure propagates (fail closed).
        """
        async with client_ctx(RedisClient, self._redis()) as r:
            await r.delete(self._account_key(email))
