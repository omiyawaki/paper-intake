from pathlib import Path

import worker


def test_process_verified_paper_skips_fetch_when_glean_add_attached_pdf(
    monkeypatch,
    tmp_path: Path,
):
    attached = tmp_path / "Berkes.pdf"
    attached.write_bytes(b"%PDF-1.4\nfake\n")

    monkeypatch.setattr(worker, "glean_find_by_title_and_doi", lambda *_: None)
    monkeypatch.setattr(worker, "glean_quick_add", lambda *_: ("Berkes2017Situ", True))
    monkeypatch.setattr(worker, "glean_get_pages", lambda *_: "")
    monkeypatch.setattr(worker, "glean_clear_fields", lambda *_, **__: True)
    monkeypatch.setattr(worker, "_glean_main_attachment_path", lambda *_: str(attached))
    monkeypatch.setattr(worker, "_check_supersession", lambda *_, **__: None)
    monkeypatch.setattr(worker, "log", lambda *_, **__: None)

    def fail_fetch(*_, **__):
        raise AssertionError("worker should not fetch when glean add already attached")

    monkeypatch.setattr(worker, "fetch_pdf", fail_fetch)

    outcome = worker._process_verified_paper(
        worker.Paper(
            title="In situ temperature measurements",
            authors_line="Berkes, Florian",
            publisher_url="https://doi.org/10.5194/acp-17-12495-2017",
        ),
        "10.5194/acp-17-12495-2017",
        "test",
        set(),
        False,
        None,
    )

    assert outcome.status == "added"
    assert outcome.pdf_filename == "Berkes.pdf"
    assert outcome.pdf_tried == []
