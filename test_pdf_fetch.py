from pathlib import Path

import pdf_fetch


def test_fetch_pdf_passes_env_timeouts_to_fetcher(monkeypatch, tmp_path):
    candidate = pdf_fetch.Candidate(
        "test-pdf",
        "https://example.test/article",
        "https://example.test/article.pdf",
    )
    monkeypatch.setattr(
        pdf_fetch, "_publisher_pattern_candidates", lambda *_, **__: [candidate]
    )
    monkeypatch.setattr(pdf_fetch, "_index_oa_candidates", lambda *_, **__: [])
    monkeypatch.setattr(pdf_fetch, "_direct_get_pdf", lambda *_, **__: None)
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


def _stub_oa_lookups(monkeypatch):
    monkeypatch.setattr(pdf_fetch, "_unpaywall_pdf_candidates", lambda doi: [])
    monkeypatch.setattr(pdf_fetch, "_openalex_pdf_candidates", lambda doi: [])
    monkeypatch.setattr(pdf_fetch, "_europepmc_pdf_candidates", lambda doi: [])
    monkeypatch.setattr(pdf_fetch, "_crossref_link_candidates", lambda doi: [])


def test_build_candidates_resolves_ams_xml_from_doi(monkeypatch):
    _stub_oa_lookups(monkeypatch)
    landing = (
        "https://journals.ametsoc.org:443/view/journals/atsc/31/2/"
        "1520-0469_1974_031_0444_tmvote_2_0_co_2.xml"
    )
    monkeypatch.setattr(pdf_fetch, "resolve_ams_landing_url", lambda _doi: landing)

    candidates = pdf_fetch.build_candidates(
        "10.1175/1520-0469(1974)031<0444:TMVOTE>2.0.CO;2",
        "https://doi.org/10.1175/1520-0469(1974)031<0444:TMVOTE>2.0.CO;2",
    )

    assert [
        (c.label, c.landing_url, c.pdf_url)
        for c in candidates
    ][:1] == [
        (
            "ams-xml-to-pdf",
            landing.replace("://journals.ametsoc.org:443/", "://journals.ametsoc.org/"),
            (
                "https://journals.ametsoc.org/view/journals/atsc/31/2/"
                "1520-0469_1974_031_0444_tmvote_2_0_co_2.pdf"
            ),
        )
    ]


def test_build_candidates_uses_supplied_ams_xml_url(monkeypatch):
    _stub_oa_lookups(monkeypatch)

    def fail_resolve(_doi):
        raise AssertionError("xml landing URL should not be re-resolved")

    monkeypatch.setattr(pdf_fetch, "resolve_ams_landing_url", fail_resolve)
    landing = (
        "https://journals.ametsoc.org/view/journals/atsc/31/2/"
        "1520-0469_1974_031_0444_tmvote_2_0_co_2.xml"
    )

    candidates = pdf_fetch.build_candidates(
        "10.1175/1520-0469(1974)031<0444:TMVOTE>2.0.CO;2",
        landing,
    )

    assert candidates[0].label == "ams-xml-to-pdf"
    assert candidates[0].pdf_url == landing[:-4] + ".pdf"


def test_fetch_pdf_uses_direct_http_before_playwright(monkeypatch, tmp_path):
    candidate = pdf_fetch.Candidate(
        "ams-xml-to-pdf",
        "https://journals.ametsoc.org/view/journals/atsc/31/2/paper.xml",
        "https://journals.ametsoc.org/view/journals/atsc/31/2/paper.pdf",
    )
    monkeypatch.setattr(
        pdf_fetch, "_publisher_pattern_candidates", lambda *_, **__: [candidate]
    )
    oa_calls = []

    def fail_oa(doi):
        oa_calls.append(doi)
        raise AssertionError("OA indexes must not run after a publisher hit")

    monkeypatch.setattr(pdf_fetch, "_index_oa_candidates", fail_oa)
    monkeypatch.setattr(
        pdf_fetch,
        "_direct_get_pdf",
        lambda *_, **__: b"%PDF-1.3\n" + b"x" * 20_000,
    )

    class FailFetcher:
        def try_candidate(self, *_args, **_kwargs):
            raise AssertionError("Playwright should not run for a public PDF")

        def close(self):
            return None

    result = pdf_fetch.fetch_pdf(
        "10.1175/1520-0469(1974)031<0444:TMVOTE>2.0.CO;2",
        candidate.landing_url,
        "Eddy heat fluxes",
        fetcher=FailFetcher(),
        dir_path=str(tmp_path),
    )

    assert result.filename == "Eddy heat fluxes.pdf"
    assert result.candidate_label == "ams-xml-to-pdf"
    assert Path(tmp_path / "Eddy heat fluxes.pdf").exists()
    assert oa_calls == []


def test_fetch_pdf_skips_direct_get_for_via_download(monkeypatch, tmp_path):
    candidate = pdf_fetch.Candidate(
        "sciencedirect-pdfft",
        "https://www.sciencedirect.com/science/article/pii/S1",
        "https://www.sciencedirect.com/science/article/pii/S1/pdfft",
        via_download=True,
    )
    monkeypatch.setattr(
        pdf_fetch, "_publisher_pattern_candidates", lambda *_, **__: [candidate]
    )
    monkeypatch.setattr(pdf_fetch, "_index_oa_candidates", lambda *_, **__: [])

    def fail_direct(*_, **__):
        raise AssertionError("via_download candidates must not use direct GET")

    monkeypatch.setattr(pdf_fetch, "_direct_get_pdf", fail_direct)
    calls = []

    class FakeFetcher:
        def try_candidate(self, c, *, landing_wait_ms, timeout_ms):
            calls.append(c.label)
            return b"%PDF-1.4\n" + b"x" * 20_000

    result = pdf_fetch.fetch_pdf(
        "10.1016/example",
        candidate.landing_url,
        "Elsevier paper",
        fetcher=FakeFetcher(),
        dir_path=str(tmp_path),
    )

    assert result.filename == "Elsevier paper.pdf"
    assert calls == ["sciencedirect-pdfft"]


def test_fetch_pdf_continues_to_open_access_when_chromium_cannot_launch(
    monkeypatch, tmp_path
):
    import time

    publisher = pdf_fetch.Candidate(
        "wiley-pdfdirect",
        "https://agupubs.onlinelibrary.wiley.com/doi/10.1029/example",
        "https://agupubs.onlinelibrary.wiley.com/doi/pdfdirect/10.1029/example",
    )
    oa = pdf_fetch.Candidate(
        "unpaywall-repository",
        "https://example.test/landing",
        "https://example.test/paper.pdf",
    )
    monkeypatch.setattr(
        pdf_fetch, "_publisher_pattern_candidates", lambda *_, **__: [publisher]
    )
    monkeypatch.setattr(pdf_fetch, "_index_oa_candidates", lambda *_, **__: [oa])
    pdf = b"%PDF-1.4\n" + b"x" * 20_000

    def direct(url, timeout=None):
        if url == oa.pdf_url:
            return pdf
        return None

    monkeypatch.setattr(pdf_fetch, "_direct_get_pdf", direct)
    sleeps = []
    monkeypatch.setattr(time, "sleep", lambda _seconds: sleeps.append(_seconds))
    calls = []

    class BrokenFetcher:
        def try_candidate(self, c, *, landing_wait_ms, timeout_ms):
            calls.append(c.label)
            raise RuntimeError(
                "error while loading shared libraries: libnspr4.so: "
                "cannot open shared object file\nBrowser logs:\n" + ("x" * 500)
            )

        def close(self):
            return None

    result = pdf_fetch.fetch_pdf(
        "10.1029/example",
        publisher.landing_url,
        "Zonally averaged macroclimate",
        fetcher=BrokenFetcher(),
        dir_path=str(tmp_path),
    )

    assert result.filename == "Zonally averaged macroclimate.pdf"
    assert result.candidate_label == "unpaywall-repository"
    assert result.reason == ""
    assert calls == ["wiley-pdfdirect"]
    assert sleeps == []


def test_fetch_pdf_reports_a_short_reason_when_chromium_cannot_launch(
    monkeypatch, tmp_path
):
    import time

    publisher = pdf_fetch.Candidate(
        "wiley-pdf",
        "https://onlinelibrary.wiley.com/doi/10.1002/example",
        "https://onlinelibrary.wiley.com/doi/pdf/10.1002/example",
    )
    monkeypatch.setattr(
        pdf_fetch, "_publisher_pattern_candidates", lambda *_, **__: [publisher]
    )
    monkeypatch.setattr(pdf_fetch, "_index_oa_candidates", lambda *_, **__: [])
    monkeypatch.setattr(pdf_fetch, "_direct_get_pdf", lambda *_, **__: None)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    class BrokenFetcher:
        def try_candidate(self, *_args, **_kwargs):
            raise RuntimeError(
                "error while loading shared libraries: libnspr4.so: "
                "cannot open shared object file"
            )

        def close(self):
            return None

    result = pdf_fetch.fetch_pdf(
        "10.1002/example",
        publisher.landing_url,
        "Example",
        fetcher=BrokenFetcher(),
        dir_path=str(tmp_path),
    )

    assert result.filename is None
    assert result.reason == (
        "all candidates failed; "
        "chromium is missing system libraries or its browser binary"
    )
    assert "Browser logs" not in result.reason


def test_direct_get_pdf_rejects_html(monkeypatch):
    class FakeResponse:
        headers = {"content-type": "text/html", "content-length": "100"}

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self, _n):
            return b"<!DOCTYPE html>" + b"x" * 50

    monkeypatch.setattr(
        pdf_fetch.urllib.request,
        "urlopen",
        lambda *_, **__: FakeResponse(),
    )
    assert pdf_fetch._direct_get_pdf("https://example.test/paywall") is None
