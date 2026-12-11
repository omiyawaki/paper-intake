import json
import gzip
import sqlite3
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import pdf_backlog
import pdf_backlog_server


def _create_index(path):
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE records (
              citekey TEXT PRIMARY KEY,
              doi TEXT,
              title TEXT,
              added_at TEXT
            );
            CREATE TABLE tags (
              citekey TEXT,
              tag TEXT
            );
            CREATE TABLE attachments (
              citekey TEXT,
              kind TEXT,
              path TEXT
            );
            """
        )


def test_add_accepts_citekey_when_doi_is_missing(monkeypatch, tmp_path):
    backlog = tmp_path / "pdf_backlog.json"
    monkeypatch.setattr(pdf_backlog, "BACKLOG_PATH", backlog)
    monkeypatch.setattr(pdf_backlog, "GLEAN_INDEX", tmp_path / "missing-index.sqlite")

    pdf_backlog.add(
        "",
        title="Smithsonian Meteorological Tables",
        citekey="List1949Smithsonian",
        tried=[],
    )

    entries = pdf_backlog.list_entries()
    assert len(entries) == 1
    assert entries[0]["doi"] == ""
    assert entries[0]["citekey"] == "List1949Smithsonian"
    assert entries[0]["title"] == "Smithsonian Meteorological Tables"
    assert pdf_backlog.remove("List1949Smithsonian") is True
    assert pdf_backlog.count() == 0


def test_tried_for_returns_recorded_candidates(monkeypatch, tmp_path):
    backlog = tmp_path / "pdf_backlog.json"
    monkeypatch.setattr(pdf_backlog, "BACKLOG_PATH", backlog)
    monkeypatch.setattr(pdf_backlog, "GLEAN_INDEX", tmp_path / "missing-index.sqlite")

    # No entry yet.
    assert pdf_backlog.tried_for(doi="10.1000/fresh") == []

    # DOI-keyed entry (what `glean add` writes); lookup is case-insensitive.
    pdf_backlog.add(
        "10.1000/fresh", title="Fresh", citekey="Fresh2026",
        tried=["doi.org-meta", "unpaywall"],
    )
    assert pdf_backlog.tried_for(doi="10.1000/FRESH") == ["doi.org-meta", "unpaywall"]
    # The entry is DOI-keyed, so a citekey lookup for it finds nothing.
    assert pdf_backlog.tried_for(citekey="Fresh2026") == []

    # citekey-keyed entry (DOI missing) is found via the citekey fallback.
    pdf_backlog.add("", title="NoDoi", citekey="NoDoi2026", tried=["publisher"])
    assert pdf_backlog.tried_for(citekey="NODOI2026") == ["publisher"]


def test_reconcile_removes_citekey_entries_with_attachments(monkeypatch, tmp_path):
    backlog = tmp_path / "pdf_backlog.json"
    index = tmp_path / "index.sqlite"
    library = tmp_path / "glean"
    attachment = library / "attachments" / "list.pdf"
    attachment.parent.mkdir(parents=True)
    attachment.write_bytes(b"%PDF-1.4\n")
    monkeypatch.setattr(pdf_backlog, "BACKLOG_PATH", backlog)
    monkeypatch.setattr(pdf_backlog, "GLEAN_INDEX", index)
    monkeypatch.setattr(pdf_backlog, "GLEAN_LIBRARY", library)

    _create_index(index)
    with sqlite3.connect(index) as conn:
        conn.execute(
            "INSERT INTO records (citekey, doi, title, added_at) VALUES (?, ?, ?, ?)",
            ("List1949Smithsonian", None, "Tables", "2026-05-01"),
        )
        conn.execute(
            "INSERT INTO attachments (citekey, kind, path) VALUES (?, ?, ?)",
            ("List1949Smithsonian", "main", "attachments/list.pdf"),
        )

    pdf_backlog.add("", title="Tables", citekey="List1949Smithsonian")

    assert pdf_backlog.reconcile() == 1
    assert pdf_backlog.count() == 0


def test_list_entries_includes_records_without_readable_pdfs(monkeypatch, tmp_path):
    backlog = tmp_path / "pdf_backlog.json"
    index = tmp_path / "index.sqlite"
    library = tmp_path / "glean"
    existing = library / "attachments" / "existing.pdf"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"%PDF-1.4\n")
    monkeypatch.setattr(pdf_backlog, "BACKLOG_PATH", backlog)
    monkeypatch.setattr(pdf_backlog, "GLEAN_INDEX", index)
    monkeypatch.setattr(pdf_backlog, "GLEAN_LIBRARY", library)

    _create_index(index)
    with sqlite3.connect(index) as conn:
        conn.executemany(
            "INSERT INTO records (citekey, doi, title, added_at) VALUES (?, ?, ?, ?)",
            [
                ("NoAttachment2026", "10.1000/no", "No attachment", "2026-05-01"),
                ("BrokenAttachment2026", "10.1000/broken", "Broken attachment", "2026-05-02"),
                ("HasAttachment2026", "10.1000/has", "Has attachment", "2026-05-03"),
            ],
        )
        conn.executemany(
            "INSERT INTO tags (citekey, tag) VALUES (?, ?)",
            [
                ("NoAttachment2026", "p011"),
                ("BrokenAttachment2026", "p011"),
                ("HasAttachment2026", "p011"),
            ],
        )
        conn.executemany(
            "INSERT INTO attachments (citekey, kind, path) VALUES (?, ?, ?)",
            [
                ("BrokenAttachment2026", "main", "attachments/missing.pdf"),
                ("HasAttachment2026", "main", "attachments/existing.pdf"),
            ],
        )

    entries = pdf_backlog.list_entries(tag="p011")

    assert [entry["citekey"] for entry in entries] == [
        "NoAttachment2026",
        "BrokenAttachment2026",
    ]
    assert entries[0]["state"] == "missing_pdf"
    assert entries[0]["source"] == "glean"
    assert entries[1]["state"] == "attachment_file_missing"
    assert entries[1]["missing_attachment_paths"] == ["attachments/missing.pdf"]
    assert pdf_backlog.count(tag="p011") == 2


def test_list_entries_merges_failed_attempts_with_missing_records(monkeypatch, tmp_path):
    backlog = tmp_path / "pdf_backlog.json"
    index = tmp_path / "index.sqlite"
    library = tmp_path / "glean"
    monkeypatch.setattr(pdf_backlog, "BACKLOG_PATH", backlog)
    monkeypatch.setattr(pdf_backlog, "GLEAN_INDEX", index)
    monkeypatch.setattr(pdf_backlog, "GLEAN_LIBRARY", library)

    _create_index(index)
    with sqlite3.connect(index) as conn:
        conn.execute(
            "INSERT INTO records (citekey, doi, title, added_at) VALUES (?, ?, ?, ?)",
            ("FailedFetch2026", "10.1000/fail", "Failed fetch", "2026-05-01"),
        )

    pdf_backlog.add(
        "10.1000/fail",
        title="Failed fetch",
        citekey="FailedFetch2026",
        tried=["publisher"],
    )

    entries = pdf_backlog.list_entries()

    assert len(entries) == 1
    assert entries[0]["citekey"] == "FailedFetch2026"
    assert entries[0]["tried"] == ["publisher"]
    assert entries[0]["state"] == "automated_fetch_failed"
    assert entries[0]["source"] == "paper_intake"


def test_list_entries_tracked_scope_excludes_index_only_records(monkeypatch, tmp_path):
    backlog = tmp_path / "pdf_backlog.json"
    index = tmp_path / "index.sqlite"
    library = tmp_path / "glean"
    monkeypatch.setattr(pdf_backlog, "BACKLOG_PATH", backlog)
    monkeypatch.setattr(pdf_backlog, "GLEAN_INDEX", index)
    monkeypatch.setattr(pdf_backlog, "GLEAN_LIBRARY", library)

    _create_index(index)
    with sqlite3.connect(index) as conn:
        conn.executemany(
            "INSERT INTO records (citekey, doi, title, added_at) VALUES (?, ?, ?, ?)",
            [
                ("IndexOnly2026", "10.1000/index-only", "Index only", "2026-05-01"),
                ("FailedFetch2026", "10.1000/fail", "Failed fetch", "2026-05-02"),
            ],
        )

    pdf_backlog.add(
        "10.1000/fail",
        title="Failed fetch",
        citekey="FailedFetch2026",
        tried=["publisher"],
    )

    entries = pdf_backlog.list_entries(include_index_missing=False)

    assert [entry["citekey"] for entry in entries] == ["FailedFetch2026"]
    assert entries[0]["state"] == "automated_fetch_failed"
    assert entries[0]["source"] == "paper_intake"


def test_list_entries_tag_filter_excludes_other_projects(monkeypatch, tmp_path):
    backlog = tmp_path / "pdf_backlog.json"
    index = tmp_path / "index.sqlite"
    library = tmp_path / "glean"
    monkeypatch.setattr(pdf_backlog, "BACKLOG_PATH", backlog)
    monkeypatch.setattr(pdf_backlog, "GLEAN_INDEX", index)
    monkeypatch.setattr(pdf_backlog, "GLEAN_LIBRARY", library)

    _create_index(index)
    with sqlite3.connect(index) as conn:
        conn.executemany(
            "INSERT INTO records (citekey, doi, title, added_at) VALUES (?, ?, ?, ?)",
            [
                ("ProjectPaper2026", "10.1000/p011", "Project paper", "2026-05-01"),
                ("OtherPaper2026", "10.1000/other", "Other paper", "2026-05-02"),
            ],
        )
        conn.executemany(
            "INSERT INTO tags (citekey, tag) VALUES (?, ?)",
            [
                ("ProjectPaper2026", "p011"),
                ("OtherPaper2026", "p012"),
            ],
        )

    assert [entry["citekey"] for entry in pdf_backlog.list_entries(tag="p011")] == [
        "ProjectPaper2026"
    ]


def test_inaccessible_attachment_root_is_unavailable_not_missing_inventory(
    monkeypatch,
    tmp_path,
):
    index = tmp_path / "index.sqlite"
    library = tmp_path / "glean"
    library.mkdir()
    monkeypatch.setattr(pdf_backlog, "GLEAN_INDEX", index)
    monkeypatch.setattr(pdf_backlog, "GLEAN_LIBRARY", library)
    monkeypatch.setattr(
        pdf_backlog,
        "library_access_status",
        lambda: (False, "Operation not permitted"),
    )
    _create_index(index)
    with sqlite3.connect(index) as conn:
        conn.execute(
            "INSERT INTO records (citekey, doi, title, added_at) VALUES (?, ?, ?, ?)",
            ("Protected2026", "10.1000/protected", "Protected", "2026-05-01"),
        )
        conn.execute(
            "INSERT INTO attachments (citekey, kind, path) VALUES (?, ?, ?)",
            ("Protected2026", "main", "attachments/protected.pdf"),
        )

    with pytest.raises(pdf_backlog.LibraryUnavailableError):
        pdf_backlog.list_entries()


def test_library_access_status_does_not_hide_attachment_stat_permission_error(
    monkeypatch,
    tmp_path,
):
    library = tmp_path / "glean"
    library.mkdir()
    attachments = library / "attachments"
    monkeypatch.setattr(pdf_backlog, "GLEAN_LIBRARY", library)
    real_stat = Path.stat

    def protected_stat(path, *args, **kwargs):
        if path == attachments:
            raise PermissionError(1, "Operation not permitted", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", protected_stat)

    accessible, detail = pdf_backlog.library_access_status()

    assert accessible is False
    assert "Operation not permitted" in detail


def test_backlog_snapshot_prebuilds_gzip_and_supports_etag():
    body = {
        "count": 1,
        "entries": [{"citekey": "One2026", "title": "x" * 1024}],
        "scope": "global",
        "tag": "",
    }
    cache = pdf_backlog_server.BacklogSnapshotCache(builder=lambda: body)
    assert cache.refresh_now() is True

    status, headers, payload = cache.response(accept_encoding="br, gzip")
    assert status == 200
    assert headers["Content-Encoding"] == "gzip"
    assert json.loads(gzip.decompress(payload)) == body

    status, conditional_headers, payload = cache.response(
        if_none_match=headers["ETag"]
    )
    assert status == 304
    assert conditional_headers["ETag"] == headers["ETag"]
    assert payload == b""


def test_backlog_snapshot_serves_last_complete_body_during_refresh():
    refresh_started = threading.Event()
    release_refresh = threading.Event()
    calls = 0

    def builder():
        nonlocal calls
        calls += 1
        if calls == 1:
            count = 1
        else:
            refresh_started.set()
            assert release_refresh.wait(timeout=2)
            count = 2
        return {"count": count, "entries": [], "scope": "global", "tag": ""}

    cache = pdf_backlog_server.BacklogSnapshotCache(builder=builder)
    assert cache.refresh_now() is True
    cache.request_refresh()
    assert refresh_started.wait(timeout=1)

    start = time.perf_counter()
    status, _, payload = cache.response()
    elapsed = time.perf_counter() - start
    assert status == 200
    assert json.loads(payload)["count"] == 1
    assert elapsed < 0.05

    release_refresh.set()
    deadline = time.time() + 2
    while time.time() < deadline:
        _, _, payload = cache.response()
        if json.loads(payload)["count"] == 2:
            break
        time.sleep(0.01)
    assert json.loads(payload)["count"] == 2


def test_backlog_snapshot_retains_previous_body_after_refresh_failure():
    should_fail = False

    def builder():
        if should_fail:
            raise PermissionError(1, "Operation not permitted")
        return {"count": 3, "entries": [], "scope": "global", "tag": ""}

    cache = pdf_backlog_server.BacklogSnapshotCache(builder=builder)
    assert cache.refresh_now() is True
    _, headers, original = cache.response()
    should_fail = True

    assert cache.refresh_now() is False
    status, stale_headers, stale = cache.response()
    assert status == 200
    assert stale == original
    assert stale_headers["ETag"] == headers["ETag"]


def test_backlog_health_reports_readiness_age_count_and_library_access(monkeypatch):
    now = 100.0
    cache = pdf_backlog_server.BacklogSnapshotCache(
        builder=lambda: {
            "count": 7,
            "entries": [],
            "scope": "global",
            "tag": "",
        },
        clock=lambda: now,
    )
    monkeypatch.setattr(
        pdf_backlog_server.pdf_backlog,
        "library_access_status",
        lambda: (True, ""),
    )
    assert cache.refresh_now() is True
    now = 112.5

    status, body = cache.health()

    assert status == 200
    assert body["ready"] is True
    assert body["library_access"] is True
    assert body["snapshot_age_seconds"] == 12.5
    assert body["count"] == 7

    monkeypatch.setattr(
        pdf_backlog_server.pdf_backlog,
        "library_access_status",
        lambda: (False, "Operation not permitted"),
    )
    status, body = cache.health()
    assert status == 503
    assert body["snapshot_ready"] is True
    assert body["library_access"] is False


def test_api_backlog_count_matches_entry_snapshot(monkeypatch):
    captured_tags = []
    captured_include_index_missing = []
    entries = [
        {"citekey": "One2026", "doi": "10.1000/one", "title": "One"},
        {"citekey": "Two2026", "doi": "10.1000/two", "title": "Two"},
    ]

    def list_entries(*, tag=None, include_index_missing=True):
        captured_tags.append(tag)
        captured_include_index_missing.append(include_index_missing)
        return entries

    def count_should_not_be_called(*_, **__):
        raise AssertionError("api response should count its entry snapshot")

    monkeypatch.setattr(pdf_backlog_server.pdf_backlog, "reconcile", lambda: None)
    monkeypatch.setattr(pdf_backlog_server.pdf_backlog, "list_entries", list_entries)
    monkeypatch.setattr(pdf_backlog_server.pdf_backlog, "count", count_should_not_be_called)

    httpd = pdf_backlog_server.ThreadedServer(
        ("127.0.0.1", 0),
        pdf_backlog_server.Handler,
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        port = httpd.server_address[1]
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/backlog?tag=p011",
            timeout=5,
        ) as response:
            payload = json.load(response)
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert payload["count"] == 2
    assert payload["entries"] == entries
    assert payload["scope"] == "tag"
    assert payload["tag"] == "p011"
    assert captured_tags == ["p011"]
    assert captured_include_index_missing == [True]


def test_api_backlog_tracked_scope_omits_index_inventory(monkeypatch):
    captured_calls = []
    entries = [
        {"citekey": "Failed2026", "doi": "10.1000/fail", "title": "Failed"},
    ]

    def list_entries(*, tag=None, include_index_missing=True):
        captured_calls.append((tag, include_index_missing))
        return entries

    monkeypatch.setattr(pdf_backlog_server.pdf_backlog, "reconcile", lambda: None)
    monkeypatch.setattr(pdf_backlog_server.pdf_backlog, "list_entries", list_entries)

    httpd = pdf_backlog_server.ThreadedServer(
        ("127.0.0.1", 0),
        pdf_backlog_server.Handler,
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        port = httpd.server_address[1]
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/backlog?scope=tracked",
            timeout=5,
        ) as response:
            payload = json.load(response)
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert payload["count"] == 1
    assert payload["entries"] == entries
    assert payload["scope"] == "tracked"
    assert payload["tag"] == ""
    assert captured_calls == [(None, False)]


def test_api_backlog_coalesces_reconcile_during_request_burst(monkeypatch):
    reconcile_calls = 0
    reconcile_lock = threading.Lock()

    def reconcile():
        nonlocal reconcile_calls
        with reconcile_lock:
            reconcile_calls += 1
        time.sleep(0.05)

    monkeypatch.setattr(pdf_backlog_server.pdf_backlog, "reconcile", reconcile)
    monkeypatch.setattr(pdf_backlog_server.pdf_backlog, "list_entries", lambda **_: [])
    monkeypatch.setattr(pdf_backlog_server, "_BACKLOG_RECONCILE_LAST_OK", 0.0, raising=False)
    monkeypatch.setattr(pdf_backlog_server, "_BACKLOG_RECONCILE_RUNNING", False, raising=False)

    httpd = pdf_backlog_server.ThreadedServer(
        ("127.0.0.1", 0),
        pdf_backlog_server.Handler,
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        port = httpd.server_address[1]

        def fetch():
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/backlog?scope=tracked",
                timeout=5,
            ) as response:
                return json.load(response)

        with ThreadPoolExecutor(max_workers=4) as executor:
            payloads = list(executor.map(lambda _: fetch(), range(4)))
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert [payload["count"] for payload in payloads] == [0, 0, 0, 0]
    assert reconcile_calls == 1


def test_api_backlog_returns_without_waiting_for_slow_reconcile(monkeypatch):
    reconcile_started = threading.Event()
    release_reconcile = threading.Event()

    def reconcile():
        reconcile_started.set()
        release_reconcile.wait(timeout=2)

    monkeypatch.setattr(pdf_backlog_server.pdf_backlog, "reconcile", reconcile)
    monkeypatch.setattr(pdf_backlog_server.pdf_backlog, "list_entries", lambda **_: [])
    monkeypatch.setattr(pdf_backlog_server, "_BACKLOG_RECONCILE_LAST_OK", 0.0, raising=False)
    monkeypatch.setattr(pdf_backlog_server, "_BACKLOG_RECONCILE_RUNNING", False, raising=False)

    httpd = pdf_backlog_server.ThreadedServer(
        ("127.0.0.1", 0),
        pdf_backlog_server.Handler,
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        port = httpd.server_address[1]
        start = time.perf_counter()
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/backlog?scope=tracked",
            timeout=5,
        ) as response:
            payload = json.load(response)
        elapsed = time.perf_counter() - start
        release_reconcile.set()
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert payload["count"] == 0
    assert reconcile_started.wait(timeout=1)
    assert elapsed < 0.5


def test_handler_swallows_client_reset_before_request_line(monkeypatch):
    def raise_reset(_handler):
        raise ConnectionResetError("client closed early")

    monkeypatch.setattr(
        pdf_backlog_server.http.server.BaseHTTPRequestHandler,
        "handle",
        raise_reset,
    )
    handler = object.__new__(pdf_backlog_server.Handler)

    pdf_backlog_server.Handler.handle(handler)


def test_log_message_skips_successful_polling_endpoints(capsys):
    handler = object.__new__(pdf_backlog_server.Handler)
    handler.command = "GET"
    handler.client_address = ("127.0.0.1", 12345)

    for path in (
        "/api/backlog?scope=tracked",
        "/api/review-queue",
        "/api/author-proposals",
        "/events",
    ):
        handler.log_message('"GET %s HTTP/1.1" 200 -', path)

    captured = capsys.readouterr()
    assert captured.err == ""


def test_backfill_outcome_reports_subprocess_stderr():
    outcome, detail = pdf_backlog_server._backfill_outcome(
        "BlochJohnson2021Climate",
        1,
        "",
        "sqlite3.OperationalError: database is locked\n",
    )

    assert outcome == "failed"
    assert "rc=1" in detail
    assert "database is locked" in detail


def test_mark_backfill_subprocess_failure_updates_backlog(monkeypatch):
    calls = []
    monkeypatch.setattr(
        pdf_backlog_server.pdf_backlog,
        "add",
        lambda doi, **kwargs: calls.append((doi, kwargs)),
    )
    entry = {
        "doi": "10.1029/2020gl089074",
        "title": "Climate Sensitivity Increases",
        "citekey": "BlochJohnson2021Climate",
    }

    pdf_backlog_server._mark_backfill_subprocess_failure(
        entry,
        "rc=1 sqlite3.OperationalError: database is locked",
    )

    assert calls == [
        (
            "10.1029/2020gl089074",
            {
                "title": "Climate Sensitivity Increases",
                "citekey": "BlochJohnson2021Climate",
                "tried": ["backfill-subprocess"],
            },
        )
    ]


def test_record_backfill_attempt_marks_zero_exit_failures(monkeypatch):
    calls = []
    monkeypatch.setattr(
        pdf_backlog_server.pdf_backlog,
        "add",
        lambda doi, **kwargs: calls.append((doi, kwargs)),
    )
    entry = {
        "doi": "10.1007/978-1-4757-3069-2",
        "title": "Advanced Mathematical Methods for Scientists and Engineers I",
        "citekey": "Bender1999Advanced",
    }

    pdf_backlog_server._record_backfill_attempt_result(
        entry,
        outcome="failed",
        detail="failed\tBender1999Advanced\t10.1007/978-1-4757-3069-2",
        returncode=0,
    )

    assert calls == [
        (
            "10.1007/978-1-4757-3069-2",
            {
                "title": (
                    "Advanced Mathematical Methods for Scientists "
                    "and Engineers I"
                ),
                "citekey": "Bender1999Advanced",
                "tried": ["backfill-failed"],
            },
        )
    ]


def test_record_backfill_attempt_leaves_successful_outcomes_alone(monkeypatch):
    calls = []
    monkeypatch.setattr(
        pdf_backlog_server.pdf_backlog,
        "add",
        lambda doi, **kwargs: calls.append((doi, kwargs)),
    )
    entry = {
        "doi": "10.1029/2020gl089074",
        "title": "Climate Sensitivity Increases",
        "citekey": "BlochJohnson2021Climate",
    }

    for outcome in ("attached", "queued", "skipped"):
        pdf_backlog_server._record_backfill_attempt_result(
            entry,
            outcome=outcome,
            detail="",
            returncode=0,
        )

    assert calls == []


def test_resolve_backfill_entry_removes_stale_missing_glean_record(monkeypatch):
    removed = []

    monkeypatch.setattr(
        pdf_backlog_server.pdf_backlog,
        "citekey_for_doi",
        lambda doi: "",
    )
    monkeypatch.setattr(
        pdf_backlog_server.pdf_backlog,
        "remove",
        lambda identifier: removed.append(identifier) or True,
    )

    entry = {
        "doi": "10.1175/JCLI-D-25-0569.1",
        "citekey": "Wang2026Mechanisms",
        "title": (
            "Mechanisms Driving CO2 Instantaneous Radiative Forcing "
            "Enhancement in Warmer Climates"
        ),
    }

    assert pdf_backlog_server._resolve_backfill_entry(entry) is None
    assert removed == ["10.1175/JCLI-D-25-0569.1"]


def test_resolve_backfill_entry_removes_empty_citekey_missing_glean_record(monkeypatch):
    removed = []

    monkeypatch.setattr(
        pdf_backlog_server.pdf_backlog,
        "citekey_for_doi",
        lambda doi: "",
    )
    monkeypatch.setattr(
        pdf_backlog_server.pdf_backlog,
        "remove",
        lambda identifier: removed.append(identifier) or True,
    )

    entry = {
        "doi": "10.1256/smsqj.54006",
        "citekey": "",
        "title": "Stationary Rossby-wave propagation in a baroclinic atmosphere",
    }

    assert pdf_backlog_server._resolve_backfill_entry(entry) is None
    assert removed == ["10.1256/smsqj.54006"]


def test_resolve_backfill_entry_refreshes_stale_citekey_from_doi(monkeypatch):
    adds = []

    monkeypatch.setattr(
        pdf_backlog_server.pdf_backlog,
        "citekey_for_doi",
        lambda doi: "Wang2026MechanismsA",
    )
    monkeypatch.setattr(
        pdf_backlog_server.pdf_backlog,
        "add",
        lambda doi, **kwargs: adds.append((doi, kwargs)),
    )

    entry = {
        "doi": "10.1175/JCLI-D-25-0569.1",
        "citekey": "Wang2026Mechanisms",
        "title": (
            "Mechanisms Driving CO2 Instantaneous Radiative Forcing "
            "Enhancement in Warmer Climates"
        ),
        "tried": ["ams-xml-to-pdf"],
    }

    resolved = pdf_backlog_server._resolve_backfill_entry(entry)

    assert resolved["citekey"] == "Wang2026MechanismsA"
    assert adds == [
        (
            "10.1175/JCLI-D-25-0569.1",
            {
                "title": (
                    "Mechanisms Driving CO2 Instantaneous Radiative Forcing "
                    "Enhancement in Warmer Climates"
                ),
                "citekey": "Wang2026MechanismsA",
                "tried": ["ams-xml-to-pdf"],
            },
        )
    ]


def test_backfill_due_keeps_untried_archive_pending_entries():
    entry = {
        "doi": "10.1175/1520-0469(1974)031<0444:TMVOTE>2.0.CO;2",
        "citekey": "Stone1974Meridional",
        "archive_state": "pending",
        "last_attempt_at": "2026-12-11T08:41:39Z",
        "tried": [],
    }

    assert pdf_backlog_server._backfill_entry_due(
        entry,
        now=1_800_000_000.0,
    ) is True


def test_backfill_due_skips_archive_pending_after_publisher_try():
    entry = {
        "doi": "10.1038/315207a0",
        "citekey": "Farman1985Large",
        "archive_state": "pending",
        "last_attempt_at": "2026-07-01T00:00:00Z",
        "tried": ["nature-articles-pdf"],
    }

    assert pdf_backlog_server._backfill_entry_due(
        entry,
        now=1_800_000_000.0,
    ) is False


def test_next_backfill_entry_prefers_untried_over_older_failures():
    entries = [
        {
            "doi": "10.1038/old-failure",
            "citekey": "Old1984Paper",
            "last_attempt_at": "2026-07-05T20:00:00Z",
            "tried": ["sciencedirect-pdfft"],
        },
        {
            "doi": "10.1175/1520-0469(1974)031<0444:TMVOTE>2.0.CO;2",
            "citekey": "Stone1974Meridional",
            "last_attempt_at": "2026-12-11T08:41:39Z",
            "tried": [],
        },
    ]

    selected = pdf_backlog_server._next_backfill_entry(
        entries,
        now=1_783_800_000.0,
    )

    assert selected["citekey"] == "Stone1974Meridional"


def test_backfill_due_skips_deterministic_no_candidate_entries():
    entry = {
        "doi": "10.5408/17-249.1",
        "citekey": "Mcconnell2017Instructional",
        "last_attempt_at": "2026-06-23T22:53:09Z",
        "tried": ["no-candidates"],
    }

    assert pdf_backlog_server._backfill_entry_due(
        entry,
        now=1_800_000_000.0,
    ) is False


def test_next_backfill_entry_prioritizes_never_attempted_then_oldest_attempt():
    entries = [
        {
            "doi": "10.1038/recent",
            "citekey": "Recent1999Paper",
            "last_attempt_at": "2026-07-11T20:00:00Z",
            "tried": ["nature-articles-pdf"],
        },
        {
            "doi": "10.5194/egusphere-2026-3001",
            "citekey": "Seo2026Correction",
            "last_attempt_at": None,
            "tried": [],
        },
        {
            "doi": "10.1016/old",
            "citekey": "Old1984Paper",
            "last_attempt_at": "2026-07-05T20:00:00Z",
            "tried": ["sciencedirect-pdfft"],
        },
    ]

    selected = pdf_backlog_server._next_backfill_entry(
        entries,
        now=1_783_800_000.0,
    )

    assert selected["citekey"] == "Seo2026Correction"


def test_next_backfill_entry_uses_oldest_attempt_after_unattempted_are_gone():
    entries = [
        {
            "doi": "10.1038/recent",
            "citekey": "Recent1999Paper",
            "last_attempt_at": "2026-07-11T20:00:00Z",
            "tried": ["nature-articles-pdf"],
        },
        {
            "doi": "10.1016/old",
            "citekey": "Old1984Paper",
            "last_attempt_at": "2026-07-05T20:00:00Z",
            "tried": ["sciencedirect-pdfft"],
        },
    ]

    selected = pdf_backlog_server._next_backfill_entry(
        entries,
        now=1_783_800_000.0,
    )

    assert selected["citekey"] == "Old1984Paper"


def test_bounded_pdf_subprocess_env_uses_short_browser_timeouts(monkeypatch):
    monkeypatch.delenv("PAPER_INTAKE_PDF_TIMEOUT_MS", raising=False)
    monkeypatch.delenv("PAPER_INTAKE_PDF_LANDING_WAIT_MS", raising=False)

    env = pdf_backlog_server._bounded_pdf_subprocess_env()

    assert env["PAPER_INTAKE_PDF_TIMEOUT_MS"] == "20000"
    assert env["PAPER_INTAKE_PDF_LANDING_WAIT_MS"] == "1000"


def test_bounded_pdf_subprocess_env_preserves_operator_overrides(monkeypatch):
    monkeypatch.setenv("PAPER_INTAKE_PDF_TIMEOUT_MS", "45000")
    monkeypatch.setenv("PAPER_INTAKE_PDF_LANDING_WAIT_MS", "2500")

    env = pdf_backlog_server._bounded_pdf_subprocess_env()

    assert env["PAPER_INTAKE_PDF_TIMEOUT_MS"] == "45000"
    assert env["PAPER_INTAKE_PDF_LANDING_WAIT_MS"] == "2500"
