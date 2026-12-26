from collections.abc import Iterator

import pytest
from pydantic import SecretStr
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from testcontainers.community.redis import RedisContainer

from app.redis_client import (
    COMMAND_TIMEOUT_SECONDS,
    CONNECT_TIMEOUT_SECONDS,
    create_redis_client,
)


@pytest.fixture(scope="module")
def redis_url() -> Iterator[SecretStr]:
    with RedisContainer("redis:7.4-alpine") as container:
        host = container.get_container_host_ip()
        port = container.get_exposed_port(6379)
        yield SecretStr(f"redis://{host}:{port}/0")


async def test_set_and_get_returns_text(redis_url: SecretStr) -> None:
    client = create_redis_client(redis_url)
    try:
        await client.set("test:key", "value", ex=10)
        assert await client.get("test:key") == "value"
    finally:
        await client.aclose()


async def test_timeouts_are_set() -> None:
    client = create_redis_client(SecretStr("redis://127.0.0.1:6379/0"))
    try:
        options = client.connection_pool.connection_kwargs
        assert options["socket_connect_timeout"] == CONNECT_TIMEOUT_SECONDS
        assert options["socket_timeout"] == COMMAND_TIMEOUT_SECONDS
    finally:
        await client.aclose()


async def test_unreachable_server_raises() -> None:
    client = create_redis_client(SecretStr("redis://127.0.0.1:1/0"))
    try:
        with pytest.raises((RedisConnectionError, RedisTimeoutError)):
            await client.get("test:key")
    finally:
        await client.aclose()
