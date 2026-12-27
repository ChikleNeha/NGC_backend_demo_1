"""Redis clients. Redis is disposable (spec 4): never keep the only copy of anything here."""

from pydantic import SecretStr
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

CONNECT_TIMEOUT_SECONDS = 2.0
COMMAND_TIMEOUT_SECONDS = 2.0


def create_redis_client(url: SecretStr) -> Redis:
    """Build a client for one Redis URL. It connects on first use; the caller closes it.

    Pass settings.redis_cache_url or settings.redis_broker_url.
    """
    return Redis.from_url(
        url.get_secret_value(),
        decode_responses=True,
        socket_connect_timeout=CONNECT_TIMEOUT_SECONDS,
        socket_timeout=COMMAND_TIMEOUT_SECONDS,
        retry=Retry(NoBackoff(), 0),  # fail once; callers decide whether to retry
    )
