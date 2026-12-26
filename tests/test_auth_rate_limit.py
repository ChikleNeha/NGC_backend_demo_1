import asyncio
from collections.abc import AsyncIterator, Iterator

import pytest
from pydantic import SecretStr
from redis.asyncio import Redis
from testcontainers.community.redis import RedisContainer

from app.api.errors import AppError, ErrorCode
from app.auth.rate_limit import RateLimiter, Rule
from app.redis_client import create_redis_client


@pytest.fixture(scope="module")
def redis_url() -> Iterator[str]:
    with RedisContainer("redis:7.4-alpine") as container:
        host = container.get_container_host_ip()
        yield f"redis://{host}:{container.get_exposed_port(6379)}/0"


@pytest.fixture
async def redis(redis_url: str) -> AsyncIterator[Redis]:
    client = create_redis_client(SecretStr(redis_url))
    await client.flushdb()
    yield client
    await client.aclose()


async def test_blocks_after_the_limit(redis: Redis) -> None:
    limiter = RateLimiter(redis)
    rule = Rule("number", 2, 60)
    assert (await limiter.hit([(rule, "a")])).remaining == 1
    assert (await limiter.hit([(rule, "a")])).remaining == 0

    blocked = await limiter.hit([(rule, "a")])
    assert not blocked.allowed
    assert 0 < blocked.reset_seconds <= 60
    with pytest.raises(AppError) as error:
        blocked.raise_if_blocked()
    assert error.value.code is ErrorCode.RATE_LIMITED
    assert error.value.headers == blocked.headers()


async def test_rejected_request_uses_no_quota(redis: Redis) -> None:
    limiter = RateLimiter(redis)
    cooldown, ip = Rule("cooldown", 1, 30), Rule("ip", 3, 60)
    await limiter.hit([(cooldown, "a"), (ip, "x")])

    blocked = await limiter.hit([(cooldown, "a"), (ip, "x")])
    assert blocked.rule == cooldown
    assert (await limiter.hit([(ip, "x")])).remaining == 1


async def test_window_slides(redis: Redis) -> None:
    limiter = RateLimiter(redis)
    checks = [(Rule("short", 1, 1), "a")]
    assert (await limiter.hit(checks)).allowed
    assert not (await limiter.hit(checks)).allowed
    await asyncio.sleep(1.1)
    assert (await limiter.hit(checks)).allowed


async def test_concurrent_requests_cannot_exceed_the_limit(redis: Redis) -> None:
    limiter = RateLimiter(redis)
    checks = [(Rule("burst", 5, 60), "a")]
    results = await asyncio.gather(*(limiter.hit(checks) for _ in range(20)))
    assert sum(result.allowed for result in results) == 5


async def test_fails_closed_without_redis() -> None:
    client = create_redis_client(SecretStr("redis://127.0.0.1:1/0"))
    try:
        with pytest.raises(AppError) as error:
            await RateLimiter(client).hit([(Rule("number", 1, 60), "a")])
    finally:
        await client.aclose()
    assert error.value.code is ErrorCode.DEPENDENCY_UNAVAILABLE
