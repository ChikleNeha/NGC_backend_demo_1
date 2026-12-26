"""Sliding window rate limits in Redis (spec 5.9). Auth routes fail closed."""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from uuid import uuid4

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.api.errors import AppError, ErrorCode

# Checks every rule first and records the hit only if all of them pass.
SLIDING_WINDOW = """
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
local blocked, wait = 0, 0
local tight, tight_remaining, tight_reset = 1, -1, 0
for i, key in ipairs(KEYS) do
  local limit = tonumber(ARGV[2 * i])
  local window = tonumber(ARGV[2 * i + 1])
  redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
  local count = redis.call('ZCARD', key)
  local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
  local reset = window
  if oldest[2] then reset = tonumber(oldest[2]) + window - now end
  if count >= limit then
    if reset > wait then blocked, wait = i, reset end
  else
    local remaining = limit - count - 1
    if tight_remaining < 0 or remaining < tight_remaining then
      tight, tight_remaining, tight_reset = i, remaining, reset
    end
  end
end
if blocked > 0 then return {0, blocked, 0, wait} end
for i, key in ipairs(KEYS) do
  redis.call('ZADD', key, now, ARGV[1])
  redis.call('PEXPIRE', key, ARGV[2 * i + 1])
end
return {1, tight, tight_remaining, tight_reset}
"""


@dataclass(frozen=True)
class Rule:
    name: str
    limit: int
    window_seconds: int


@dataclass(frozen=True)
class Decision:
    allowed: bool
    rule: Rule  # the blocking rule, or the one closest to its limit
    remaining: int
    reset_seconds: int

    def headers(self) -> dict[str, str]:
        return {
            "RateLimit-Limit": str(self.rule.limit),
            "RateLimit-Remaining": str(self.remaining),
            "RateLimit-Reset": str(self.reset_seconds),
        }

    def raise_if_blocked(self) -> None:
        if not self.allowed:
            raise AppError(
                ErrorCode.RATE_LIMITED, retry_after=self.reset_seconds, headers=self.headers()
            )


class RateLimiter:
    def __init__(self, redis: Redis) -> None:
        self._script = redis.register_script(SLIDING_WINDOW)

    async def hit(self, checks: Sequence[tuple[Rule, str]]) -> Decision:
        """Count one request against every (rule, key). Keys must be hashes or ids, never PII."""
        keys = [f"rl:{rule.name}:{key}" for rule, key in checks]
        args: list[str | int] = [uuid4().hex]
        for rule, _ in checks:
            args += [rule.limit, rule.window_seconds * 1000]
        try:
            allowed, index, remaining, reset_ms = await self._script(keys=keys, args=args)
        except RedisError:
            raise AppError(ErrorCode.DEPENDENCY_UNAVAILABLE) from None
        return Decision(
            allowed=bool(allowed),
            rule=checks[index - 1][0],
            remaining=remaining,
            reset_seconds=math.ceil(reset_ms / 1000),
        )
