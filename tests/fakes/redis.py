from __future__ import annotations

import asyncio
from collections.abc import Callable
import fnmatch
import hashlib
import time
from typing import Any

import redis.exceptions as redis_exc

from src.core.cache.redis_scripts import (
    CACHE_DELETE_SCRIPT,
    CACHE_GET_SCRIPT,
    CACHE_INVALIDATE_SCRIPT,
    CACHE_SET_SCRIPT,
)
from src.core.limiter.script import RATE_LIMIT_SCRIPT
from src.core.tasks.receiver import RELEASE_CLAIM_SCRIPT, RENEW_CLAIM_SCRIPT


def _normalize_key(key: str | bytes) -> str:
    if isinstance(key, bytes):
        return key.decode("utf-8")
    return key


def _normalize_value(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value)


def _wrong_type() -> redis_exc.ResponseError:
    return redis_exc.ResponseError(
        "WRONGTYPE Operation against a key holding the wrong kind of value"
    )


def _now() -> float:
    return time.monotonic()


async def _round_trip() -> None:
    """Yield the way a real command does, so concurrent callers interleave.

    Without this every method here runs start to finish before the event loop
    looks at anyone else, and a race test passes against an implementation that
    reads and writes in two round trips - which is the bug those tests exist to
    catch. Script bodies must not call this: Redis runs a script as one unit.
    """
    await asyncio.sleep(0)


class InMemoryRedis:
    """An in-process Redis for unit tests. Scripts are emulated one by one, each
    mirroring its Lua file; every emulation has an integration test running the
    real script against the same cases."""

    def __init__(self) -> None:
        # Wall clock behind TIME/time(): tests pin it to a fixed value. Key
        # expiry stays on time.monotonic() and is unaffected by reassigning this.
        self.wall_clock: Callable[[], float] = time.time
        # Last generation a cache write started. The wall clock is often pinned in
        # tests, and two writes reading the same pinned TIME would reuse a
        # generation real Redis - whose clock moves between scripts - never does.
        self._last_cache_generation = 0
        self._store: dict[str, str] = {}
        # Sets live apart from strings and share the TTLs in _expires.
        self._sets: dict[str, set[str]] = {}
        self._expires: dict[str, float] = {}
        self._scripts: dict[str, str] = {}
        # Keys every evalsha ran against, in order. The rate limiter is the only
        # evalsha user, so this doubles as a record of which limiter windows a
        # request actually consumed.
        self.evalsha_keys: list[str] = []
        self.closed = False
        self.cache_eval_calls = 0
        self._failures = 0
        self._failure_error: Exception = redis_exc.ConnectionError("fake redis down")
        # A full instance under noeviction. Real Redis refuses a script at the
        # first write command that may grow memory, and INCR and SET both are
        # such commands: so every admitted limiter call is refused, while a call
        # past the limit only reads (GET, PTTL) and still answers. A fake
        # refusing reads too would hide code that treats a successful read as
        # proof the instance recovered.
        self.out_of_memory = False

    def fail_next_commands(
        self, count: int = 1, *, error: Exception | None = None
    ) -> None:
        self._failures = count
        self._failure_error = error or redis_exc.ConnectionError("fake redis down")

    async def _check_failure(self) -> None:
        await _round_trip()
        if self._failures > 0:
            self._failures -= 1
            raise self._failure_error

    def _purge_expired(self, key: str) -> None:
        expires_at = self._expires.get(key)
        if expires_at is None:
            return
        if _now() >= expires_at:
            self._store.pop(key, None)
            self._sets.pop(key, None)
            self._expires.pop(key, None)

    def _read(self, key: str) -> str | None:
        """The store as a script sees it: no yield, no round trip."""
        self._purge_expired(key)
        return self._store.get(key)

    def _write(self, key: str, value: str, *, ttl_seconds: int | None = None) -> None:
        self._store[key] = value
        if ttl_seconds is not None:
            self._expires[key] = _now() + int(ttl_seconds)

    def _drop(self, key: str) -> int:
        self._purge_expired(key)
        if key not in self._store:
            return 0
        self._store.pop(key, None)
        self._expires.pop(key, None)
        return 1

    def _holds(self, key: str) -> bool:
        return key in self._store or key in self._sets

    def _expire(self, key: str, seconds: int) -> None:
        if self._holds(key):
            self._expires[key] = _now() + int(seconds)

    def _expire_ms(self, key: str, milliseconds: int) -> None:
        if self._holds(key):
            self._expires[key] = _now() + milliseconds / 1000

    def _pttl(self, key: str) -> int:
        self._purge_expired(key)
        if not self._holds(key):
            return -2
        expires_at = self._expires.get(key)
        if expires_at is None:
            return -1
        return max(int((expires_at - _now()) * 1000), 0)

    async def get(self, key: str | bytes) -> str | None:
        await self._check_failure()
        key_norm = _normalize_key(key)
        self._purge_expired(key_norm)
        if key_norm in self._sets:
            raise _wrong_type()
        return self._store.get(key_norm)

    async def set(
        self,
        key: str | bytes,
        value: Any,
        *,
        ex: int | None = None,
        px: int | None = None,
        nx: bool = False,
        xx: bool = False,
    ) -> bool | None:
        """None when NX or XX refused the write, as redis-py answers."""
        await self._check_failure()
        written = self._set(_normalize_key(key), value, ex=ex, px=px, nx=nx, xx=xx)
        return True if written else None

    async def setex(self, key: str | bytes, time_seconds: int, value: Any) -> bool:
        await self._check_failure()
        return self._set(_normalize_key(key), value, ex=time_seconds)

    def _set(
        self,
        key: str,
        value: Any,
        *,
        ex: int | None = None,
        px: int | None = None,
        nx: bool = False,
        xx: bool = False,
    ) -> bool:
        if nx or xx:
            # A key of any type counts, a set included, as in Redis.
            self._purge_expired(key)
            exists = key in self._store or key in self._sets
            if (nx and exists) or (xx and not exists):
                return False
        # SET replaces a key of any type, as Redis does.
        self._sets.pop(key, None)
        self._store[key] = _normalize_value(value)
        if ex is not None:
            self._expires[key] = _now() + int(ex)
        elif px is not None:
            self._expires[key] = _now() + (int(px) / 1000)
        else:
            self._expires.pop(key, None)
        return True

    async def delete(self, *keys: str | bytes) -> int:
        await self._check_failure()
        deleted = 0
        for key in keys:
            key_norm = _normalize_key(key)
            self._purge_expired(key_norm)
            if key_norm in self._store:
                self._store.pop(key_norm, None)
                self._expires.pop(key_norm, None)
                deleted += 1
            elif self._sets.pop(key_norm, None) is not None:
                self._expires.pop(key_norm, None)
                deleted += 1
        return deleted

    async def exists(self, *keys: str | bytes) -> int:
        """How many keys exist, a repeated key counted each time - as Redis does."""
        await self._check_failure()
        present = 0
        for key in keys:
            key_norm = _normalize_key(key)
            self._purge_expired(key_norm)
            present += int(key_norm in self._store or key_norm in self._sets)
        return present

    async def expire(self, key: str | bytes, seconds: int, *, nx: bool = False) -> bool:
        await self._check_failure()
        key_norm = _normalize_key(key)
        self._purge_expired(key_norm)
        if not self._holds(key_norm):
            return False
        if nx and key_norm in self._expires:
            return False
        self._expires[key_norm] = _now() + int(seconds)
        return True

    async def incr(self, key: str | bytes) -> int:
        await self._check_failure()
        key_norm = _normalize_key(key)
        self._purge_expired(key_norm)
        # Writes the store directly: set() would drop the TTL, but Redis INCR
        # preserves it.
        value = int(self._store.get(key_norm, "0")) + 1
        self._store[key_norm] = str(value)
        return value

    async def ttl(self, key: str | bytes) -> int:
        await self._check_failure()
        key_norm = _normalize_key(key)
        self._purge_expired(key_norm)
        if not self._holds(key_norm):
            return -2
        expires_at = self._expires.get(key_norm)
        if expires_at is None:
            return -1
        # round(), not int(): truncation would report one second short whenever
        # a fraction of a millisecond elapses between set() and this call.
        return max(0, round(expires_at - _now()))

    async def pttl(self, key: str | bytes) -> int:
        await self._check_failure()
        return self._pttl(_normalize_key(key))

    async def scan(
        self,
        cursor: int = 0,
        match: str | None = None,
        count: int | None = None,
    ) -> tuple[int, list[str]]:
        await self._check_failure()
        for key in [*self._store, *self._sets]:
            self._purge_expired(key)

        keys = [*self._store, *self._sets]
        if match:
            keys = [key for key in keys if fnmatch.fnmatch(key, match)]
        if count is not None:
            keys = keys[:count]
        return 0, keys

    def _set_members(self, key: str) -> set[str]:
        self._purge_expired(key)
        if key in self._store:
            raise _wrong_type()
        return self._sets.get(key, set())

    async def sadd(self, key: str | bytes, *values: Any) -> int:
        await self._check_failure()
        # Redis refuses a command that may grow memory before it looks at the
        # key, so OOM wins over WRONGTYPE.
        if self.out_of_memory:
            raise redis_exc.OutOfMemoryError(
                "command not allowed when used memory > 'maxmemory'."
            )
        key_norm = _normalize_key(key)
        members = self._set_members(key_norm)
        self._sets[key_norm] = members
        added = {_normalize_value(value) for value in values} - members
        members |= added
        return len(added)

    async def srem(self, key: str | bytes, *values: Any) -> int:
        """Allowed on a full instance: Redis refuses only commands that may
        grow memory."""
        await self._check_failure()
        key_norm = _normalize_key(key)
        members = self._set_members(key_norm)
        removed = {_normalize_value(value) for value in values} & members
        members -= removed
        if not members:
            self._sets.pop(key_norm, None)
            self._expires.pop(key_norm, None)
        return len(removed)

    async def smembers(self, key: str | bytes) -> set[str]:
        await self._check_failure()
        return set(self._set_members(_normalize_key(key)))

    async def script_load(self, script: str) -> str:
        await self._check_failure()
        sha = hashlib.sha1(script.encode("utf-8")).hexdigest()
        self._scripts[sha] = script
        return sha

    async def evalsha(self, sha: str, numkeys: int, *keys_and_args: Any) -> int:
        await self._check_failure()
        if sha not in self._scripts:
            raise redis_exc.NoScriptError(
                "NOSCRIPT No matching script. Please use EVAL."
            )
        if self._scripts[sha].strip() != RATE_LIMIT_SCRIPT.strip():
            raise NotImplementedError("Script not supported in fake Redis.")
        key = _normalize_key(keys_and_args[0])
        self.evalsha_keys.append(key)
        return self._eval_rate_limit(
            key, int(keys_and_args[numkeys]), int(keys_and_args[numkeys + 1])
        )

    # Mirrors src/core/limiter/script.py; tests/integration/src/core/limiter pins
    # the real script to the same answers. Script bodies are synchronous: an
    # await between the read that decides and the write that acts would let two
    # callers interleave where real Redis, which runs a script as one unit,
    # cannot.
    def _eval_rate_limit(self, key: str, limit: int, window_ms: int) -> int:
        current = int(self._read(key) or 0)
        if current > 0 and current + 1 > limit:
            return max(self._pttl(key), 1)
        if self.out_of_memory:
            raise redis_exc.OutOfMemoryError(
                "OOM command not allowed when used memory > 'maxmemory'."
            )
        if current > 0:
            self._store[key] = str(current + 1)
            return 0
        self._store[key] = "1"
        self._expire_ms(key, window_ms)
        return 0

    async def eval(
        self,
        script: str,
        numkeys: int,
        *keys_and_args: Any,
    ) -> Any:
        await self._check_failure()
        normalized = script.strip()
        # The cache scripts take a variable number of key arguments - one version
        # counter for the namespace plus one per tag - so the split follows numkeys
        # exactly as Redis does, not a fixed position.
        counters = [_normalize_key(key) for key in keys_and_args[:numkeys]]
        args = keys_and_args[numkeys:]
        if normalized == CACHE_GET_SCRIPT.strip():
            return self._eval_cache_get(counters, *args)
        if normalized == CACHE_SET_SCRIPT.strip():
            return self._eval_cache_set(counters, *args)
        if normalized == CACHE_DELETE_SCRIPT.strip():
            return self._eval_cache_delete(counters, *args)
        if normalized == CACHE_INVALIDATE_SCRIPT.strip():
            return self._eval_cache_invalidate(counters, *args)
        if normalized == RELEASE_CLAIM_SCRIPT.strip():
            key = _normalize_key(keys_and_args[0])
            if self._read(key) != _normalize_value(keys_and_args[1]):
                return 0
            return self._drop(key)
        if normalized == RENEW_CLAIM_SCRIPT.strip():
            key = _normalize_key(keys_and_args[0])
            if self._read(key) != _normalize_value(keys_and_args[1]):
                return 0
            self._expire(key, int(keys_and_args[2]))
            return 1
        raise NotImplementedError("Script not supported in fake Redis.")

    # Every script body below is synchronous, and a new one must be too: an
    # await between the read that decides and the write that acts would let two
    # callers interleave where real Redis - which runs a script as one unit -
    # cannot. A race test would then pass against an implementation that does
    # not hold, and a cache test would see a version counter Redis can never
    # produce. They reach the store through _read/_write/_drop/_expire for the
    # same reason: the public commands yield.
    def _cache_versions(self, counters: list[str]) -> list[str] | None:
        versions: list[str] = []
        for counter in counters:
            version = self._read(counter)
            if version is None:
                return None
            versions.append(version)
        return versions

    @staticmethod
    def _cache_value_key(versions: list[str], prefix_ns: str, suffix: str) -> str:
        return f"{prefix_ns}:v{'.'.join(versions)}:{suffix}"

    def _next_cache_generation(self) -> str:
        microseconds = int(self.wall_clock() * 1_000_000)
        self._last_cache_generation = max(microseconds, self._last_cache_generation + 1)
        seconds, usec = divmod(self._last_cache_generation, 1_000_000)
        return f"{seconds}{usec:06d}"

    def _eval_cache_get(self, counters: list[str], *args: Any) -> str | None:
        self.cache_eval_calls += 1
        versions = self._cache_versions(counters)
        if versions is None:
            return None
        key = self._cache_value_key(
            versions, _normalize_value(args[0]), _normalize_value(args[1])
        )
        return self._read(key)

    def _eval_cache_set(self, counters: list[str], *args: Any) -> int:
        self.cache_eval_calls += 1
        if self.out_of_memory:
            raise redis_exc.OutOfMemoryError(
                "command not allowed when used memory > 'maxmemory'."
            )
        generation = self._next_cache_generation()
        versions: list[str] = []
        for counter in counters:
            version = self._read(counter) or generation
            self._write(counter, version, ttl_seconds=int(args[4]))
            versions.append(version)
        key = self._cache_value_key(
            versions, _normalize_value(args[0]), _normalize_value(args[1])
        )
        self._write(key, _normalize_value(args[2]), ttl_seconds=int(args[3]))
        return 1

    def _eval_cache_delete(self, counters: list[str], *args: Any) -> int:
        self.cache_eval_calls += 1
        versions = self._cache_versions(counters)
        if versions is None:
            return 0
        key = self._cache_value_key(
            versions, _normalize_value(args[0]), _normalize_value(args[1])
        )
        return self._drop(key)

    def _eval_cache_invalidate(self, counters: list[str], *args: Any) -> int:
        self.cache_eval_calls += 1
        return sum(self._drop(counter) for counter in counters)

    async def info(self, section: str | None = None) -> dict[str, int]:
        """No memory cap, like a Redis started without `maxmemory`."""
        await self._check_failure()
        return {"used_memory": 0, "maxmemory": 0}

    async def time(self) -> tuple[int, int]:
        await self._check_failure()
        now = self.wall_clock()
        return int(now), int((now % 1) * 1_000_000)

    async def ping(self) -> bool:
        await self._check_failure()
        return True

    def keys_snapshot(self) -> list[str]:
        """All keys currently held. For tests asserting a value never leaked into
        a key, not a Redis API."""
        return [*self._store, *self._sets]

    async def aclose(self) -> None:
        self.closed = True
