"""The live Redis (JSON + search modules) the Redis checkpoint tests run against: the checkpoint saver needs RedisJSON
and RediSearch, which no fake provides."""

from __future__ import annotations

from ..env_gated_tiers import require_real_redis  # noqa: TID252 shared across the suite's packages


def real_redis_url() -> str:
    """The live Redis URL; fails the calling test when none is given."""
    return require_real_redis("the checkpoint saver's RedisJSON and RediSearch, a Redis 8 or Redis Stack")
