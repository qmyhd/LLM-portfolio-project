"""In-process cache that serves the last good value while it refreshes (stale-while-revalidate).

Holds market data only: nothing cached here may depend on who is asking, so one entry is safe
for the owner and for a guest. Every key is fetched by one caller at a time (single flight).
"""

from __future__ import annotations

import logging
import threading
import time
import weakref
from collections.abc import Callable, Hashable, Iterable
from datetime import UTC, datetime
from typing import Any, NamedTuple

logger = logging.getLogger(__name__)

_JOIN_LIMIT = 60.0  # longest a blocking caller waits for somebody else's fetch
_MAX_BACKGROUND = 8  # background fetches at once, over all caches: a hanging provider cannot pile up threads
_slots = threading.BoundedSemaphore(_MAX_BACKGROUND)
_all_caches: weakref.WeakSet[SwrCache] = weakref.WeakSet()


class Hit(NamedTuple):
    value: Any
    age: float  # seconds since the fetch
    fetched_at: datetime


class _Entry(NamedTuple):
    value: Any
    at: float
    fetched_at: datetime


class _Job:
    def __init__(self) -> None:
        self.started = time.monotonic()
        self.done = threading.Event()
        self.error: Exception | None = None


class SwrCache:
    """`fetch(keys)` returns {key: value}. A value of None means "the source has nothing for this
    key" (asked again after `miss` seconds); a key left out, or an exception, is a failure (asked
    again after `fail` seconds). Neither ever replaces a last good value.

    An entry younger than `fresh` is served as is. Up to `keep` it is still served, and a
    background refresh starts. Older ones count as missing. `raises=True` hands a fetch error to
    the blocking caller instead of only logging it.
    """

    def __init__(
        self,
        name: str,
        fetch: Callable[[list], dict],
        *,
        fresh: float,
        keep: float | None = None,
        miss: float | None = None,
        fail: float = 60.0,
        maxsize: int = 500,
        raises: bool = False,
    ) -> None:
        self.name = name
        self._fetch = fetch
        self.fresh = fresh
        self.keep = fresh if keep is None else keep
        self.miss = fresh if miss is None else miss
        self.fail = fail
        self.maxsize = maxsize
        self.raises = raises
        self._lock = threading.Lock()
        self._entries: dict[Hashable, _Entry] = {}
        self._retry_at: dict[Hashable, float] = {}
        self._jobs: dict[Hashable, _Job] = {}
        _all_caches.add(self)

    def clear(self) -> None:
        """Forget everything. A fetch still running will find its job gone and store nothing."""
        with self._lock:
            self._entries.clear()
            self._retry_at.clear()
            self._jobs.clear()

    def get_many(self, keys: Iterable[Hashable], wait: float | None = None) -> dict[Any, Hit]:
        """Fresh or last good values for `keys`; a key with neither is left out.

        `wait` is what to do about keys with no servable value: None fetches them now, in this
        thread; 0 starts a background fetch and returns at once; n seconds also starts one but
        gives it until n seconds after it began. Counting from the start means a source that
        hangs delays the callers of those first n seconds only.
        """
        keys = list(dict.fromkeys(keys))
        missing: list[Hashable] = []
        stale: list[Hashable] = []
        joined: list[_Job] = []
        mine: _Job | None = None
        with self._lock:
            now = time.monotonic()
            for key in keys:
                entry = self._entries.get(key)
                age = now - entry.at if entry else float("inf")
                if age < self.fresh or self._retry_at.get(key, 0.0) > now:
                    continue
                servable = age < self.keep
                running = self._jobs.get(key)
                if running:
                    if not servable:
                        joined.append(running)
                else:
                    (stale if servable else missing).append(key)
            if missing:
                mine = self._register(missing)
            refresh = self._register(stale) if stale else None

        if refresh:
            self._start(stale, refresh)
        if mine and wait is None:
            self._run(missing, mine)
            if mine.error and self.raises:
                raise mine.error
        elif mine:
            self._start(missing, mine)
            joined.append(mine)
        for job in dict.fromkeys(joined):
            limit = _JOIN_LIMIT if wait is None else job.started + wait - time.monotonic()
            if limit > 0:
                job.done.wait(limit)
            if wait is None and self.raises and job.error:
                raise job.error

        with self._lock:
            now = time.monotonic()
            return {
                k: Hit(e.value, now - e.at, e.fetched_at)
                for k in keys
                if (e := self._entries.get(k)) and now - e.at < self.keep
            }

    def stale_since(self, key: Hashable) -> datetime | None:
        """When the value being served for `key` was fetched, if it is past its fresh time."""
        with self._lock:
            entry = self._entries.get(key)
            age = time.monotonic() - entry.at if entry else 0.0
            return entry.fetched_at if entry and self.fresh <= age < self.keep else None

    def _register(self, keys: list[Hashable]) -> _Job:
        job = _Job()
        for key in keys:
            self._jobs[key] = job
        return job

    def _start(self, keys: list[Hashable], job: _Job) -> None:
        def target() -> None:
            try:
                self._run(keys, job)
            finally:
                _slots.release()

        if not _slots.acquire(blocking=False):
            logger.warning("%s: too many background fetches running, skipped %d key(s)", self.name, len(keys))
            self._finish(keys, job, None)
            return
        try:
            threading.Thread(target=target, name=f"swr-{self.name}", daemon=True).start()
        except RuntimeError as exc:  # no thread to be had: give the keys back
            _slots.release()
            job.error = exc
            self._finish(keys, job, None)

    def _run(self, keys: list[Hashable], job: _Job) -> None:
        result: dict = {}
        try:
            result = self._fetch(keys) or {}
        except Exception as exc:
            job.error = exc
            logger.warning("%s: fetch failed for %d key(s): %s", self.name, len(keys), exc)
        finally:
            self._finish(keys, job, result)

    def _finish(self, keys: list[Hashable], job: _Job, result: dict | None) -> None:
        """Store `result` (None: the fetch never ran, so nothing is remembered) and wake waiters."""
        with self._lock:
            now, wall = time.monotonic(), datetime.now(UTC)
            for key in keys:
                if self._jobs.get(key) is not job:
                    continue  # cleared meanwhile
                del self._jobs[key]
                if result is None:
                    continue
                value = result.get(key)
                if value is not None:
                    self._entries[key] = _Entry(value, now, wall)
                    self._retry_at.pop(key, None)
                else:
                    self._retry_at[key] = now + (self.miss if key in result else self.fail)
            self._trim(now)
        job.done.set()

    def _trim(self, now: float) -> None:
        extra = len(self._entries) - self.maxsize
        if extra > 0:
            for key in sorted(self._entries, key=lambda k: self._entries[k].at)[:extra]:
                del self._entries[key]
        if len(self._retry_at) > self.maxsize:
            self._retry_at = {k: t for k, t in self._retry_at.items() if t > now}


def clear_all() -> None:
    """Empty every cache (tests)."""
    for cache in list(_all_caches):
        cache.clear()
