"""Persistent aiogram FSM state on the existing Upstash REST connection.

Each chat/user FSM key is stored independently with an expiration. The
existing Upstash credentials are reused; no new paid service is required.
"""
import asyncio
import copy
import contextvars
from contextlib import contextmanager, nullcontext
import json

from aiogram.fsm.storage.base import BaseStorage, DefaultKeyBuilder, StorageKey
from bot import config, content_store


class UpstashFSMStorage(BaseStorage):
    def __init__(self, ttl_seconds: int = 7 * 24 * 3600):
        self.ttl_seconds = ttl_seconds
        self.key_builder = DefaultKeyBuilder(prefix="design-bot-fsm", with_bot_id=True)
        self._scope = contextvars.ContextVar("fsm_update_scope", default=None)

    @contextmanager
    def update_scope(self):
        """Cache reads only inside one isolated Telegram update, never across updates.
        Writes are still durable immediately; failed writes invalidate the snapshot.
        Child tasks must not inherit the parent's mutable cache.
        """
        token = self._scope.set((asyncio.current_task(), {}))
        try:
            yield
        finally:
            self._scope.reset(token)

    def _cache(self):
        scope = self._scope.get()
        return scope[1] if scope is not None and scope[0] is asyncio.current_task() else None

    def _key(self, key: StorageKey) -> str:
        return self.key_builder.build(key)

    async def _read(self, key: StorageKey) -> dict:
        cache = self._cache()
        redis_key = self._key(key)
        if cache is not None and redis_key in cache:
            return copy.deepcopy(cache[redis_key])
        raw = await asyncio.to_thread(content_store._upstash_command, "GET", redis_key)
        value = {} if raw is None else json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("Invalid FSM storage payload")
        if cache is not None:
            cache[redis_key] = copy.deepcopy(value)
        return value

    async def _write(self, key: StorageKey, *, state_marker=..., data_marker=...) -> None:
        # This operation is used by aiogram under SimpleEventIsolation:
        # sequential updates for the same user cannot race within a worker.
        current = await self._read(key)
        if state_marker is not ...:
            current["state"] = state_marker
        if data_marker is not ...:
            current["data"] = data_marker
        redis_key = self._key(key)
        cache = self._cache()
        if cache is not None:
            cache.pop(redis_key, None)
        if not current.get("state") and not current.get("data"):
            await asyncio.to_thread(content_store._upstash_command, "DEL", redis_key)
            current = {}
        else:
            await asyncio.to_thread(
                content_store._upstash_command, "SET", redis_key,
                json.dumps(current, ensure_ascii=False), "EX", self.ttl_seconds,
            )
        if cache is not None:
            cache[redis_key] = copy.deepcopy(current)

    async def set_state(self, key: StorageKey, state=None) -> None:
        value = state.state if hasattr(state, "state") else state
        await self._write(key, state_marker=value)

    async def get_state(self, key: StorageKey):
        return (await self._read(key)).get("state")

    async def set_data(self, key: StorageKey, data: dict) -> None:
        await self._write(key, data_marker=dict(data))

    async def get_data(self, key: StorageKey) -> dict:
        return dict((await self._read(key)).get("data") or {})

    async def close(self) -> None:
        pass


def create_fsm_storage() -> BaseStorage:
    if config.UPSTASH_REDIS_REST_URL and config.UPSTASH_REDIS_REST_TOKEN:
        return UpstashFSMStorage()
    from aiogram.fsm.storage.memory import MemoryStorage
    return MemoryStorage()


def update_scope(storage: BaseStorage):
    """MemoryStorage is unchanged; scope the durable cache to dispatcher work."""
    return storage.update_scope() if isinstance(storage, UpstashFSMStorage) else nullcontext()
