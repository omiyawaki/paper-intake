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


def test_build_candidates_includes_sciencedirect_pdf_for_pii_url(monkeypatch):
    monkeypatch.setattr(pdf_fetch, "_unpaywall_pdf_candidates", lambda doi: [])
    monkeypatch.setattr(pdf_fetch, "_openalex_pdf_candidates", lambda doi: [])
    monkeypatch.setattr(pdf_fetch, "_europepmc_pdf_candidates", lambda doi: [])
    monkeypatch.setattr(pdf_fetch, "_crossref_link_candidates", lambda doi: [])

    candidates = pdf_fetch.build_candidates(
        "10.1016/j.ijthermalsci.2026.110971",
        "https://www.sciencedirect.com/science/article/pii/S1290072926003157?via%3Dihub",
    )

    assert [
        (candidate.label, candidate.landing_url, candidate.pdf_url, candidate.via_download)
        for candidate in candidates
    ][:1] == [
        (
            "sciencedirect-pdfft",
            "https://www.sciencedirect.com/science/article/pii/S1290072926003157?via%3Dihub",
            "https://www.sciencedirect.com/science/article/pii/S1290072926003157/pdfft?isDTMRedir=true&download=true",
            True,
        )
    ]


def test_build_candidates_resolves_sciencedirect_pii_from_doi(monkeypatch):
    monkeypatch.setattr(pdf_fetch, "_unpaywall_pdf_candidates", lambda doi: [])
    monkeypatch.setattr(pdf_fetch, "_openalex_pdf_candidates", lambda doi: [])
    monkeypatch.setattr(pdf_fetch, "_europepmc_pdf_candidates", lambda doi: [])
    monkeypatch.setattr(pdf_fetch, "_crossref_link_candidates", lambda doi: [])
    monkeypatch.setattr(
        pdf_fetch,
        "_elsevier_landing_url",
        lambda doi: "https://linkinghub.elsevier.com/retrieve/pii/S1290072926003157",
    )

    candidates = pdf_fetch.build_candidates(
        "10.1016/j.ijthermalsci.2026.110971",
        "https://doi.org/10.1016/j.ijthermalsci.2026.110971",
    )

    assert candidates[0].label == "sciencedirect-pdfft"
    assert candidates[0].pdf_url == (
        "https://www.sciencedirect.com/science/article/pii/"
        "S1290072926003157/pdfft?isDTMRedir=true&download=true"
    )


def test_crossref_link_candidates_accept_pdf_path_with_unspecified_content_type(monkeypatch):
    payload = {
        "message": {
            "link": [
                {
                    "URL": "https://www.tandfonline.com/doi/pdf/10.5408/17-249.1",
                    "content-type": "unspecified",
                    "content-version": "vor",
                    "intended-application": "similarity-checking",
                }
            ]
        }
    }

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    def fake_urlopen(*_, **__):
        return FakeResponse()

    monkeypatch.setattr(pdf_fetch.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(pdf_fetch.json, "load", lambda _: payload)

    candidates = pdf_fetch._crossref_link_candidates("10.5408/17-249.1")

    assert [
        (candidate.label, candidate.landing_url, candidate.pdf_url)
        for candidate in candidates
    ] == [
        (
            "crossref-link",
            "https://doi.org/10.5408/17-249.1",
            "https://www.tandfonline.com/doi/pdf/10.5408/17-249.1",
        )
    ]
