import sqlite3

import pdf_backlog


def test_add_accepts_citekey_when_doi_is_missing(monkeypatch, tmp_path):
    backlog = tmp_path / "pdf_backlog.json"
    monkeypatch.setattr(pdf_backlog, "BACKLOG_PATH", backlog)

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


def test_reconcile_removes_citekey_entries_with_attachments(monkeypatch, tmp_path):
    backlog = tmp_path / "pdf_backlog.json"
    index = tmp_path / "index.sqlite"
    monkeypatch.setattr(pdf_backlog, "BACKLOG_PATH", backlog)
    monkeypatch.setattr(pdf_backlog, "GLEAN_INDEX", index)

    with sqlite3.connect(index) as conn:
        conn.executescript(
            """
            CREATE TABLE records (
              citekey TEXT PRIMARY KEY,
              doi TEXT
            );
            CREATE TABLE attachments (
              citekey TEXT,
              kind TEXT,
              path TEXT
            );
            INSERT INTO records (citekey, doi) VALUES ('List1949Smithsonian', NULL);
            INSERT INTO attachments (citekey, kind, path)
              VALUES ('List1949Smithsonian', 'main', 'attachments/list.pdf');
            """
        )

    pdf_backlog.add("", title="Tables", citekey="List1949Smithsonian")

    assert pdf_backlog.reconcile() == 1
    assert pdf_backlog.count() == 0
