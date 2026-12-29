"""Same-millisecond duplicate-fire stress tests.

Simulates double-clicks, client retries, and overlapping launchd/cron ticks
against every HTTP mutation and every scheduled write job. External services
(IMAP, SMTP, paid LLMs, real glean, live state files) are mocked or pointed
at throwaway temp directories.
"""
from __future__ import annotations

import json
import threading
import time
import types
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from subprocess import CompletedProcess

import pytest

import archive_worker
import author_proposals
import custom_poller
import decisions
import digest
import digest_state
import frontend
import inbox_watcher
import io_lock
import pdf_backlog
import pdf_backlog_server
import retry_queue
import review_queue
import routing
import worker
from mail_imap import ImapMessage
from relevance_filter import PaperMeta, Verdict
from resolver import Paper


DOI = "10.1/STRESS"
CITEKEY = "Stress2026Paper"
AUTHOR = "Ada Lovelace"

REVIEW_ENTRY = f"""
## Stress Paper

- **DOI**: `{DOI}` — <https://doi.org/{DOI}>
- **Authors**: {AUTHOR}
- **Journal**: Journal of Tests
- **Verdict**: maybe (medium) — 2026-05-17 12:00 UTC
- **Reasoning**: Worth a look.

To accept: `paper-intake add "{DOI}"`
"""

INTERESTS_STUB = """# context

### Other researchers I follow

- Existing Person

## Next section
"""


def fire_twice(fn):
    """Run ``fn`` on two threads after a shared barrier (same-millisecond start)."""
    barrier = threading.Barrier(2, timeout=5)
    results = [None, None]
    errors = [None, None]

    def run(index):
        barrier.wait()
        try:
            results[index] = fn()
        except BaseException as exc:  # noqa: BLE001 — tests must capture crashes
            errors[index] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive(), "duplicate-fire thread hung"
    return results, errors


def _assert_no_thread_crash(errors):
    crashes = [err for err in errors if err is not None]
    assert crashes == [], f"duplicate-fire crashed: {crashes!r}"


@contextmanager
def serve(server_cls, handler_cls):
    httpd = server_cls(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()


def _post(port, path, *, data=b"", content_type="", headers=None, timeout=15):
    req_headers = {}
    if content_type:
        req_headers["Content-Type"] = content_type
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        method="POST",
    )
    for key, value in req_headers.items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {"raw": raw}
        return exc.code, body


def _post_form(port, path, fields, headers=None):
    return _post(
        port,
        path,
        data=urllib.parse.urlencode(fields).encode("utf-8"),
        content_type="application/x-www-form-urlencoded",
        headers=headers,
    )


def _multipart(filename, pdf_bytes, citekey="", boundary="----stressboundary"):
    parts = []
    if citekey:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="citekey"\r\n\r\n'
            f"{citekey}\r\n".encode("utf-8")
        )
    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; '
            f'filename="{filename}"\r\n'
            f"Content-Type: application/pdf\r\n\r\n"
        ).encode("utf-8")
        + pdf_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), boundary


def _decision_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


@pytest.fixture
def isolated_state(tmp_path, monkeypatch):
    """Point every durable write at a throwaway directory and silence live I/O."""
    queue = tmp_path / "review_queue.md"
    decision_log = tmp_path / "decisions.jsonl"
    backlog = tmp_path / "pdf_backlog.json"
    proposals = tmp_path / "author_proposals.json"
    interests = tmp_path / "interests_context.md"
    digest_events = tmp_path / "digest_events.jsonl"
    digest_archive = tmp_path / "digest_archive"
    feed_state = tmp_path / "feed_state.json"
    pending = tmp_path / "pending_verify.json"
    investigate = tmp_path / "pending_verify_investigate.json"
    manual = tmp_path / "pending_verify_manual.json"
    library = tmp_path / "glean-library"
    (library / "records").mkdir(parents=True)
    intake = tmp_path / "intake"
    intake.mkdir()
    unmatched = intake / "unmatched"
    upload = tmp_path / "uploads"
    upload.mkdir()
    interests.write_text(INTERESTS_STUB)
    decision_log.write_text("")
    digest_events.write_text("")
    backlog.write_text("{}")
    queue.write_text("")
    proposals.write_text(json.dumps({"dismissed": []}))
    feed_state.write_text("{}")
    pending.write_text("{}")
    investigate.write_text("{}")
    manual.write_text("{}")

    monkeypatch.setattr(review_queue, "QUEUE_PATH", queue)
    monkeypatch.setattr(routing, "REVIEW_QUEUE_PATH", str(queue))
    monkeypatch.setattr(decisions, "DECISIONS_PATH", str(decision_log))
    monkeypatch.setattr(pdf_backlog, "BACKLOG_PATH", backlog)
    monkeypatch.setattr(pdf_backlog, "GLEAN_INDEX", tmp_path / "missing-index.sqlite")
    monkeypatch.setattr(pdf_backlog, "GLEAN_LIBRARY", library)
    monkeypatch.setattr(pdf_backlog_server, "GLEAN_LIBRARY", library)
    monkeypatch.setattr(pdf_backlog_server, "UPLOAD_DIR", upload)
    monkeypatch.setattr(author_proposals, "PROPOSALS_PATH", proposals)
    monkeypatch.setattr(author_proposals, "INTERESTS_CONTEXT_PATH", interests)
    monkeypatch.setattr(author_proposals, "DECISIONS_PATH", decision_log)
    monkeypatch.setattr(digest_state, "DIGEST_PATH", digest_events)
    monkeypatch.setattr(digest_state, "ARCHIVE_DIR", digest_archive)
    monkeypatch.setattr(custom_poller, "STATE_PATH", str(feed_state))
    monkeypatch.setattr(custom_poller, "LOCK_PATH", str(tmp_path / "poller.lock"))
    monkeypatch.setattr(custom_poller, "LOG_PATH", str(tmp_path / "poller.log"))
    monkeypatch.setattr(worker, "LOG_PATH", str(tmp_path / "worker.log"))
    monkeypatch.setattr(worker, "LOCK_PATH", str(tmp_path / "worker.lock"))
    monkeypatch.setattr(retry_queue, "QUEUE_PATH", str(pending))
    monkeypatch.setattr(retry_queue, "INVESTIGATE_PATH", str(investigate))
    monkeypatch.setattr(retry_queue, "MANUAL_PATH", str(manual))
    monkeypatch.setattr(frontend, "INTAKE_DIR", intake)
    monkeypatch.setattr(frontend, "LOG_PATH", tmp_path / "frontend.log")
    monkeypatch.setattr(inbox_watcher, "INTAKE_DIR", intake)
    monkeypatch.setattr(inbox_watcher, "UNMATCHED_DIR", unmatched)
    monkeypatch.setattr(inbox_watcher, "LOG_PATH", tmp_path / "inbox.log")
    monkeypatch.setattr(io_lock, "LOCK_DIR", tmp_path / "locks")

    pdf_backlog_server._OPERATION_GATE.clear()
    pdf_backlog_server._ATTACH_ONCE.clear()
    frontend._OPERATION_GATE.clear()
    custom_poller._DOI_ONCE.clear()
    archive_worker._ENTRY_ONCE.clear()
    monkeypatch.setattr(pdf_backlog_server, "_sse_broadcast", lambda *_: None)
    monkeypatch.setattr(pdf_backlog, "maybe_route_to_archive", lambda *_, **__: None)

    return types.SimpleNamespace(
        tmp=tmp_path,
        queue=queue,
        decisions=decision_log,
        backlog=backlog,
        proposals=proposals,
        interests=interests,
        digest=digest_events,
        digest_archive=digest_archive,
        library=library,
        intake=intake,
        upload=upload,
        pending=pending,
        feed_state=feed_state,
    )


# ---------- HTTP mutations (pdf_backlog_server :8765) ----------


def test_review_add_duplicate_post_calls_worker_once(isolated_state, monkeypatch):
    isolated_state.queue.write_text(REVIEW_ENTRY)
    calls = []

    def fake_run(*args, **kwargs):
        time.sleep(0.05)
        calls.append(args[0])
        return CompletedProcess(args=args[0], returncode=0, stdout="added", stderr="")

    monkeypatch.setattr(pdf_backlog_server.subprocess, "run", fake_run)

    with serve(pdf_backlog_server.ThreadedServer, pdf_backlog_server.Handler) as port:
        results, errors = fire_twice(lambda: _post_form(port, "/api/review/add", {"doi": DOI}))

    _assert_no_thread_crash(errors)
    statuses = [status for status, _ in results]
    bodies = [body for _, body in results]
    assert any(body.get("ok") for body in bodies)
    assert all(status in (200, 409) for status in statuses)
    assert len(calls) == 1, f"worker ran {len(calls)} times under duplicate add"
    assert review_queue.parse() == []
    rows = _decision_rows(isolated_state.decisions)
    assert len(rows) == 1
    assert rows[0]["user"] == "save"
    assert rows[0]["doi"] == DOI


def test_review_add_same_operation_id_replays_without_second_worker(
    isolated_state, monkeypatch
):
    isolated_state.queue.write_text(REVIEW_ENTRY)
    calls = []

    def fake_run(*args, **kwargs):
        time.sleep(0.05)
        calls.append(1)
        return CompletedProcess(args=args[0], returncode=0, stdout="added", stderr="")

    monkeypatch.setattr(pdf_backlog_server.subprocess, "run", fake_run)
    headers = {pdf_backlog_server.OPERATION_ID_HEADER: "op-review-add"}

    with serve(pdf_backlog_server.ThreadedServer, pdf_backlog_server.Handler) as port:
        results, errors = fire_twice(
            lambda: _post_form(port, "/api/review/add", {"doi": DOI}, headers=headers)
        )

    _assert_no_thread_crash(errors)
    bodies = [body for _, body in results]
    assert len(calls) == 1
    assert all(body.get("ok") for body in bodies)
    assert all(body.get("operation_id") == "op-review-add" for body in bodies)


def test_review_skip_duplicate_post_logs_one_decision(isolated_state):
    isolated_state.queue.write_text(REVIEW_ENTRY)

    with serve(pdf_backlog_server.ThreadedServer, pdf_backlog_server.Handler) as port:
        results, errors = fire_twice(
            lambda: _post_form(port, "/api/review/skip", {"doi": DOI})
        )

    _assert_no_thread_crash(errors)
    bodies = [body for _, body in results]
    assert any(body.get("ok") for body in bodies)
    assert review_queue.parse() == []
    rows = _decision_rows(isolated_state.decisions)
    assert len(rows) == 1
    assert rows[0]["user"] == "skip"


def test_author_follow_duplicate_post_appends_one_bullet(isolated_state):
    with serve(pdf_backlog_server.ThreadedServer, pdf_backlog_server.Handler) as port:
        results, errors = fire_twice(
            lambda: _post_form(port, "/api/author/follow", {"author": AUTHOR})
        )

    _assert_no_thread_crash(errors)
    bodies = [body for _, body in results]
    assert any(body.get("ok") for body in bodies)
    text = isolated_state.interests.read_text()
    assert text.count(f"- {AUTHOR}") == 1


def test_author_dismiss_duplicate_post_records_author_once(isolated_state):
    with serve(pdf_backlog_server.ThreadedServer, pdf_backlog_server.Handler) as port:
        results, errors = fire_twice(
            lambda: _post_form(port, "/api/author/dismiss", {"author": AUTHOR})
        )

    _assert_no_thread_crash(errors)
    bodies = [body for _, body in results]
    assert all(body.get("ok") for body in bodies)
    state = json.loads(isolated_state.proposals.read_text())
    dismissed = [author_proposals._normalize(a) for a in state.get("dismissed", [])]
    assert dismissed.count(author_proposals._normalize(AUTHOR)) == 1


def test_library_delete_duplicate_post_deletes_and_logs_once(isolated_state, monkeypatch):
    record = isolated_state.library / "records" / f"{CITEKEY}.yaml"
    record.write_text(f"citekey: {CITEKEY}\n")
    deletes = []

    def fake_delete(citekey):
        time.sleep(0.05)
        deletes.append(citekey)
        path = isolated_state.library / "records" / f"{citekey}.yaml"
        if path.exists():
            path.unlink()
            return True
        return False

    monkeypatch.setattr(pdf_backlog_server, "glean_delete", fake_delete)
    pdf_backlog.add(DOI, title="Stress Paper", citekey=CITEKEY, tried=[], route_archive=False)

    with serve(pdf_backlog_server.ThreadedServer, pdf_backlog_server.Handler) as port:
        results, errors = fire_twice(
            lambda: _post_form(
                port,
                "/api/library/delete",
                {"citekey": CITEKEY, "doi": DOI, "title": "Stress Paper"},
            )
        )

    _assert_no_thread_crash(errors)
    bodies = [body for _, body in results]
    assert all(body.get("ok") for body in bodies)
    assert len(deletes) == 1, f"glean rm ran {len(deletes)} times"
    assert not record.exists()
    assert json.loads(isolated_state.backlog.read_text()) == {}
    rows = _decision_rows(isolated_state.decisions)
    assert len(rows) == 1
    assert rows[0]["source"] == "webui-delete"


def test_archive_attempt_duplicate_post_keeps_one_valid_entry(isolated_state):
    pdf_backlog.add(DOI, title="Stress Paper", citekey=CITEKEY, tried=["publisher"],
                    route_archive=False)
    payload = json.dumps({
        "doi": DOI,
        "citekey": CITEKEY,
        "ok": False,
        "tried_labels": ["scihub"],
        "error": "404",
    }).encode("utf-8")

    with serve(pdf_backlog_server.ThreadedServer, pdf_backlog_server.Handler) as port:
        results, errors = fire_twice(
            lambda: _post(
                port,
                "/api/archive-attempt",
                data=payload,
                content_type="application/json",
            )
        )

    _assert_no_thread_crash(errors)
    bodies = [body for _, body in results]
    assert all(body.get("ok") for body in bodies)
    data = json.loads(isolated_state.backlog.read_text())
    assert list(data) == [DOI.lower()]
    entry = data[DOI.lower()]
    assert entry["archive_state"] == "failed"
    assert entry["archive_tried"] == ["scihub"]


def test_backend_attach_duplicate_post_attaches_once(isolated_state, monkeypatch):
    pdf_backlog.add(DOI, title="Stress Paper", citekey=CITEKEY, tried=[], route_archive=False)
    attaches = []

    def fake_attach(citekey, path):
        time.sleep(0.05)
        attaches.append((citekey, str(path)))
        return True, "ok"

    monkeypatch.setattr(pdf_backlog_server, "_glean_attach", fake_attach)
    monkeypatch.setattr(pdf_backlog_server, "_extract_doi", lambda *_: DOI)
    pdf_bytes = b"%PDF-1.4 stress\n%%EOF\n"
    body, boundary = _multipart("paper.pdf", pdf_bytes, citekey=CITEKEY)

    with serve(pdf_backlog_server.ThreadedServer, pdf_backlog_server.Handler) as port:
        results, errors = fire_twice(
            lambda: _post(
                port,
                "/attach",
                data=body,
                content_type=f"multipart/form-data; boundary={boundary}",
            )
        )

    _assert_no_thread_crash(errors)
    bodies = [body for _, body in results]
    assert any(body.get("ok") for body in bodies)
    assert len(attaches) == 1, f"glean attach ran {len(attaches)} times"
    assert json.loads(isolated_state.backlog.read_text()) == {}


# ---------- HTTP mutations (frontend.py :8765) ----------


def test_frontend_attach_duplicate_post_writes_one_pdf(isolated_state):
    pdf_bytes = b"%PDF-1.4 frontend\n%%EOF\n"
    body, boundary = _multipart("drop.pdf", pdf_bytes, citekey=CITEKEY)

    with serve(frontend.ThreadedServer, frontend.Handler) as port:
        results, errors = fire_twice(
            lambda: _post(
                port,
                "/attach",
                data=body,
                content_type=f"multipart/form-data; boundary={boundary}",
            )
        )

    _assert_no_thread_crash(errors)
    bodies = [body for _, body in results]
    assert any(body.get("ok") for body in bodies)
    pdfs = sorted(p for p in isolated_state.intake.iterdir() if p.suffix.lower() == ".pdf")
    assert len(pdfs) == 1, f"duplicate upload left {len(pdfs)} PDFs: {pdfs}"
    assert pdfs[0].read_bytes().startswith(b"%PDF-")
    sidecars = list(isolated_state.intake.glob("*.citekey"))
    assert len(sidecars) == 1
    assert sidecars[0].read_text() == CITEKEY


def test_frontend_review_proxy_forwards_duplicate_operation_id(
    isolated_state, monkeypatch
):
    seen = []
    real_urlopen = urllib.request.urlopen

    class FakeResponse:
        def __init__(self, payload):
            self.status = 200
            self._payload = payload

        def read(self):
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if "127.0.0.1" in url or "localhost" in url:
            return real_urlopen(req, timeout=timeout)
        time.sleep(0.05)
        forwarded = None
        want = frontend.OPERATION_ID_HEADER.lower()
        for key, value in req.header_items():
            if key.lower() == want:
                forwarded = value
                break
        seen.append(forwarded)
        payload = json.dumps({"ok": True, "doi": DOI, "review_status": "removed"}).encode()
        return FakeResponse(payload)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(frontend.urllib.request, "urlopen", fake_urlopen)
    headers = {frontend.OPERATION_ID_HEADER: "op-proxy"}

    with serve(frontend.ThreadedServer, frontend.Handler) as port:
        results, errors = fire_twice(
            lambda: _post_form(
                port,
                "/api/review/skip",
                {"doi": DOI},
                headers=headers,
            )
        )

    _assert_no_thread_crash(errors)
    # The frontend should not fan the same operation-id out twice.
    assert seen == ["op-proxy"]
    bodies = [body for _, body in results]
    assert all(body.get("ok") for body in bodies)


# ---------- Scheduled / polling jobs ----------


def test_rss_tick_overlapping_cron_runs_once(isolated_state, monkeypatch):
    polls = []

    def fake_poll(feed, state, dry_run=False, backend="consensus"):
        time.sleep(0.1)
        polls.append(feed["url"])
        return {
            "status": "ok", "new": 1, "save": 0, "maybe": 1, "skip": 0,
            "304": 0, "no_doi": 0, "duplicate": 0, "error": 0, "cadence": 300,
        }

    monkeypatch.setattr(custom_poller, "load_feeds", lambda: [{"url": "https://example.test/feed"}])
    monkeypatch.setattr(custom_poller, "load_state", lambda: {})
    monkeypatch.setattr(custom_poller, "save_state", lambda state: None)
    monkeypatch.setattr(custom_poller, "poll_one_feed", fake_poll)
    monkeypatch.setattr(custom_poller, "_scan_scholar_alerts_imap", lambda dry_run: None)

    results, errors = fire_twice(
        lambda: custom_poller.run_tick(dry_run=False, force=True, scan_mail=False)
    )
    _assert_no_thread_crash(errors)
    assert len(polls) == 1, f"overlapping ticks polled {len(polls)} times"


def test_rss_poll_duplicate_classifies_and_queues_once(isolated_state, monkeypatch):
    classifies = []

    monkeypatch.setattr(
        custom_poller,
        "_conditional_get",
        lambda url, fs: (200, b"<feed />", {}),
    )

    def fake_parse(_body):
        return types.SimpleNamespace(entries=[{
            "id": "entry-1",
            "link": "https://example.test/paper",
            "title": "Stress Paper",
        }])

    monkeypatch.setitem(
        __import__("sys").modules,
        "feedparser",
        types.SimpleNamespace(parse=fake_parse),
    )

    meta = PaperMeta(
        title="Stress Paper",
        authors=AUTHOR,
        journal="Journal of Tests",
        doi=DOI,
    )
    monkeypatch.setattr(
        custom_poller, "entry_to_paper_meta", lambda entry, feed: (meta, DOI)
    )
    monkeypatch.setattr(custom_poller, "blacklisted_work_type_reason", lambda *_: None)

    def classify(paper, backend="consensus"):
        time.sleep(0.05)
        classifies.append(paper.doi)
        return Verdict(decision="maybe", confidence="high", reason="on topic")

    monkeypatch.setattr(custom_poller, "classify_paper", classify)

    feed = {"url": "https://example.test/feed"}

    def poll():
        # Overlapping fires each start from empty per-feed state, as two
        # launchd ticks would if the process lock failed.
        return custom_poller.poll_one_feed(feed, {}, dry_run=False)

    results, errors = fire_twice(poll)
    _assert_no_thread_crash(errors)
    assert len(classifies) == 1, f"LLM classify ran {len(classifies)} times"
    assert isolated_state.queue.read_text().count(f"`{DOI}`") == 1
    events = [
        json.loads(line)
        for line in isolated_state.digest.read_text().splitlines()
        if line.strip()
    ]
    assert len(events) == 1


def test_scholar_scan_duplicate_processes_and_trashes_once(isolated_state, monkeypatch):
    message = ImapMessage(
        uid=b"42",
        source_folder="INBOX",
        message_id="mid-stress",
        subject="Ada Lovelace - new articles",
        source="From: scholaralerts-noreply@google.com\n\n",
    )
    processed = []
    trashed = []

    monkeypatch.setattr(worker, "PdfFetcher", lambda: types.SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(worker.retry_queue, "migrate_legacy_gaveup", lambda: 0)
    monkeypatch.setattr(worker, "_process_retry_queue", lambda *a, **k: [])
    monkeypatch.setattr(worker, "_process_investigate_queue", lambda *a, **k: [])
    monkeypatch.setattr(worker, "_emit_digest_events", lambda *_: None)
    monkeypatch.setattr(worker, "_maybe_regen_inventory", lambda *_: None)
    monkeypatch.setattr(worker, "_report", lambda *_: None)

    def fake_process(eml_path, added, dry_run, fetcher, message_id=None):
        time.sleep(0.05)
        processed.append(message_id)
        return worker.EmailOutcome(
            message_id=message_id, eml_path=eml_path, subject=message.subject
        )

    monkeypatch.setattr(worker, "process_eml", fake_process)

    import mail_imap

    monkeypatch.setattr(mail_imap, "fetch_unread_scholar_alerts", lambda: [message])
    monkeypatch.setattr(
        mail_imap,
        "move_messages_to_trash",
        lambda messages: trashed.extend(messages) or len(messages),
    )

    results, errors = fire_twice(lambda: worker.run_scan(False))
    _assert_no_thread_crash(errors)
    assert processed == ["mid-stress"], f"email processed {processed!r}"
    assert [m.message_id for m in trashed] == ["mid-stress"]


def test_glean_record_creation_duplicate_add_once(isolated_state, monkeypatch):
    adds = []
    found = {}

    monkeypatch.setattr(worker, "crossref_metadata", lambda doi: {
        "type": "journal-article",
        "title": "Stress Paper",
        "authors": AUTHOR,
        "journal": "Journal of Tests",
    })
    monkeypatch.setattr(worker, "log", lambda *_, **__: None)
    monkeypatch.setattr(worker, "glean_find_by_title_and_doi", lambda title, doi: found.get(doi.lower()))
    monkeypatch.setattr(worker, "glean_get_pages", lambda *_: "")
    monkeypatch.setattr(worker, "glean_clear_fields", lambda *_, **__: True)
    monkeypatch.setattr(worker, "_glean_main_attachment_path", lambda *_: None)
    monkeypatch.setattr(worker, "_check_supersession", lambda *_, **__: None)
    monkeypatch.setattr(worker.pdf_backlog, "tried_for", lambda **__: [])

    def fake_add(doi, title=""):
        time.sleep(0.05)
        adds.append(doi)
        found[doi.lower()] = CITEKEY
        return CITEKEY, True

    monkeypatch.setattr(worker, "glean_quick_add", fake_add)
    paper = Paper(
        title="Stress Paper",
        authors_line=AUTHOR,
        publisher_url=f"https://doi.org/{DOI}",
    )

    def run():
        return worker._process_verified_paper(
            paper, DOI, "test", set(), False, None
        )

    results, errors = fire_twice(run)
    _assert_no_thread_crash(errors)
    assert len(adds) == 1, f"glean add ran {len(adds)} times"
    statuses = sorted(outcome.status for outcome in results)
    assert statuses == ["added", "duplicate"] or statuses == ["duplicate", "added"]


def test_inbox_watcher_duplicate_process_attaches_once(isolated_state, monkeypatch):
    pdf_path = isolated_state.intake / "drop.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 inbox\n%%EOF\n")
    pdf_backlog.add(DOI, title="Stress Paper", citekey=CITEKEY, tried=[], route_archive=False)
    attaches = []

    monkeypatch.setattr(inbox_watcher, "wait_settled", lambda path: True)
    monkeypatch.setattr(inbox_watcher, "extract_doi", lambda path: DOI)

    def fake_attach(citekey, path):
        time.sleep(0.05)
        attaches.append(citekey)
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return True, "ok"

    monkeypatch.setattr(inbox_watcher, "glean_attach", fake_attach)

    results, errors = fire_twice(lambda: inbox_watcher.process_pdf(pdf_path))
    _assert_no_thread_crash(errors)
    assert len(attaches) == 1, f"inbox attach ran {len(attaches)} times"
    assert json.loads(isolated_state.backlog.read_text()) == {}


def test_digest_job_duplicate_send_and_rotate_once(isolated_state, monkeypatch):
    digest_state.append(kind="scholar", status="added", title="Stress Paper", doi=DOI)
    sends = []
    monkeypatch.setattr(digest, "_send", lambda *args: sends.append(args) or time.sleep(0.05))
    monkeypatch.setattr(digest.pdf_backlog, "reconcile", lambda: None)
    monkeypatch.setattr(digest.pdf_backlog, "count", lambda: 0)

    results, errors = fire_twice(lambda: digest.main([]))
    _assert_no_thread_crash(errors)
    assert len(sends) == 1, f"digest emailed {len(sends)} times"
    assert not isolated_state.digest.exists()
    archived = list(isolated_state.digest_archive.glob("*.jsonl"))
    assert len(archived) == 1
    assert "Stress Paper" in archived[0].read_text()


def test_retry_queue_duplicate_reschedule_increments_once(isolated_state):
    retry_queue.enqueue(
        message_id="mid-stress",
        doi=DOI,
        method="url",
        title="Stress Paper",
        authors_line=AUTHOR,
        publisher_url=f"https://doi.org/{DOI}",
        alert_author=AUTHOR,
        subject="alert",
        reason="404",
    )
    orig_load = retry_queue._load

    def slow_load(path):
        data = orig_load(path)
        time.sleep(0.05)
        return data

    retry_queue._load = slow_load
    try:
        results, errors = fire_twice(
            lambda: retry_queue.reschedule_failure("mid-stress", DOI, "still 404")
        )
    finally:
        retry_queue._load = orig_load

    _assert_no_thread_crash(errors)
    entries = retry_queue.all_entries()
    assert len(entries) == 1
    assert entries[0].retry_count >= 1
    json.loads(isolated_state.pending.read_text())


def test_pdf_backlog_duplicate_add_keeps_one_entry(isolated_state):
    orig_load = pdf_backlog._load

    def slow_load():
        data = orig_load()
        time.sleep(0.05)
        return data

    pdf_backlog._load = slow_load
    try:
        results, errors = fire_twice(
            lambda: pdf_backlog.add(
                DOI, title="Stress Paper", citekey=CITEKEY, tried=["unpaywall"],
                route_archive=False,
            )
        )
    finally:
        pdf_backlog._load = orig_load

    _assert_no_thread_crash(errors)
    data = json.loads(isolated_state.backlog.read_text())
    assert list(data) == [DOI.lower()]
    assert data[DOI.lower()]["tried"] == ["unpaywall"]


def test_decisions_log_duplicate_append_writes_one_row(isolated_state):
    # Direct concurrent append of the same decision.
    results, errors = fire_twice(
        lambda: decisions.log_decision(
            DOI, "skip", title="Stress Paper", source="webui-skip", authors=AUTHOR
        )
    )
    _assert_no_thread_crash(errors)
    rows = _decision_rows(isolated_state.decisions)
    assert len(rows) == 1


def test_route_maybe_duplicate_appends_one_queue_entry(isolated_state):
    meta = PaperMeta(
        title="Stress Paper",
        authors=AUTHOR,
        journal="Journal of Tests",
        doi=DOI,
    )
    verdict = Verdict(decision="maybe", confidence="high", reason="on topic")
    # Two overlapping queue writes of the same DOI.
    results, errors = fire_twice(
        lambda: routing.route_maybe(meta, verdict, f"https://doi.org/{DOI}")
    )
    _assert_no_thread_crash(errors)
    queued = [entry["doi"] for entry in review_queue.parse()]
    assert queued == [DOI]
    assert isolated_state.queue.read_text().count(f"`{DOI}`") == 1


def test_archive_worker_duplicate_process_fetches_once(isolated_state, monkeypatch):
    fetches = []
    reports = []

    monkeypatch.setattr(archive_worker, "_assert_mini_host", lambda: None)
    monkeypatch.setattr(
        archive_worker.archive_mirrors,
        "resolve_mirrors",
        lambda: types.SimpleNamespace(scihub=[], libgen=[], annas=[], source="test"),
    )
    monkeypatch.setattr(archive_worker.archive_fetch, "close_browser", lambda: None)

    def fake_fetch(**kwargs):
        time.sleep(0.05)
        fetches.append(kwargs["doi"])
        return types.SimpleNamespace(
            ok=True, pdf_bytes=b"%PDF-1.4\n", tried=["scihub"],
            reason="", label="scihub",
        )

    monkeypatch.setattr(archive_worker.archive_fetch, "fetch_archive_pdf", fake_fetch)
    monkeypatch.setattr(
        archive_worker.archive_fetch,
        "write_temp_pdf",
        lambda pdf_bytes, prefix="x": str(isolated_state.tmp / "archive.pdf"),
    )
    (isolated_state.tmp / "archive.pdf").write_bytes(b"%PDF-1.4\n")
    monkeypatch.setattr(archive_worker, "attach_pdf", lambda citekey, path: (True, "ok"))
    monkeypatch.setattr(
        archive_worker,
        "report_attempt",
        lambda **kwargs: reports.append(kwargs),
    )

    entry = {"doi": DOI, "citekey": CITEKEY, "title": "Stress Paper", "year": 2020, "form": "article"}
    results, errors = fire_twice(lambda: archive_worker.process_entry(entry))
    _assert_no_thread_crash(errors)
    assert len(fetches) == 1, f"archive fetch ran {len(fetches)} times"
    assert sum(1 for item in reports if item.get("ok")) == 1
