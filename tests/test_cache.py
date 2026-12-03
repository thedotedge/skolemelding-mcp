import pytest

from skolemelding_mcp.cache import TtlCache


def test_cache_ttl() -> None:
    now = [0.0]
    cache = TtlCache(ttl=60, clock=lambda: now[0])
    calls: list[int] = []

    def fn() -> int:
        calls.append(1)
        return len(calls)

    assert cache.get_or_set("k", fn) == 1
    now[0] = 59
    assert cache.get_or_set("k", fn) == 1
    now[0] = 61
    assert cache.get_or_set("k", fn) == 2
    assert len(calls) == 2


def test_cache_keys_are_independent() -> None:
    cache = TtlCache()
    assert cache.get_or_set(("a", 1), lambda: "x") == "x"
    assert cache.get_or_set(("a", 2), lambda: "y") == "y"


def test_loader_may_call_cache_for_other_key() -> None:
    import threading

    cache = TtlCache()
    out: list[str] = []

    def run() -> None:
        out.append(cache.get_or_set("a", lambda: cache.get_or_set("b", lambda: "v") + "!"))

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout=2)
    assert not t.is_alive()
    assert out == ["v!"]


def test_different_keys_fetch_concurrently() -> None:
    import threading

    cache = TtlCache()
    barrier = threading.Barrier(2, timeout=2)
    results: list[int] = []

    def loader() -> int:
        barrier.wait()  # only passes if both fetches are in flight at once
        return 1

    def run(key: str) -> None:
        results.append(cache.get_or_set(key, loader))

    ts = [threading.Thread(target=run, args=(k,), daemon=True) for k in ("x", "y")]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=4)
    assert results == [1, 1]


def test_same_key_single_flight() -> None:
    import threading

    cache = TtlCache()
    calls: list[int] = []
    gate = threading.Event()

    def loader() -> int:
        calls.append(1)
        gate.wait(timeout=1)
        return 7

    ts = [threading.Thread(target=lambda: cache.get_or_set("k", loader)) for _ in range(3)]
    for t in ts:
        t.start()
    gate.set()
    for t in ts:
        t.join(timeout=3)
    assert len(calls) == 1


def test_expired_entries_are_evicted() -> None:
    now = [0.0]
    cache = TtlCache(ttl=60, clock=lambda: now[0])
    for i in range(10):
        cache.get_or_set(("old", i), lambda: "x")
    now[0] = 61
    cache.get_or_set("new", lambda: "y")
    assert len(cache) == 1  # every expired entry went with the next write


def test_expired_entry_is_dropped_on_access() -> None:
    now = [0.0]
    cache = TtlCache(ttl=60, clock=lambda: now[0])
    cache.get_or_set("k", lambda: 1)
    now[0] = 61
    assert cache.get_or_set("k", lambda: 2) == 2
    assert len(cache) == 1


def test_key_locks_are_released_after_fetch() -> None:
    cache = TtlCache()
    for i in range(5):
        cache.get_or_set(i, lambda i=i: i)
    assert cache.pending_keys() == 0


def test_key_lock_released_when_loader_raises() -> None:
    cache = TtlCache()

    def boom() -> int:
        raise RuntimeError("x")

    with pytest.raises(RuntimeError):
        cache.get_or_set("k", boom)
    assert cache.pending_keys() == 0
    assert cache.get_or_set("k", lambda: 3) == 3


def test_clear_during_a_fetch_rejects_its_result() -> None:
    """A fetch that started before ``clear()`` (e.g. a sign-out) must not be stored."""
    cache = TtlCache()
    calls: list[int] = []

    def stale() -> str:
        calls.append(1)
        cache.clear()  # the sign-in changed while this fetch was in flight
        return "old account"

    assert cache.get_or_set("k", stale) == "old account"
    assert len(cache) == 0
    assert cache.get_or_set("k", lambda: "new account") == "new account"
    assert cache.get_or_set("k", lambda: "unused") == "new account"
