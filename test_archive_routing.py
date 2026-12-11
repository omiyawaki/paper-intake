"""Tests for archive handoff routing and mirror parsing (no live network)."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pdf_backlog
import archive_mirrors
import archive_fetch


FIXTURES = Path(__file__).parent / "fixtures" / "archive"


def test_citekey_year_and_age_gate():
    assert pdf_backlog._citekey_year("Farman1985Large") == 1985
    assert pdf_backlog._citekey_year("Gyawali2026Quantifying") == 2026
    now_y = datetime.now(timezone.utc).year
    assert pdf_backlog.is_archive_age_eligible(now_y - 1)
    assert not pdf_backlog.is_archive_age_eligible(now_y)
    assert not pdf_backlog.is_archive_age_eligible(None)


def test_classify_form_book_vs_article():
    assert pdf_backlog.classify_form(doi="10.1007/978-3-642-82132-5_6") == "book"
    assert pdf_backlog.classify_form(doi="10.1017/cbo9781107775541.027") == "book"
    assert pdf_backlog.classify_form(doi="10.1038/315207a0") == "article"
    assert pdf_backlog.classify_form(doi="10.1029/2026JD047250") == "article"
    assert pdf_backlog.classify_form(record_type="chapter") == "book"
    assert pdf_backlog.classify_form(isbn="978-1-234") == "book"
    assert pdf_backlog.archive_lane_for_form("book") == "libgen"
    assert pdf_backlog.archive_lane_for_form("article") == "scihub"


def test_maybe_route_to_archive(monkeypatch, tmp_path):
    backlog = tmp_path / "pdf_backlog.json"
    monkeypatch.setattr(pdf_backlog, "BACKLOG_PATH", backlog)
    monkeypatch.setattr(pdf_backlog, "GLEAN_INDEX", tmp_path / "missing.sqlite")

    # Recent paper: do not route.
    pdf_backlog.add(
        "10.1029/2026JD047250",
        title="Recent",
        citekey="Gyawali2026Quantifying",
        tried=["wiley-pdf"],
    )
    data = pdf_backlog._load()
    entry = data["10.1029/2026jd047250"]
    assert not entry.get("archive_state")

    # Old Nature letter: route.
    pdf_backlog.add(
        "10.1038/315207a0",
        title="Ozone hole",
        citekey="Farman1985Large",
        tried=["nature-articles-pdf"],
    )
    data = pdf_backlog._load()
    entry = data["10.1038/315207a0"]
    assert entry["archive_state"] == "pending"
    assert entry["year"] == 1985
    assert entry["form"] == "article"
    assert entry["archive_lane"] == "scihub"
    assert pdf_backlog.is_archive_routed(entry)

    queue = pdf_backlog.list_archive_queue()
    assert any(e["doi"] == "10.1038/315207a0" for e in queue)


def test_add_does_not_archive_route_untried_old_paper(monkeypatch, tmp_path):
    backlog = tmp_path / "pdf_backlog.json"
    monkeypatch.setattr(pdf_backlog, "BACKLOG_PATH", backlog)
    monkeypatch.setattr(pdf_backlog, "GLEAN_INDEX", tmp_path / "missing.sqlite")

    pdf_backlog.add(
        "10.1175/1520-0469(1974)031<0444:TMVOTE>2.0.CO;2",
        title="Eddy heat fluxes",
        citekey="Stone1974Meridional",
        tried=[],
    )
    entry = pdf_backlog._load()[
        "10.1175/1520-0469(1974)031<0444:tmvote>2.0.co;2"
    ]
    assert entry.get("archive_state") in (None, "")
    assert entry["tried"] == []
    assert pdf_backlog.list_archive_queue() == []


def test_record_archive_attempt_and_cooldown(monkeypatch, tmp_path):
    backlog = tmp_path / "pdf_backlog.json"
    monkeypatch.setattr(pdf_backlog, "BACKLOG_PATH", backlog)
    monkeypatch.setattr(pdf_backlog, "GLEAN_INDEX", tmp_path / "missing.sqlite")

    pdf_backlog.add(
        "10.1038/315207a0",
        title="Ozone",
        citekey="Farman1985Large",
        tried=["nature-articles-pdf"],
    )
    pdf_backlog.record_archive_attempt(
        "10.1038/315207a0",
        citekey="Farman1985Large",
        ok=False,
        tried_labels=["scihub:sci-hub.st"],
        error="not found",
    )
    entry = pdf_backlog._load()["10.1038/315207a0"]
    assert entry["archive_state"] == "failed"
    assert "scihub:sci-hub.st" in entry["archive_tried"]
    # Failed with just-now timestamp is not due until cooldown.
    assert not pdf_backlog._archive_due(entry, now=datetime.now(timezone.utc).timestamp())
    # Far future past cooldown.
    assert pdf_backlog._archive_due(
        entry,
        now=datetime.now(timezone.utc).timestamp() + pdf_backlog.ARCHIVE_RETRY_S + 10,
    )


def test_migrate_age_eligible(monkeypatch, tmp_path):
    backlog = tmp_path / "pdf_backlog.json"
    monkeypatch.setattr(pdf_backlog, "BACKLOG_PATH", backlog)
    monkeypatch.setattr(pdf_backlog, "GLEAN_INDEX", tmp_path / "missing.sqlite")

    # Pre-route-style entry (as if written before this feature).
    backlog.write_text(json.dumps({
        "10.1038/315207a0": {
            "doi": "10.1038/315207a0",
            "title": "Ozone",
            "citekey": "Farman1985Large",
            "tried": ["nature-articles-pdf"],
            "added_at": "2026-07-01T00:00:00Z",
            "last_attempt_at": "2026-07-01T00:00:00Z",
        },
        "10.1029/2026jd047250": {
            "doi": "10.1029/2026JD047250",
            "title": "Recent",
            "citekey": "Gyawali2026Quantifying",
            "tried": ["wiley-pdf"],
            "added_at": "2026-07-01T00:00:00Z",
            "last_attempt_at": "2026-07-01T00:00:00Z",
        },
    }))
    n = pdf_backlog.migrate_age_eligible_to_archive()
    assert n == 1
    data = pdf_backlog._load()
    assert data["10.1038/315207a0"]["archive_state"] == "pending"
    assert not data["10.1029/2026jd047250"].get("archive_state")


def test_parse_scihub_pub_and_open_slum():
    html = (FIXTURES / "scihub_pub_sample.html").read_text()
    urls = archive_mirrors.parse_scihub_pub_html(html)
    assert any("sci-hub.st" in u for u in urls)
    assert any("sci-hub.ru" in u for u in urls)
    assert all("sci-hub.pub" not in u for u in urls)

    page = json.loads((FIXTURES / "open_slum_page.json").read_text())
    hb = json.loads((FIXTURES / "open_slum_heartbeat.json").read_text())
    libgen, annas = archive_mirrors.parse_open_slum_status(page, hb)
    assert "https://libgen.la" in libgen or any("libgen.la" in u for u in libgen)
    assert "https://libgen.bz" in libgen or any("libgen.bz" in u for u in libgen)
    assert not any("example-down" in u for u in libgen)
    assert any("annas-archive.gl" in u for u in annas)
    assert not any("annas-archive.vg" in u for u in annas)


def test_extract_scihub_pdf_url():
    html = (FIXTURES / "scihub_article_sample.html").read_text()
    url = archive_fetch.extract_scihub_pdf_url(html, "https://sci-hub.st/10.1038/x")
    assert url is not None
    assert "downloads" in url
    assert url.startswith("https://")


def test_is_pdf_bytes():
    assert not archive_fetch.is_pdf_bytes(b"not a pdf")
    assert not archive_fetch.is_pdf_bytes(b"%PDF-1.4\n" + b"x" * 10)
    assert archive_fetch.is_pdf_bytes(b"%PDF-1.4\n" + b"x" * 6000)
