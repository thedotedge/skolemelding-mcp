"""Tiny thread-safe in-memory TTL cache with per-key single-flight.

Expired entries are swept on every write, and a key's lock is dropped once no thread is
fetching or waiting for that key, so neither dict grows without bound.

``clear()`` starts a new epoch: a fetch that began before it (e.g. under a sign-in that has
since ended) still returns its result to its caller, but the result is not stored.
"""

import threading
import time
from collections.abc import Callable, Hashable


class _KeyLock:
    __slots__ = ("lock", "users")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.users = 0  # threads holding or waiting for ``lock``; guarded by the cache lock


class TtlCache:
    def __init__(self, ttl: float = 60, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl
        self._clock = clock
        self._lock = threading.Lock()  # guards the two dicts only, never held while fetching
        self._items: dict[Hashable, tuple[float, object]] = {}
        self._key_locks: dict[Hashable, _KeyLock] = {}
        self._epoch = 0  # bumped by clear(); a fetch only stores its result in its own epoch

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    def clear(self) -> None:
        """Drop every stored entry; fetches in flight will not store their result."""
        with self._lock:
            self._items.clear()
            self._epoch += 1

    def pending_keys(self) -> int:
        """How many keys currently have a fetch in flight (or threads waiting on one)."""
        with self._lock:
            return len(self._key_locks)

    def _lookup(self, key: Hashable) -> tuple[bool, object]:
        """Caller holds ``self._lock``. Drops the entry if it has expired."""
        hit = self._items.get(key)
        if hit is None:
            return False, None
        if self._clock() - hit[0] < self._ttl:
            return True, hit[1]
        del self._items[key]
        return False, None

    def _sweep(self, now: float) -> None:
        """Caller holds ``self._lock``. Remove every expired entry."""
        expired = [k for k, (at, _) in self._items.items() if now - at >= self._ttl]
        for k in expired:
            del self._items[k]

    def get_or_set[T](self, key: Hashable, fn: Callable[[], T]) -> T:
        with self._lock:
            found, value = self._lookup(key)
            if found:
                return value  # pyright: ignore[reportReturnType]
            entry = self._key_locks.get(key)
            if entry is None:
                entry = self._key_locks[key] = _KeyLock()
            entry.users += 1
        try:
            with entry.lock:  # single-flight per key; other keys proceed concurrently
                with self._lock:
                    found, value = self._lookup(key)
                    epoch = self._epoch
                if found:
                    return value  # pyright: ignore[reportReturnType]
                result = fn()
                with self._lock:
                    now = self._clock()
                    self._sweep(now)
                    if self._epoch == epoch:
                        self._items[key] = (now, result)
                return result
        finally:
            with self._lock:
                entry.users -= 1
                if entry.users == 0 and self._key_locks.get(key) is entry:
                    del self._key_locks[key]
