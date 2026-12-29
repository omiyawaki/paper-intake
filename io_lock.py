"""Process-shared file locks, unique temp files, and bounded once-guards.

Write paths that used a single ``path.tmp`` sibling crashed when two
callers renamed it at the same millisecond. Unique temps plus an flock
around load-modify-save close that window.

Lockfiles are never unlinked: removing a lockfile while waiters hold the
old inode lets a new process lock a different inode and run concurrently.
"""
from __future__ import annotations

import fcntl
import hashlib
import os
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

LOCK_DIR = Path(__file__).parent / '.locks'

_DEFAULT_TTL_S = 3600.0
_DEFAULT_MAX_SIZE = 4096
KEYED_LOCK_BUCKETS = 128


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


def try_nonblocking_lock(path):
    """LOCK_EX|LOCK_NB on a persistent lockfile. Return the open file or None.

    Caller closes the file to release. The lockfile is never unlinked.
    """
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fh = open(dest, 'a+')
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    return fh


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
    """Fixed-bucket ``threading.Lock`` plus a persistent flock (never unlinked).

    Keys hash into ``buckets`` slots (default 128), so neither the
    in-memory map nor the lockfile directory grows with distinct DOIs
    or citekeys. The thread lock serializes in-process callers (flock
    on two fds of the same inode can deadlock a single process). The
    flock serializes worker / server / poller / watcher processes.
    """

    def __init__(
        self,
        lock_dir=None,
        prefix: str = 'key',
        *,
        cross_process: bool = True,
        buckets: int = KEYED_LOCK_BUCKETS,
    ) -> None:
        self._lock_dir = Path(lock_dir) if lock_dir is not None else None
        self._prefix = prefix or 'key'
        self._cross_process = cross_process
        self._buckets = max(1, int(buckets))
        self._guard = threading.Lock()
        self._local: dict[str, threading.Lock] = {}

    def _dir(self) -> Path:
        dest = self._lock_dir if self._lock_dir is not None else LOCK_DIR
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        return dest

    def _bucket(self, key: str) -> int:
        digest = hashlib.sha256(
            f'{self._prefix}:{key or ""}'.encode('utf-8')
        ).digest()
        return int.from_bytes(digest[:8], 'big') % self._buckets

    def _path(self, key: str) -> Path:
        return self._dir() / f'{self._prefix}-{self._bucket(key):03d}.lock'

    @contextmanager
    def locked(self, key: str) -> Iterator[None]:
        bucket = str(self._bucket(key))
        with self._guard:
            local = self._local.setdefault(bucket, threading.Lock())
        with local:
            if not self._cross_process:
                yield
                return
            fh = open(self._path(key), 'a+')
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                yield
            finally:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                finally:
                    fh.close()


class OnceGuard:
    """Claim a key at most once until ``release``, expiry, or size eviction."""

    def __init__(
        self,
        ttl_s: float = _DEFAULT_TTL_S,
        max_size: int = _DEFAULT_MAX_SIZE,
    ) -> None:
        self._ttl_s = ttl_s
        self._max_size = max_size
        self._guard = threading.Lock()
        self._claimed: dict[str, float] = {}

    def _evict_unlocked(self, now: float) -> None:
        if self._ttl_s > 0:
            expired = [
                key for key, claimed_at in self._claimed.items()
                if now - claimed_at > self._ttl_s
            ]
            for key in expired:
                del self._claimed[key]
        while len(self._claimed) > self._max_size:
            oldest = min(self._claimed, key=self._claimed.get)
            del self._claimed[oldest]

    def claim(self, key: str) -> bool:
        now = time.monotonic()
        with self._guard:
            self._evict_unlocked(now)
            if key in self._claimed:
                return False
            if len(self._claimed) >= self._max_size:
                oldest = min(self._claimed, key=self._claimed.get)
                del self._claimed[oldest]
            self._claimed[key] = now
            return True

    def release(self, key: str) -> None:
        with self._guard:
            self._claimed.pop(key, None)

    def clear(self) -> None:
        with self._guard:
            self._claimed.clear()


class OperationGate:
    """In-flight + success cache for ``X-Glean-Operation-ID`` retries.

    Only 2xx responses are remembered. 4xx/5xx and timeouts must not
    wedge a later retry of the same operation id.
    """

    def __init__(
        self,
        ttl_s: float = _DEFAULT_TTL_S,
        max_size: int = _DEFAULT_MAX_SIZE,
    ) -> None:
        self._ttl_s = ttl_s
        self._max_size = max_size
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, int, dict]] = {}
        self._inflight: dict[str, threading.Event] = {}

    def _evict_unlocked(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if self._ttl_s > 0:
            expired = [
                key for key, (claimed_at, _status, _body) in self._cache.items()
                if now - claimed_at > self._ttl_s
            ]
            for key in expired:
                del self._cache[key]
        while len(self._cache) > self._max_size:
            self._cache.pop(next(iter(self._cache)))

    def peek(self, operation_id: str | None) -> tuple[int, dict] | None:
        if not operation_id:
            return None
        with self._lock:
            self._evict_unlocked()
            cached = self._cache.get(operation_id)
        if cached is None:
            return None
        _claimed_at, status, body = cached
        return status, dict(body)

    def begin(self, operation_id: str | None, timeout: float = 620.0) -> bool:
        """Return True if this caller should execute the mutation."""
        if not operation_id:
            return True
        deadline = time.monotonic() + timeout
        while True:
            wait_event: threading.Event | None = None
            with self._lock:
                self._evict_unlocked()
                if operation_id in self._cache:
                    return False
                event = self._inflight.get(operation_id)
                if event is None:
                    self._inflight[operation_id] = threading.Event()
                    return True
                wait_event = event
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if not wait_event.wait(timeout=remaining):
                return False

    def remember(self, operation_id: str | None, status: int, body: dict) -> None:
        if not operation_id or not (200 <= status < 300):
            return
        now = time.monotonic()
        with self._lock:
            self._evict_unlocked(now)
            self._cache.pop(operation_id, None)
            self._cache[operation_id] = (now, status, dict(body))
            while len(self._cache) > self._max_size:
                self._cache.pop(next(iter(self._cache)))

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
