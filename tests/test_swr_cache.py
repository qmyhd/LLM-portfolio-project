"""SwrCache: last good value while refreshing, one fetch per key, and a bounded wait."""

import threading
import time

import pytest

from src import swr_cache
from src.swr_cache import SwrCache


class Clock:
    def __init__(self, monkeypatch):
        self.offset = 0.0
        real = time.monotonic
        monkeypatch.setattr(swr_cache.time, "monotonic", lambda: real() + self.offset)


@pytest.fixture
def clock(monkeypatch):
    return Clock(monkeypatch)


def until(check, timeout=3.0):
    end = time.perf_counter() + timeout
    while time.perf_counter() < end:
        if check():
            return True
        time.sleep(0.005)
    return False


def values(hits):
    return {k: h.value for k, h in hits.items()}


def test_a_fresh_value_is_served_without_a_fetch_and_a_batch_is_one_fetch():
    calls = []
    cache = SwrCache("t", lambda ks: calls.append(list(ks)) or {k: k * 2 for k in ks}, fresh=60)
    assert values(cache.get_many([1, 2, 2])) == {1: 2, 2: 4}
    assert values(cache.get_many([2, 1])) == {1: 2, 2: 4}
    assert calls == [[1, 2]]


def test_a_stale_value_is_served_at_once_while_it_refreshes(clock):
    gate = threading.Event()
    answers = iter(["old", "new"])

    def fetch(keys):
        value = next(answers)
        if value == "new":
            gate.wait(5)
        return dict.fromkeys(keys, value)

    cache = SwrCache("t", fetch, fresh=10, keep=100)
    cache.get_many(["a"])
    assert cache.stale_since("a") is None
    clock.offset = 20
    started = time.perf_counter()
    hit = cache.get_many(["a"])["a"]  # even a blocking caller gets the last good value
    assert time.perf_counter() - started < 1
    assert hit.value == "old" and hit.age >= 20
    assert cache.stale_since("a") == hit.fetched_at
    gate.set()
    assert until(lambda: cache.get_many(["a"])["a"].value == "new")


def test_a_value_past_keep_is_not_served(clock):
    cache = SwrCache("t", lambda ks: dict.fromkeys(ks, 1), fresh=10, keep=100)
    cache.get_many(["a"])
    clock.offset = 101
    gate = threading.Event()
    cache._fetch = lambda ks: gate.wait(5) and {}
    assert cache.get_many(["a"], wait=0) == {}
    gate.set()


def test_failures_and_empty_answers_keep_the_last_good_value_and_are_not_retried_at_once(clock):
    calls = []
    mode = {"v": "ok"}

    def fetch(keys):
        calls.append(mode["v"])
        if mode["v"] == "boom":
            raise RuntimeError("down")
        return dict.fromkeys(keys, 1 if mode["v"] == "ok" else None)

    cache = SwrCache("t", fetch, fresh=10, keep=1000, miss=50, fail=5)
    cache.get_many(["a"])
    for bad, retry_after in (("boom", 5), ("empty", 50)):
        mode["v"] = bad
        clock.offset += 20
        n = len(calls)
        assert cache.get_many(["a"], wait=0)["a"].value == 1
        assert until(lambda n=n: len(calls) == n + 1 and not cache._jobs)
        assert cache.get_many(["a"], wait=0)["a"].value == 1
        assert len(calls) == n + 1  # remembered
        clock.offset += retry_after + 1
        cache.get_many(["a"], wait=0)
        assert until(lambda n=n: len(calls) == n + 2 and not cache._jobs)
        clock.offset += retry_after + 1


def test_concurrent_callers_share_one_fetch():
    calls = []
    gate = threading.Event()

    def fetch(keys):
        calls.append(list(keys))
        gate.wait(5)
        return dict.fromkeys(keys, 7)

    cache = SwrCache("t", fetch, fresh=60)
    got = []
    threads = [threading.Thread(target=lambda: got.append(values(cache.get_many(["a"])))) for _ in range(6)]
    for t in threads:
        t.start()
    assert until(lambda: calls)
    gate.set()
    for t in threads:
        t.join(5)
    assert got == [{"a": 7}] * 6 and calls == [["a"]]


def test_a_hanging_source_delays_only_the_first_wait_seconds():
    gate = threading.Event()
    cache = SwrCache("t", lambda ks: gate.wait(10) and {}, fresh=60)
    t0 = time.perf_counter()
    assert cache.get_many(["a"], wait=0) == {}
    assert time.perf_counter() - t0 < 0.2
    assert cache.get_many(["a"], wait=0.3) == {}
    t1 = time.perf_counter()
    assert t1 - t0 < 1
    assert cache.get_many(["a"], wait=0.3) == {}  # the same fetch is already over its time
    assert time.perf_counter() - t1 < 0.2
    gate.set()


def test_raises_reaches_the_blocking_caller_and_the_next_call_tries_again():
    answers = [RuntimeError("db"), {"a": 1}]

    def fetch(_keys):
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a

    cache = SwrCache("t", fetch, fresh=60, fail=0, raises=True)
    with pytest.raises(RuntimeError, match="db"):
        cache.get_many(["a"])
    assert values(cache.get_many(["a"])) == {"a": 1}


def test_clear_discards_a_fetch_that_is_still_running():
    gate = threading.Event()

    def fetch(keys):
        gate.wait(5)
        return dict.fromkeys(keys, "late")

    cache = SwrCache("t", fetch, fresh=60)
    cache.get_many(["a"], wait=0)
    job = cache._jobs["a"]
    cache.clear()
    gate.set()
    assert job.done.wait(5)
    assert cache._entries == {}


def test_size_is_bounded():
    cache = SwrCache("t", lambda ks: {k: k for k in ks}, fresh=60, maxsize=3)
    for i in range(10):
        cache.get_many([i])
    assert sorted(cache._entries) == [7, 8, 9]


def test_background_fetches_are_capped(monkeypatch):
    monkeypatch.setattr(swr_cache, "_slots", threading.BoundedSemaphore(1))
    gate = threading.Event()
    calls = []

    def fetch(keys):
        calls.append(keys)
        gate.wait(5)
        return dict.fromkeys(keys, 1)

    cache = SwrCache("t", fetch, fresh=60)
    cache.get_many(["a"], wait=0)
    assert until(lambda: calls)
    cache.get_many(["b"], wait=0)
    assert calls == [["a"]] and "b" not in cache._jobs  # free to be tried again
    gate.set()
    assert until(lambda: not cache._jobs)
