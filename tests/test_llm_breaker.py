from typing import Any

from redis.exceptions import RedisError

from app.llm.breaker import BreakerConfig, CircuitBreaker


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        if nx and key in self.values:
            return False
        self.values[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def delete(self, key: str) -> int:
        self.values.pop(key, None)
        return 1


class BrokenRedis:
    async def get(self, key: str) -> Any:
        raise RedisError("redis down")

    async def set(self, *args: Any, **kwargs: Any) -> Any:
        raise RedisError("redis down")

    async def delete(self, *args: Any, **kwargs: Any) -> Any:
        raise RedisError("redis down")


async def test_breaker_opens_after_five_failures_and_closes_after_two_successes() -> None:
    now = [100.0]
    breaker = CircuitBreaker(
        BreakerConfig(failures=5, window_s=30, open_s=20, successes=2),
        clock=lambda: now[0],
    )
    for _ in range(4):
        await breaker.record_failure("nim", "model-a")
    assert await breaker.is_open("nim", "model-a") is False
    await breaker.record_failure("nim", "model-a")
    assert await breaker.is_open("nim", "model-a") is True
    assert await breaker.state_for("nim", "model-a") == "open"

    now[0] += 19.0
    assert await breaker.is_open("nim", "model-a") is True
    now[0] += 1.0
    assert await breaker.is_open("nim", "model-a") is False
    assert await breaker.state_for("nim", "model-a") == "half_open"

    await breaker.record_success("nim", "model-a")
    assert await breaker.state_for("nim", "model-a") == "half_open"
    await breaker.record_success("nim", "model-a")
    assert await breaker.state_for("nim", "model-a") == "closed"


async def test_failure_in_half_open_reopens_circuit() -> None:
    now = [100.0]
    breaker = CircuitBreaker(
        BreakerConfig(failures=1, window_s=30, open_s=20, successes=2),
        clock=lambda: now[0],
    )
    await breaker.record_failure("nim", "model-a")
    assert await breaker.is_open("nim", "model-a") is True
    now[0] += 20.0
    assert await breaker.is_open("nim", "model-a") is False
    await breaker.record_failure("nim", "model-a")
    assert await breaker.is_open("nim", "model-a") is True
    now[0] += 20.0
    await breaker.record_success("nim", "model-a")
    await breaker.record_success("nim", "model-a")
    assert await breaker.state_for("nim", "model-a") == "closed"


async def test_failures_outside_window_are_pruned() -> None:
    now = [100.0]
    breaker = CircuitBreaker(
        BreakerConfig(failures=5, window_s=30, open_s=20, successes=2),
        clock=lambda: now[0],
    )
    for _ in range(4):
        await breaker.record_failure("nim", "model-a")
    now[0] += 31.0
    await breaker.record_failure("nim", "model-a")
    assert await breaker.is_open("nim", "model-a") is False
    assert await breaker.state_for("nim", "model-a") == "closed"


async def test_breaker_state_is_written_to_redis_with_ttl() -> None:
    redis = FakeRedis()
    breaker = CircuitBreaker(
        BreakerConfig(failures=1, window_s=30, open_s=20, successes=2),
        redis=redis,  # type: ignore[arg-type]
        clock=lambda: 100.0,
    )
    await breaker.record_failure("nim", "model-a")
    key = "llm:cb:nim:model-a"
    assert key in redis.values
    assert redis.ttls[key] > 0
    assert await breaker.is_open("nim", "model-a") is True


async def test_redis_failure_falls_back_to_memory_and_fails_open() -> None:
    breaker = CircuitBreaker(
        BreakerConfig(failures=2, window_s=30, open_s=20, successes=2),
        redis=BrokenRedis(),  # type: ignore[arg-type]
        clock=lambda: 100.0,
    )
    await breaker.record_failure("nim", "model-a")
    assert await breaker.is_open("nim", "model-a") is False
    await breaker.record_failure("nim", "model-a")
    assert await breaker.is_open("nim", "model-a") is True
    await breaker.record_success("nim", "model-a")  # no-op while open
