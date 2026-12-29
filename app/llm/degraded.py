"""Degraded-mode signal stored in Redis with a TTL (spec 15.3).

Redis loss never blocks or fails filing: writes/reads are best effort and
fall back to process-local memory.
"""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass

from redis.asyncio import Redis

from app.config import Settings
from app.llm.breaker import redis_delete, redis_get, redis_set

DEGRADED_TTL_S = 300


@dataclass(frozen=True)
class DegradedSignal:
    reason: str
    route: str | None
    recorded_at: float


class DegradedStore:
    def __init__(
        self,
        *,
        settings: Settings | None = None,
        redis: Redis | None = None,
        clock: Callable[[], float] = time.time,
        memory: dict[str, tuple[float, DegradedSignal]] | None = None,
        ttl_s: int | None = None,
    ) -> None:
        self._settings = settings
        self._redis = redis
        self._clock = clock
        self._memory = memory if memory is not None else {}
        configured = getattr(settings, "llm_degraded_ttl_s", DEGRADED_TTL_S) if settings else None
        self._ttl_s = int(ttl_s if ttl_s is not None else (configured or DEGRADED_TTL_S))

    def _key(self, route: str | None) -> str:
        return f"llm:degraded:{route or '*'}"

    def _prune_memory(self) -> None:
        now = self._clock()
        expired = [key for key, (expires, _) in self._memory.items() if expires <= now]
        for key in expired:
            self._memory.pop(key, None)

    async def record(self, reason: str, route: str | None = None) -> DegradedSignal:
        now = self._clock()
        signal = DegradedSignal(reason=reason, route=route, recorded_at=now)
        ttl = max(1, self._ttl_s)
        self._prune_memory()
        self._memory[self._key(route)] = (now + ttl, signal)
        payload = json.dumps({"reason": reason, "route": route, "recorded_at": now})
        # Redis loss must not block filing or the request path.
        with contextlib.suppress(Exception):
            await redis_set(self._settings, self._redis, self._key(route), payload, ttl_s=ttl)
        return signal

    async def get(self, route: str | None = None) -> DegradedSignal | None:
        self._prune_memory()
        try:
            raw = await redis_get(self._settings, self._redis, self._key(route))
        except Exception:
            raw = None
        if isinstance(raw, str):
            try:
                data = json.loads(raw)
            except ValueError:
                data = None
            if isinstance(data, dict):
                reason = data.get("reason")
                recorded = data.get("recorded_at")
                if isinstance(reason, str):
                    return DegradedSignal(
                        reason=reason,
                        route=data.get("route") if isinstance(data.get("route"), str) else None,
                        recorded_at=float(recorded) if isinstance(recorded, int | float) else 0.0,
                    )
        entry = self._memory.get(self._key(route))
        return entry[1] if entry is not None else None

    async def clear(self, route: str | None = None) -> None:
        self._memory.pop(self._key(route), None)
        with contextlib.suppress(Exception):
            await redis_delete(self._settings, self._redis, self._key(route))


_MEMORY: dict[str, tuple[float, DegradedSignal]] = {}


def default_degraded(settings: Settings) -> DegradedStore:
    return DegradedStore(settings=settings, memory=_MEMORY)


def reset_degraded_memory() -> None:
    _MEMORY.clear()
