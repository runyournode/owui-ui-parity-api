"""Locks that keep concurrent requests from creating the same folder twice or writing to the same chat at once.

In process by default; in Redis when the service runs as several replicas (REDIS_URL).
"""

import asyncio
import contextlib
import hashlib

LOCK_TIMEOUT = 10


class Locks:
    def __init__(self, redis_url: str | None = None, prefix: str = 'owui-ui-parity-api'):
        self.prefix = prefix
        self.redis = None
        self.local: dict[str, asyncio.Lock] = {}
        if redis_url:
            from redis.asyncio import Redis

            self.redis = Redis.from_url(redis_url)

    def _key(self, *parts) -> str:
        return hashlib.sha256('/'.join(str(part) for part in parts).encode()).hexdigest()

    @contextlib.asynccontextmanager
    async def hold(self, *parts):
        key = self._key(*parts)
        if self.redis is not None:
            lock = self.redis.lock(f'{self.prefix}:lock:{key}', timeout=LOCK_TIMEOUT, blocking_timeout=LOCK_TIMEOUT)
            async with lock:
                yield
            return
        lock = self.local.setdefault(key, asyncio.Lock())
        try:
            async with lock:
                yield
        finally:
            if not lock.locked() and not getattr(lock, '_waiters', None):
                self.local.pop(key, None)

    async def close(self):
        if self.redis is not None:
            await self.redis.aclose()
