"""Process-shared file locks, unique temp files, and in-process keyed locks.

Write paths that used a single ``path.tmp`` sibling crashed when two
callers renamed it at the same millisecond. Unique temps plus an flock
around load-modify-save close that window.
"""
from __future__ import annotations

import fcntl
import os
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


@contextmanager
def exclusive_file_lock(path) -> Iterator[None]:
    """Hold an exclusive flock on ``path.lock`` for the duration of the body."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    lock_path = dest.with_name(dest.name + '.lock')
    fh = open(lock_path, 'a+')
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def atomic_replace(dest, writer) -> None:
    """Call ``writer(tmp_path)`` then ``os.replace`` onto ``dest``.

    The temp name includes a UUID so concurrent writers cannot unlink
    each other's temp file out from under ``os.replace``.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f'.{dest.name}.{uuid.uuid4().hex}.tmp')
    try:
        writer(tmp)
        os.replace(tmp, dest)
    except Exception:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise


class KeyedLocks:
    """One ``threading.Lock`` per key, created lazily."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    @contextmanager
    def locked(self, key: str) -> Iterator[None]:
        with self._guard:
            lock = self._locks.setdefault(key or '', threading.Lock())
        with lock:
            yield


class OnceGuard:
    """Claim a key at most once until ``release`` or ``clear``."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._claimed: set[str] = set()

    def claim(self, key: str) -> bool:
        with self._guard:
            if key in self._claimed:
                return False
            self._claimed.add(key)
            return True

    def release(self, key: str) -> None:
        with self._guard:
            self._claimed.discard(key)

    def clear(self) -> None:
        with self._guard:
            self._claimed.clear()


class OperationGate:
    """In-flight + completed cache for ``X-Glean-Operation-ID`` retries."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[int, dict]] = {}
        self._inflight: dict[str, threading.Event] = {}

    def peek(self, operation_id: str | None) -> tuple[int, dict] | None:
        if not operation_id:
            return None
        with self._lock:
            cached = self._cache.get(operation_id)
        if cached is None:
            return None
        status, body = cached
        return status, dict(body)

    def begin(self, operation_id: str | None, timeout: float = 620.0) -> bool:
        """Return True if this caller should execute the mutation."""
        if not operation_id:
            return True
        wait_event: threading.Event | None = None
        with self._lock:
            if operation_id in self._cache:
                return False
            event = self._inflight.get(operation_id)
            if event is None:
                self._inflight[operation_id] = threading.Event()
                return True
            wait_event = event
        wait_event.wait(timeout=timeout)
        return False

    def remember(self, operation_id: str | None, status: int, body: dict) -> None:
        if not operation_id or status >= 500:
            return
        with self._lock:
            self._cache[operation_id] = (status, dict(body))

    def finish(self, operation_id: str | None) -> None:
        if not operation_id:
            return
        with self._lock:
            event = self._inflight.pop(operation_id, None)
        if event is not None:
            event.set()

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
            events = list(self._inflight.values())
            self._inflight.clear()
        for event in events:
            event.set()
