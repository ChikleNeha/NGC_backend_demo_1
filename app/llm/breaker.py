"""Circuit breaker and Redis-backed state helpers (spec 7.3, 9).

State lives in Redis with a TTL so every worker shares it. When Redis is
unreachable the breaker falls back to process-local state and fails open:
a Redis outage must never block a citizen filing a complaint.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import SecretStr
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.config import Settings
from app.redis_client import create_redis_client

REDIS_OP_TIMEOUT_S = 0.25

_clients: dict[str, Redis] = {}


def redis_url_for(settings: Settings | None) -> str | None:
    if settings is None:
        return None
    raw = getattr(settings, "redis_cache_url", None)
    if raw is None:
        return None
    value = raw.get_secret_value() if isinstance(raw, SecretStr) else str(raw)
    return value or None


def get_redis(settings: Settings | None) -> Redis | None:
    url = redis_url_for(settings)
    if not url:
        return None
    client = _clients.get(url)
    if client is None:
        client = create_redis_client(SecretStr(url))
        _clients[url] = client
    return client


async def _wait(coro: Any) -> Any:
    return await asyncio.wait_for(coro, timeout=REDIS_OP_TIMEOUT_S)


def _redis_failure(error: Exception) -> bool:
    return isinstance(error, RedisError | OSError | TimeoutError | asyncio.TimeoutError)


async def redis_get(settings: Settings | None, redis: Redis | None, key: str) -> str | None:
    client = redis or get_redis(settings)
    if client is None:
        raise ConnectionError("redis is not configured")
    try:
        value = await _wait(client.get(key))
    except Exception as error:
        if _redis_failure(error):
            raise
        raise
    return value if isinstance(value, str) else None


async def redis_set(
    settings: Settings | None,
    redis: Redis | None,
    key: str,
    value: str,
    *,
    ttl_s: int,
) -> None:
    client = redis or get_redis(settings)
    if client is None:
        raise ConnectionError("redis is not configured")
    ttl = max(1, int(ttl_s))
    await _wait(client.set(key, value, ex=ttl))


async def redis_set_nx(
    settings: Settings | None,
    redis: Redis | None,
    key: str,
    value: str,
    *,
    ttl_s: int,
) -> bool:
    client = redis or get_redis(settings)
    if client is None:
        raise ConnectionError("redis is not configured")
    ttl = max(1, int(ttl_s))
    result = await _wait(client.set(key, value, ex=ttl, nx=True))
    return bool(result)


async def redis_delete(settings: Settings | None, redis: Redis | None, key: str) -> None:
    client = redis or get_redis(settings)
    if client is None:
        raise ConnectionError("redis is not configured")
    await _wait(client.delete(key))


async def redis_incrby(
    settings: Settings | None, redis: Redis | None, key: str, amount: int, *, ttl_s: int
) -> int:
    client = redis or get_redis(settings)
    if client is None:
        raise ConnectionError("redis is not configured")
    value = await _wait(client.incrby(key, amount))
    await _wait(client.expire(key, max(1, int(ttl_s))))
    return int(value)


def close_redis_clients() -> None:
    """Test helper: drop cached Redis clients so monkeypatched URLs are picked up."""
    _clients.clear()


@dataclass(frozen=True)
class BreakerConfig:
    failures: int = 5
    window_s: int = 30
    open_s: int = 20
    successes: int = 2


def breaker_config(settings: Settings) -> BreakerConfig:
    return BreakerConfig(
        failures=max(1, int(getattr(settings, "llm_breaker_failures", 5))),
        window_s=max(1, int(getattr(settings, "llm_breaker_window_s", 30))),
        open_s=max(1, int(getattr(settings, "llm_breaker_open_s", 20))),
        successes=max(1, int(getattr(settings, "llm_breaker_successes", 2))),
    )


def _empty_state() -> dict[str, Any]:
    return {"failures": [], "open_until": None, "half_successes": 0}


class CircuitBreaker:
    """Keyed by (provider, model). Open after N failures in the window, then half-open."""

    def __init__(
        self,
        config: BreakerConfig | None = None,
        *,
        settings: Settings | None = None,
        redis: Redis | None = None,
        clock: Callable[[], float] = time.monotonic,
        memory: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self._config = config or BreakerConfig()
        self._settings = settings
        self._redis = redis
        self._clock = clock
        self._memory = memory if memory is not None else {}

    @property
    def config(self) -> BreakerConfig:
        return self._config

    def _key(self, provider: str, model: str) -> str:
        return f"llm:cb:{provider}:{model}"

    def _ttl_s(self) -> int:
        return max(self._config.window_s, self._config.open_s) * 2 + 60

    async def _load(self, key: str) -> dict[str, Any] | None:
        try:
            raw = await redis_get(self._settings, self._redis, key)
        except Exception:
            stored = self._memory.get(key)
            return _empty_state() | stored if stored is not None else None
        if raw is None:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        state = _empty_state()
        failures = data.get("failures")
        if isinstance(failures, list):
            state["failures"] = [float(v) for v in failures if isinstance(v, int | float)]
        open_until = data.get("open_until")
        if isinstance(open_until, int | float):
            state["open_until"] = float(open_until)
        half = data.get("half_successes")
        if isinstance(half, int):
            state["half_successes"] = half
        return state

    async def _save(self, key: str, state: dict[str, Any] | None) -> None:
        if state is None:
            self._memory.pop(key, None)
            try:
                await redis_delete(self._settings, self._redis, key)
            except Exception:
                return
            return
        self._memory[key] = state
        try:
            await redis_set(
                self._settings,
                self._redis,
                key,
                json.dumps(state),
                ttl_s=self._ttl_s(),
            )
        except Exception:
            return

    def _prune(self, state: dict[str, Any], now: float) -> None:
        window = self._config.window_s
        state["failures"] = [
            float(t)
            for t in state.get("failures", [])
            if isinstance(t, int | float) and now - float(t) <= window
        ]

    async def is_open(self, provider: str, model: str) -> bool:
        key = self._key(provider, model)
        state = await self._load(key)
        if state is None:
            return False
        open_until = state.get("open_until")
        if isinstance(open_until, int | float):
            return self._clock() < float(open_until)
        return False

    async def record_failure(self, provider: str, model: str) -> None:
        now = self._clock()
        key = self._key(provider, model)
        state = await self._load(key) or _empty_state()
        open_until = state.get("open_until")
        if isinstance(open_until, int | float):
            if now < float(open_until):
                return
            # Half-open attempt failed: re-open immediately.
            state["open_until"] = now + self._config.open_s
            state["half_successes"] = 0
            await self._save(key, state)
            return
        self._prune(state, now)
        failures = state.get("failures", [])
        if not isinstance(failures, list):
            failures = []
        failures.append(now)
        state["failures"] = failures
        if len(failures) >= self._config.failures:
            state["open_until"] = now + self._config.open_s
            state["half_successes"] = 0
        await self._save(key, state)

    async def record_success(self, provider: str, model: str) -> None:
        now = self._clock()
        key = self._key(provider, model)
        state = await self._load(key)
        if state is None:
            return
        open_until = state.get("open_until")
        if isinstance(open_until, int | float):
            if now < float(open_until):
                return
            half = int(state.get("half_successes", 0)) + 1
            if half >= self._config.successes:
                await self._save(key, None)
            else:
                state["half_successes"] = half
                await self._save(key, state)
            return
        # A success while closed clears accumulated failures.
        await self._save(key, None)

    async def state_for(self, provider: str, model: str) -> str:
        """Test/debug helper: closed, open or half_open."""
        key = self._key(provider, model)
        state = await self._load(key)
        if state is None:
            return "closed"
        open_until = state.get("open_until")
        if isinstance(open_until, int | float):
            return "open" if self._clock() < float(open_until) else "half_open"
        return "closed"


# Process-local fallback memory shared by default breakers so tests can reset it.
_MEMORY: dict[str, dict[str, Any]] = {}


def default_breaker(settings: Settings) -> CircuitBreaker:
    return CircuitBreaker(breaker_config(settings), settings=settings, memory=_MEMORY)


def reset_breaker_memory() -> None:
    _MEMORY.clear()
