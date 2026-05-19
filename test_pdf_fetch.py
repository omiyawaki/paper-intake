from pathlib import Path

import pdf_fetch


def test_fetch_pdf_passes_env_timeouts_to_fetcher(monkeypatch, tmp_path):
    candidate = pdf_fetch.Candidate(
        "test-pdf",
        "https://example.test/article",
        "https://example.test/article.pdf",
    )
    monkeypatch.setattr(pdf_fetch, "build_candidates", lambda *_, **__: [candidate])
    monkeypatch.setenv("PAPER_INTAKE_PDF_TIMEOUT_MS", "1234")
    monkeypatch.setenv("PAPER_INTAKE_PDF_LANDING_WAIT_MS", "456")
    calls = []

    class FakeFetcher:
        def try_candidate(self, c, *, landing_wait_ms, timeout_ms):
            calls.append((c, landing_wait_ms, timeout_ms))
            return b"%PDF-1.4\n" + b"x" * 20_000

    result = pdf_fetch.fetch_pdf(
        "10.1000/test",
        "https://example.test/article",
        "A PDF",
        fetcher=FakeFetcher(),
        dir_path=str(tmp_path),
    )

    assert result.filename == "A PDF.pdf"
    assert Path(tmp_path / "A PDF.pdf").exists()
    assert calls == [(candidate, 456, 1234)]


def test_build_candidates_includes_essoar_pdf_for_preprint_doi():
    candidates = pdf_fetch.build_candidates(
        "10.22541/essoar.15002298/v1",
        "https://doi.org/10.22541/essoar.15002298/v1",
    )

    assert [
        (candidate.label, candidate.landing_url, candidate.pdf_url)
        for candidate in candidates
    ][:1] == [
        (
            "essoar-pdf",
            "https://essopenarchive.org/doi/full/10.22541/essoar.15002298/v1",
            "https://essopenarchive.org/doi/pdf/10.22541/essoar.15002298/v1",
        )
    ]
