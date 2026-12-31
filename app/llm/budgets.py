"""Token budgets and global mode (spec 7.4).

Cost estimate stays 0 on the free plan, but token counts are still enforced:
per-user daily tokens, per-request route caps (in the gateway), and a global
daily token cap with normal/economy/essential modes and 50/80/100 alerts.
State lives in Redis with TTLs; Redis loss fails open and never blocks filing.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

import structlog
from redis.asyncio import Redis

from app.config import Settings
from app.llm.breaker import redis_get, redis_incrby, redis_set_nx
from app.llm.types import BudgetExceeded, Degraded

Role = Literal["citizen", "staff"]
BudgetMode = Literal["normal", "economy", "essential"]

_logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class BudgetDecision:
    mode: BudgetMode
    actor_tokens_used: int
    actor_tokens_limit: int
    global_tokens_used: int
    global_token_cap: int


@dataclass(frozen=True)
class BudgetStatus:
    mode: BudgetMode
    global_tokens_used: int
    global_token_cap: int
    economy_percent: int
    essential_percent: int
    citizen_daily_limit: int
    staff_daily_limit: int


def _parse_int_list(raw: object) -> tuple[int, ...]:
    if not raw:
        return (50, 80, 100)
    values: list[int] = []
    for entry in str(raw).split(","):
        text = entry.strip()
        if not text:
            continue
        try:
            values.append(int(text))
        except ValueError:
            continue
    return tuple(values) or (50, 80, 100)


class BudgetManager:
    def __init__(
        self,
        settings: Settings,
        *,
        redis: Redis | None = None,
        clock: Callable[[], float] = time.time,
        memory: dict[str, int] | None = None,
        alert_memory: set[str] | None = None,
    ) -> None:
        self._settings = settings
        self._redis = redis
        self._clock = clock
        self._memory = memory if memory is not None else {}
        self._alert_memory = alert_memory if alert_memory is not None else set()

    def _day(self, now: float | None = None) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(self._clock() if now is None else now))

    def _ttl_s(self, now: float | None = None) -> int:
        stamp = self._clock() if now is None else now
        return max(60, int(86_400 - (stamp % 86_400)))

    def _user_key(self, day: str, actor_id: str) -> str:
        return f"llm:budget:user:{day}:{actor_id}"

    def _global_key(self, day: str) -> str:
        return f"llm:budget:global:{day}"

    def _alert_key(self, day: str, threshold: int) -> str:
        return f"llm:budget:alert:{day}:{threshold}"

    def actor_limit(self, role: str) -> int:
        if role == "citizen":
            return int(getattr(self._settings, "llm_daily_tokens_citizen", 60_000))
        if role == "staff":
            return int(getattr(self._settings, "llm_daily_tokens_staff", 400_000))
        raise ValueError("actor_role must be citizen or staff")

    @property
    def global_cap(self) -> int:
        return int(getattr(self._settings, "llm_global_daily_token_cap", 5_000_000))

    async def _read(self, key: str) -> int:
        try:
            raw = await redis_get(self._settings, self._redis, key)
        except Exception:
            raw = None
        if isinstance(raw, str):
            try:
                return max(0, int(raw))
            except ValueError:
                return 0
        return max(0, int(self._memory.get(key, 0)))

    async def _increment(self, key: str, amount: int) -> int:
        if amount <= 0:
            return await self._read(key)
        day_stamp = self._clock()
        ttl = self._ttl_s(day_stamp)
        try:
            value = await redis_incrby(self._settings, self._redis, key, amount, ttl_s=ttl)
        except Exception:
            value = int(self._memory.get(key, 0)) + amount
            self._memory[key] = value
            return value
        # Keep a local mirror so a later Redis outage still has recent counts.
        self._memory[key] = value
        return value

    async def check(
        self, *, actor_id: str, actor_role: str, route_tier: str, route: str
    ) -> BudgetDecision:
        """Check per-user and global budgets before a provider call."""
        limit = self.actor_limit(actor_role)
        day = self._day()
        used = await self._read(self._user_key(day, actor_id))
        if limit > 0 and used >= limit:
            raise BudgetExceeded(f"daily token budget exceeded for {actor_role}")
        global_used = await self._read(self._global_key(day))
        cap = self.global_cap
        mode: BudgetMode = "normal"
        if cap > 0:
            percent = global_used / cap * 100
            essential_pct = int(getattr(self._settings, "llm_essential_percent", 100))
            economy_pct = int(getattr(self._settings, "llm_economy_percent", 80))
            if percent >= essential_pct or global_used >= cap:
                mode = "essential"
            elif percent >= economy_pct:
                mode = "economy"
        if mode == "essential":
            raise Degraded("global daily token cap reached; LLM calls are essential-mode")
        if mode == "economy" and route_tier == "deep":
            raise Degraded("economy mode allows fast and standard routes only")
        return BudgetDecision(
            mode=mode,
            actor_tokens_used=used,
            actor_tokens_limit=limit,
            global_tokens_used=global_used,
            global_token_cap=cap,
        )

    async def status(self) -> BudgetStatus:
        """Current global budget mode and counters, without touching actor budgets."""
        day = self._day()
        global_used = await self._read(self._global_key(day))
        cap = self.global_cap
        economy_pct = int(getattr(self._settings, "llm_economy_percent", 80))
        essential_pct = int(getattr(self._settings, "llm_essential_percent", 100))
        mode: BudgetMode = "normal"
        if cap > 0:
            percent = global_used / cap * 100
            if percent >= essential_pct or global_used >= cap:
                mode = "essential"
            elif percent >= economy_pct:
                mode = "economy"
        return BudgetStatus(
            mode=mode,
            global_tokens_used=global_used,
            global_token_cap=cap,
            economy_percent=economy_pct,
            essential_percent=essential_pct,
            citizen_daily_limit=int(getattr(self._settings, "llm_daily_tokens_citizen", 60_000)),
            staff_daily_limit=int(getattr(self._settings, "llm_daily_tokens_staff", 400_000)),
        )

    def economy_max_output(self, requested: int | None) -> int | None:
        if requested is None:
            return None
        factor = float(getattr(self._settings, "llm_economy_output_factor", 0.5))
        return max(1, min(requested, int(requested * factor)))

    async def record_tokens(
        self, *, actor_id: str, actor_role: str, tokens_in: int, tokens_out: int
    ) -> None:
        total = max(0, tokens_in) + max(0, tokens_out)
        if total == 0:
            return
        day = self._day()
        await self._increment(self._user_key(day, actor_id), total)
        global_used = await self._increment(self._global_key(day), total)
        await self._maybe_alert(day, global_used)

    async def _maybe_alert(self, day: str, global_used: int) -> None:
        cap = self.global_cap
        if cap <= 0:
            return
        percent = global_used / cap * 100
        thresholds = _parse_int_list(
            getattr(self._settings, "llm_budget_alert_percentages", "50,80,100")
        )
        for threshold in sorted(set(thresholds)):
            if percent < threshold:
                continue
            key = self._alert_key(day, threshold)
            if key in self._alert_memory:
                continue
            already = False
            try:
                sent = await redis_set_nx(
                    self._settings,
                    self._redis,
                    key,
                    str(global_used),
                    ttl_s=self._ttl_s(),
                )
                already = not sent
            except Exception:
                already = False
            if already:
                self._alert_memory.add(key)
                continue
            self._alert_memory.add(key)
            _logger.warning(
                "llm.budget_alert",
                threshold_percent=threshold,
                global_tokens=global_used,
                global_token_cap=cap,
                day=day,
            )

    async def record_usage_totals(
        self, *, actor_id: str, actor_role: str, tokens_in: int, tokens_out: int
    ) -> None:
        await self.record_tokens(
            actor_id=actor_id,
            actor_role=actor_role,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
        )


_MEMORY: dict[str, int] = {}
_ALERTS: set[str] = set()


def default_budgets(settings: Settings) -> BudgetManager:
    return BudgetManager(settings, memory=_MEMORY, alert_memory=_ALERTS)


def reset_budget_memory() -> None:
    _MEMORY.clear()
    _ALERTS.clear()


__all__ = [
    "BudgetDecision",
    "BudgetManager",
    "BudgetMode",
    "Role",
    "default_budgets",
    "reset_budget_memory",
]
