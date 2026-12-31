"""Single beat scheduler lock (spec 15.2): Redis key with a TTL, renewed while alive.

Only the owner of the key schedules tasks. The key carries a TTL and the owner renews
it in the background with compare-and-extend, so a crashed or paused scheduler stops
renewing and the next beat takes over once the TTL runs out. Release is compare-and
delete, so a scheduler that already lost the lock cannot delete the new owner's key.
"""

import atexit
import contextlib
import os
import socket
import threading
import uuid
from collections.abc import Callable
from typing import Any

from celery.beat import Scheduler
from redis import Redis
from redis.exceptions import RedisError

LOCK_KEY = "civic:beat:lock"
DEFAULT_TTL_SECONDS = 30.0
SOCKET_TIMEOUT_SECONDS = 5.0

_RENEW_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] "
    "then return redis.call('pexpire', KEYS[1], ARGV[2]) else return 0 end"
)
_RELEASE_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] "
    "then return redis.call('del', KEYS[1]) else return 0 end"
)


class BeatLockError(RuntimeError):
    """The scheduler lock could not be acquired."""


class BeatLockLost(BeatLockError):
    """The scheduler lock is no longer ours; this beat must stop scheduling."""


class BeatLock:
    """One owner's claim on the beat lock."""

    def __init__(self, client: Redis, owner: str, ttl_seconds: float = DEFAULT_TTL_SECONDS) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self._client = client
        self._owner = owner
        self.ttl_seconds = ttl_seconds

    @property
    def owner(self) -> str:
        return self._owner

    @property
    def ttl_ms(self) -> int:
        return max(1, int(self.ttl_seconds * 1000))

    def acquire(self) -> bool:
        """True only if nobody holds the lock or the previous TTL ran out."""
        return bool(self._client.set(LOCK_KEY, self._owner, nx=True, px=self.ttl_ms))

    def renew(self) -> bool:
        """Extend the TTL only while we still own the key."""
        return bool(self._client.eval(_RENEW_SCRIPT, 1, LOCK_KEY, self._owner, self.ttl_ms))

    def release(self) -> bool:
        """Delete the key only while we still own it."""
        return bool(self._client.eval(_RELEASE_SCRIPT, 1, LOCK_KEY, self._owner))

    def close(self) -> None:
        self._client.close()


class LockRenewer:
    """Background thread that renews the lock; records when the lock is lost."""

    def __init__(
        self,
        lock: BeatLock,
        *,
        interval_seconds: float | None = None,
        on_lost: Callable[[], None] | None = None,
    ) -> None:
        self._lock = lock
        self._interval = interval_seconds if interval_seconds is not None else lock.ttl_seconds / 3
        self._on_lost = on_lost
        self._stop = threading.Event()
        self._lost = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="civic-beat-lock-renewer", daemon=True
        )

    @property
    def lost(self) -> bool:
        return self._lost.is_set()

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=self._interval + 1.0)

    def renew_once(self) -> bool:
        try:
            renewed = self._lock.renew()
        except RedisError:
            renewed = False
        if not renewed:
            self._lost.set()
            if self._on_lost is not None:
                self._on_lost()
        return renewed

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            if not self.renew_once():
                return


def _broker_url(app: Any) -> str:
    broker: Any = app.conf.broker_url
    if isinstance(broker, list | tuple):
        return str(broker[0])
    return str(broker)


class LockedScheduler(Scheduler):  # type: ignore[misc]  # celery ships no type hints
    """Celery beat scheduler that schedules only while it holds the Redis lock."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        self._lock: BeatLock | None = None
        self._renewer: LockRenewer | None = None
        super().__init__(*args, **kwargs)

    def setup_schedule(self) -> None:
        super().setup_schedule()
        client: Redis = Redis.from_url(
            _broker_url(self.app),
            socket_timeout=SOCKET_TIMEOUT_SECONDS,
            socket_connect_timeout=SOCKET_TIMEOUT_SECONDS,
        )
        owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4()}"
        lock = BeatLock(client, owner)
        if not lock.acquire():
            client.close()
            raise BeatLockError("another beat instance holds the scheduler lock")
        self._lock = lock
        self._renewer = LockRenewer(lock)
        self._renewer.start()
        atexit.register(self._release_lock)

    def tick(self) -> float:
        if self._renewer is None or self._renewer.lost:
            raise BeatLockLost("lost the beat lock; refusing to schedule")
        return float(super().tick())

    def close(self) -> None:
        try:
            super().close()
        finally:
            self._release_lock()

    def _release_lock(self) -> None:
        atexit.unregister(self._release_lock)
        renewer, lock = self._renewer, self._lock
        self._renewer = None
        self._lock = None
        if renewer is not None:
            renewer.stop()
        if lock is not None:
            with contextlib.suppress(RedisError):
                lock.release()  # if Redis is gone, the TTL will clear it
            lock.close()
