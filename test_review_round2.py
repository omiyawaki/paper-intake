"""Round-2 regressions for Muse's six blockers on PR #8.

Covers archive OnceGuard release-on-failure, persistent lockfiles,
OperationGate success-only caching, cross-process DOI/citekey flock,
TTL/size-bounded guards, and digest/inventory/migration races.
"""
from __future__ import annotations

import json
import threading
import time
import types
from datetime import datetime, timezone
from multiprocessing import Process
from pathlib import Path

import pytest

import archive_worker
import custom_poller
import digest
import digest_state
import inventory
import io_lock
import retry_queue
import worker
from io_lock import (
    KeyedLocks,
    OnceGuard,
    OperationGate,
    exclusive_file_lock,
    try_nonblocking_lock,
)
from relevance_filter import PaperMeta, Verdict
from test_idempotency_stress import (
    AUTHOR,
    CITEKEY,
    DOI,
    _assert_no_thread_crash,
    fire_twice,
    isolated_state,  # noqa: F401 — pytest fixture
)


# ---------- 1. Archive OnceGuard release on failure ----------


def test_archive_releases_guard_after_not_found(isolated_state, monkeypatch):
    fetches = []
    monkeypatch.setattr(archive_worker, "_assert_mini_host", lambda: None)
    monkeypatch.setattr(
        archive_worker.archive_mirrors, "resolve_mirrors",
        lambda: types.SimpleNamespace(scihub=[], libgen=[], annas=[], source="test"),
    )
    monkeypatch.setattr(archive_worker.archive_fetch, "close_browser", lambda: None)

    def fake_fetch(**kwargs):
        fetches.append(kwargs["doi"])
        return types.SimpleNamespace(
            ok=False, pdf_bytes=b"", tried=["scihub"],
            reason="not found", label="scihub",
        )

    monkeypatch.setattr(archive_worker.archive_fetch, "fetch_archive_pdf", fake_fetch)
    monkeypatch.setattr(archive_worker, "report_attempt", lambda **_: None)

    entry = {"doi": DOI, "citekey": CITEKEY, "title": "Stress", "year": 2020}
    assert archive_worker.process_entry(entry) == "failed"
    assert archive_worker.process_entry(entry) == "failed"
    assert fetches == [DOI, DOI]


def test_archive_releases_guard_after_attach_error(isolated_state, monkeypatch):
    fetches = []
    monkeypatch.setattr(archive_worker, "_assert_mini_host", lambda: None)
    monkeypatch.setattr(
        archive_worker.archive_mirrors, "resolve_mirrors",
        lambda: types.SimpleNamespace(scihub=[], libgen=[], annas=[], source="test"),
    )
    monkeypatch.setattr(archive_worker.archive_fetch, "close_browser", lambda: None)
    monkeypatch.setattr(
        archive_worker.archive_fetch, "fetch_archive_pdf",
        lambda **kwargs: types.SimpleNamespace(
            ok=True, pdf_bytes=b"%PDF-1.4\n", tried=["scihub"],
            reason="", label="scihub",
        ) or fetches.append(kwargs["doi"]),
    )
    monkeypatch.setattr(
        archive_worker.archive_fetch, "write_temp_pdf",
        lambda pdf_bytes, prefix="x": str(isolated_state.tmp / "archive.pdf"),
    )
    (isolated_state.tmp / "archive.pdf").write_bytes(b"%PDF-1.4\n")
    monkeypatch.setattr(archive_worker, "attach_pdf", lambda citekey, path: (False, "boom"))
    monkeypatch.setattr(archive_worker, "report_attempt", lambda **_: None)

    entry = {"doi": DOI, "citekey": CITEKEY, "title": "Stress", "year": 2020}
    assert archive_worker.process_entry(entry) == "attach_failed"
    assert archive_worker.process_entry(entry) == "attach_failed"


def test_archive_keeps_guard_after_successful_attach(isolated_state, monkeypatch):
    fetches = []
    monkeypatch.setattr(archive_worker, "_assert_mini_host", lambda: None)
    monkeypatch.setattr(
        archive_worker.archive_mirrors, "resolve_mirrors",
        lambda: types.SimpleNamespace(scihub=[], libgen=[], annas=[], source="test"),
    )
    monkeypatch.setattr(archive_worker.archive_fetch, "close_browser", lambda: None)

    def fake_fetch(**kwargs):
        fetches.append(kwargs["doi"])
        return types.SimpleNamespace(
            ok=True, pdf_bytes=b"%PDF-1.4\n", tried=["scihub"],
            reason="", label="scihub",
        )

    monkeypatch.setattr(archive_worker.archive_fetch, "fetch_archive_pdf", fake_fetch)
    monkeypatch.setattr(
        archive_worker.archive_fetch, "write_temp_pdf",
        lambda pdf_bytes, prefix="x": str(isolated_state.tmp / "ok.pdf"),
    )
    (isolated_state.tmp / "ok.pdf").write_bytes(b"%PDF-1.4\n")
    monkeypatch.setattr(archive_worker, "attach_pdf", lambda citekey, path: (True, "ok"))
    monkeypatch.setattr(archive_worker, "report_attempt", lambda **_: None)

    entry = {"doi": DOI, "citekey": CITEKEY, "title": "Stress", "year": 2020}
    assert archive_worker.process_entry(entry) == "attached"
    assert archive_worker.process_entry(entry) == "duplicate"
    assert fetches == [DOI]


# ---------- 2. Persistent lockfiles (never unlink) ----------


def test_try_nonblocking_lock_leaves_file_and_inode(tmp_path):
    path = tmp_path / "scan.lock"
    fh = try_nonblocking_lock(path)
    assert fh is not None
    inode = path.stat().st_ino
    fh.close()
    assert path.is_file()
    assert path.stat().st_ino == inode
    fh2 = try_nonblocking_lock(path)
    assert fh2 is not None
    assert path.stat().st_ino == inode
    overlapping = try_nonblocking_lock(path)
    assert overlapping is None
    fh2.close()


def test_worker_scan_does_not_unlink_lockfile(isolated_state, monkeypatch):
    monkeypatch.setattr(worker, "_run_scan_unlocked", lambda dry_run: None)
    worker.run_scan(False)
    assert Path(worker.LOCK_PATH).is_file()


def test_poller_tick_does_not_unlink_lockfile(isolated_state, monkeypatch):
    monkeypatch.setattr(custom_poller, "load_feeds", lambda: [])
    monkeypatch.setattr(custom_poller, "load_state", lambda: {})
    monkeypatch.setattr(custom_poller, "save_state", lambda state: None)
    monkeypatch.setattr(custom_poller, "_scan_scholar_alerts_imap", lambda dry_run: None)
    custom_poller.run_tick(dry_run=False, force=True, scan_mail=False)
    assert Path(custom_poller.LOCK_PATH).is_file()


def test_lockfile_unlink_race_two_children_cannot_both_hold(tmp_path):
    """NB lockers racing after a release: exactly one holder, same inode."""
    path = tmp_path / "tick.lock"
    first = try_nonblocking_lock(path)
    assert first is not None
    inode = path.stat().st_ino
    first.close()
    assert path.is_file()
    assert path.stat().st_ino == inode

    def attempt():
        fh = try_nonblocking_lock(path)
        if fh is None:
            return False
        time.sleep(0.15)
        fh.close()
        return True

    results, errors = fire_twice(attempt)
    _assert_no_thread_crash(errors)
    assert sorted(results) == [False, True]
    assert path.is_file()
    assert path.stat().st_ino == inode


# ---------- 3. OperationGate: no 4xx/5xx wedge ----------


def test_operation_gate_does_not_cache_4xx_or_5xx():
    gate = OperationGate()
    gate.remember("op", 409, {"ok": False, "error": "operation_in_progress"})
    assert gate.peek("op") is None
    assert gate.begin("op") is True
    gate.finish("op")

    gate.remember("op", 500, {"ok": False, "error": "boom"})
    assert gate.peek("op") is None
    assert gate.begin("op") is True
    gate.finish("op")

    gate.remember("op", 400, {"ok": False, "error": "missing"})
    assert gate.peek("op") is None


def test_operation_gate_timeout_does_not_wedge_later_retry():
    gate = OperationGate()
    assert gate.begin("op", timeout=0.01) is True
    waiter = []

    def wait():
        waiter.append(gate.begin("op", timeout=0.05))

    thread = threading.Thread(target=wait)
    thread.start()
    thread.join(timeout=5)
    assert waiter == [False]
    assert gate.peek("op") is None
    gate.finish("op")
    assert gate.begin("op") is True


def test_operation_gate_replays_only_success():
    gate = OperationGate()
    gate.remember("op", 200, {"ok": True, "citekey": CITEKEY})
    assert gate.peek("op") == (200, {"ok": True, "citekey": CITEKEY})
    assert gate.begin("op") is False


# ---------- 4. Cross-process DOI/citekey flock ----------


def _mp_increment(lock_dir: str, key: str, counter: str, n: int, delay: float) -> None:
    locks = KeyedLocks(lock_dir=lock_dir, prefix="doi")
    path = Path(counter)
    for _ in range(n):
        with locks.locked(key):
            current = int(path.read_text())
            time.sleep(delay)
            path.write_text(str(current + 1))


def test_doi_keyed_locks_serialize_two_processes(tmp_path):
    counter = tmp_path / "counter"
    counter.write_text("0")
    lock_dir = str(tmp_path / "locks")
    procs = [
        Process(target=_mp_increment, args=(lock_dir, DOI, str(counter), 5, 0.01))
        for _ in range(2)
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(timeout=15)
        assert proc.exitcode == 0
    assert counter.read_text() == "10"
    leftovers = list(Path(lock_dir).glob("*.lock"))
    assert leftovers, "lockfiles must persist"
    for lock in leftovers:
        assert lock.is_file()


def test_keyed_locks_never_unlink_lockfile(tmp_path):
    lock_dir = tmp_path / "locks"
    locks = KeyedLocks(lock_dir=str(lock_dir), prefix="citekey")
    with locks.locked(CITEKEY):
        files = list(lock_dir.glob("*.lock"))
        assert len(files) == 1
        inode = files[0].stat().st_ino
    assert files[0].is_file()
    assert files[0].stat().st_ino == inode


# ---------- 5. TTL, max-size, failed poller DOI not marked seen ----------


def test_once_guard_ttl_and_max_size():
    guard = OnceGuard(ttl_s=0.05, max_size=2)
    assert guard.claim("a")
    assert not guard.claim("a")
    time.sleep(0.07)
    assert guard.claim("a")

    capped = OnceGuard(ttl_s=3600, max_size=2)
    assert capped.claim("x")
    assert capped.claim("y")
    assert capped.claim("z")
    assert capped.claim("x"), "oldest key must be evicted at max_size"


def test_operation_gate_ttl_and_max_size():
    gate = OperationGate(ttl_s=0.05, max_size=2)
    gate.remember("a", 200, {"n": 1})
    assert gate.peek("a") is not None
    time.sleep(0.07)
    assert gate.peek("a") is None

    gate = OperationGate(ttl_s=3600, max_size=2)
    gate.remember("a", 200, {"n": 1})
    gate.remember("b", 200, {"n": 2})
    gate.remember("c", 200, {"n": 3})
    assert gate.peek("a") is None
    assert gate.peek("c") is not None


def test_poller_classify_failure_not_marked_duplicate(isolated_state, monkeypatch):
    classifies = []
    monkeypatch.setattr(
        custom_poller, "_conditional_get",
        lambda url, fs: (200, b"<feed />", {}),
    )

    def fake_parse(_body):
        return types.SimpleNamespace(entries=[{
            "id": "entry-fail",
            "link": "https://example.test/paper",
            "title": "Stress Paper",
        }])

    monkeypatch.setitem(
        __import__("sys").modules,
        "feedparser",
        types.SimpleNamespace(parse=fake_parse),
    )
    meta = PaperMeta(title="Stress Paper", authors=AUTHOR, journal="J", doi=DOI)
    monkeypatch.setattr(
        custom_poller, "entry_to_paper_meta", lambda entry, feed: (meta, DOI)
    )
    monkeypatch.setattr(custom_poller, "blacklisted_work_type_reason", lambda *_: None)

    def classify(paper, backend="consensus"):
        classifies.append(paper.doi)
        raise RuntimeError("llm down")

    monkeypatch.setattr(custom_poller, "classify_paper", classify)
    feed = {"url": "https://example.test/feed"}
    custom_poller.poll_one_feed(feed, {}, dry_run=False)
    custom_poller.poll_one_feed(feed, {}, dry_run=False)
    assert classifies == [DOI, DOI]


# ---------- 6. Digest sent marker, unique rotate, inventory, migration ----------


def test_digest_does_not_resend_when_rotate_fails(isolated_state, monkeypatch):
    digest_state.append(kind="scholar", status="added", title="Stress Paper", doi=DOI)
    sends = []
    monkeypatch.setattr(digest, "_send", lambda *args: sends.append(args))
    monkeypatch.setattr(digest.pdf_backlog, "reconcile", lambda: None)
    monkeypatch.setattr(digest.pdf_backlog, "count", lambda: 0)

    def boom():
        raise OSError("disk full")

    monkeypatch.setattr(digest_state, "rotate_unlocked", boom)
    with pytest.raises(OSError):
        digest.main([])
    assert len(sends) == 1
    assert isolated_state.digest.exists()

    restored = []

    def fake_rotate():
        restored.append(True)
        isolated_state.digest.unlink()
        isolated_state.digest_archive.mkdir(exist_ok=True)
        dest = isolated_state.digest_archive / "restored.jsonl"
        dest.write_text("ok\n")
        return dest

    monkeypatch.setattr(digest_state, "rotate_unlocked", fake_rotate)
    digest.main([])
    assert len(sends) == 1, "must not send again after a successful first send"
    assert restored == [True]


def test_digest_rotate_same_second_keeps_both_files(monkeypatch, tmp_path):
    pending = tmp_path / "digest_events.jsonl"
    archive = tmp_path / "digest_archive"
    monkeypatch.setattr(digest_state, "DIGEST_PATH", pending)
    monkeypatch.setattr(digest_state, "ARCHIVE_DIR", archive)

    class FrozenDateTime:
        @staticmethod
        def now(tz=None):
            return datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(digest_state, "datetime", FrozenDateTime)
    pending.write_text('{"n":1}\n')
    first = digest_state.rotate_unlocked()
    pending.write_text('{"n":2}\n')
    second = digest_state.rotate_unlocked()
    assert first is not None and second is not None
    assert first != second
    assert first.exists() and second.exists()
    assert first.read_text() == '{"n":1}\n'
    assert second.read_text() == '{"n":2}\n'


def test_inventory_cache_concurrent_unique_tmp(tmp_path, monkeypatch):
    cache = tmp_path / "cache.json"
    monkeypatch.setattr(inventory, "CACHE_PATH", str(cache))
    results, errors = fire_twice(lambda: inventory._save_cache({"10.1": "A"}))
    _assert_no_thread_crash(errors)
    assert json.loads(cache.read_text()) == {"10.1": "A"}


def test_inventory_regenerate_atomic_out(tmp_path, monkeypatch):
    out = tmp_path / "library_publishers.md"
    monkeypatch.setattr(inventory, "CACHE_PATH", str(tmp_path / "cache.json"))
    monkeypatch.setattr(inventory, "fetch_dois", lambda: ["10.1234/abc"])
    monkeypatch.setattr(inventory, "explicit_handlers", lambda: {})
    monkeypatch.setattr(inventory, "lookup_publisher", lambda prefix: "Example Press")
    n_dois, n_prefixes = inventory.regenerate(str(out), verbose=False)
    assert n_dois == 1 and n_prefixes == 1
    text = out.read_text()
    assert "10.1234" in text
    assert "Example Press" in text
    leftovers = list(tmp_path.glob(".*.tmp"))
    assert leftovers == []


def test_migrate_legacy_gaveup_locked_no_corrupt(tmp_path, monkeypatch):
    legacy = tmp_path / "pending_verify_gaveup.json"
    investigate = tmp_path / "pending_verify_investigate.json"
    monkeypatch.setattr(retry_queue, "QUEUE_PATH", str(tmp_path / "pending_verify.json"))
    monkeypatch.setattr(retry_queue, "LEGACY_GAVEUP_PATH", str(legacy))
    monkeypatch.setattr(retry_queue, "INVESTIGATE_PATH", str(investigate))
    (tmp_path / "pending_verify.json").write_text("{}")
    legacy.write_text(json.dumps({
        "mid|10.1/a": {
            "message_id": "mid", "doi": "10.1/a", "method": "url",
            "title": "T", "authors_line": "", "publisher_url": "",
            "alert_author": "", "subject": "",
            "first_seen": 1, "last_retry": 1, "next_retry": 1,
            "retry_count": 6, "last_reason": "404",
        }
    }))
    investigate.write_text("{}")
    orig = retry_queue._load

    def slow_load(path):
        data = orig(path)
        time.sleep(0.05)
        return data

    monkeypatch.setattr(retry_queue, "_load", slow_load)
    results, errors = fire_twice(retry_queue.migrate_legacy_gaveup)
    _assert_no_thread_crash(errors)
    json.loads(investigate.read_text())
    assert not legacy.exists()
    moved = [n for n in results if isinstance(n, int)]
    assert sum(moved) >= 1


# ---------- Round 3: lock order, poller route release, hashed buckets ----------


_LEGACY_ENTRY = {
    "message_id": "mid", "doi": "10.1/a", "method": "url",
    "title": "T", "authors_line": "", "publisher_url": "",
    "alert_author": "", "subject": "",
    "first_seen": 1, "last_retry": 1, "next_retry": 1,
    "retry_count": 6, "last_reason": "404",
}


def test_migrate_blocks_while_queue_lock_held(tmp_path, monkeypatch):
    queue = tmp_path / "pending_verify.json"
    legacy = tmp_path / "pending_verify_gaveup.json"
    investigate = tmp_path / "pending_verify_investigate.json"
    monkeypatch.setattr(retry_queue, "QUEUE_PATH", str(queue))
    monkeypatch.setattr(retry_queue, "LEGACY_GAVEUP_PATH", str(legacy))
    monkeypatch.setattr(retry_queue, "INVESTIGATE_PATH", str(investigate))
    queue.write_text("{}")
    investigate.write_text("{}")
    legacy.write_text(json.dumps({"mid|10.1/a": _LEGACY_ENTRY}))

    started = threading.Event()
    finished = threading.Event()

    def run():
        started.set()
        retry_queue.migrate_legacy_gaveup()
        finished.set()

    with exclusive_file_lock(queue):
        thread = threading.Thread(target=run)
        thread.start()
        assert started.wait(timeout=2)
        time.sleep(0.3)
        assert not finished.is_set(), "migration must wait while QUEUE is held"
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert finished.is_set()
    assert json.loads(investigate.read_text())
    assert not legacy.exists()


def _stub_single_entry_feed(monkeypatch, entry_id="entry-1"):
    monkeypatch.setattr(
        custom_poller, "_conditional_get",
        lambda url, fs: (200, b"<feed />", {}),
    )

    def fake_parse(_body):
        return types.SimpleNamespace(entries=[{
            "id": entry_id,
            "link": "https://example.test/paper",
            "title": "Stress Paper",
        }])

    monkeypatch.setitem(
        __import__("sys").modules,
        "feedparser",
        types.SimpleNamespace(parse=fake_parse),
    )
    meta = PaperMeta(title="Stress Paper", authors=AUTHOR, journal="J", doi=DOI)
    monkeypatch.setattr(
        custom_poller, "entry_to_paper_meta", lambda entry, feed: (meta, DOI)
    )
    monkeypatch.setattr(custom_poller, "blacklisted_work_type_reason", lambda *_: None)
    return meta


def test_poller_save_failed_not_marked_duplicate(isolated_state, monkeypatch):
    routes = []
    _stub_single_entry_feed(monkeypatch, "entry-save-fail")
    monkeypatch.setattr(
        custom_poller, "classify_paper",
        lambda paper, backend="consensus": Verdict(
            decision="save", confidence="high", reason="on topic",
        ),
    )

    def fail_route(meta, doi, verdict, art_url, dry_run):
        routes.append(doi)
        return "save_failed"

    monkeypatch.setattr(custom_poller, "_route", fail_route)
    feed = {"url": "https://example.test/feed"}
    custom_poller.poll_one_feed(feed, {}, dry_run=False)
    custom_poller.poll_one_feed(feed, {}, dry_run=False)
    assert routes == [DOI, DOI]


def test_poller_route_exception_not_marked_duplicate(isolated_state, monkeypatch):
    routes = []
    _stub_single_entry_feed(monkeypatch, "entry-route-exc")
    monkeypatch.setattr(
        custom_poller, "classify_paper",
        lambda paper, backend="consensus": Verdict(
            decision="save", confidence="high", reason="on topic",
        ),
    )

    def boom_route(meta, doi, verdict, art_url, dry_run):
        routes.append(doi)
        raise RuntimeError("worker exploded")

    monkeypatch.setattr(custom_poller, "_route", boom_route)
    feed = {"url": "https://example.test/feed"}
    custom_poller.poll_one_feed(feed, {}, dry_run=False)
    custom_poller.poll_one_feed(feed, {}, dry_run=False)
    assert routes == [DOI, DOI]


def test_keyed_locks_bucket_count_bounded(tmp_path):
    lock_dir = tmp_path / "locks"
    buckets = 64
    locks = KeyedLocks(lock_dir=str(lock_dir), prefix="doi", buckets=buckets)
    for index in range(5000):
        with locks.locked(f"10.1/{index}"):
            pass
    assert len(locks._local) <= buckets
    files = list(lock_dir.glob("*.lock"))
    assert len(files) <= buckets
    assert files, "bucket lockfiles must persist"
    inode = files[0].stat().st_ino
    with locks.locked("10.1/0"):
        pass
    assert files[0].is_file()
    assert files[0].stat().st_ino == inode


def test_digest_sent_marker_atomic_replace(monkeypatch, tmp_path):
    pending = tmp_path / "digest_events.jsonl"
    monkeypatch.setattr(digest_state, "DIGEST_PATH", pending)
    pending.write_text("event\n")
    results, errors = fire_twice(lambda: digest_state.mark_sent("abc123"))
    _assert_no_thread_crash(errors)
    assert digest_state.sent_fingerprint() == "abc123"
    leftovers = list(tmp_path.glob(".*.tmp"))
    assert leftovers == []
