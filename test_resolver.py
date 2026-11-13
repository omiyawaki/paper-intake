import resolver


def test_essoar_doi_is_preprint():
    assert resolver.is_preprint_doi("10.22541/essoar.15002298/v1") is True


def test_essoar_unversioned_pdf_url_defaults_to_v1():
    doi, method, verify_skip = resolver.doi_from_url(
        "https://essopenarchive.org/doi/pdf/10.22541/essoar.15004478"
    )

    assert doi == "10.22541/essoar.15004478/v1"
    assert method == "essoar-preprint-unversioned"
    assert verify_skip is False


def test_essoar_versioned_pdf_url_keeps_explicit_version():
    doi, method, verify_skip = resolver.doi_from_url(
        "https://essopenarchive.org/doi/pdf/"
        "10.22541/essoar.177245874.45134681/v2?download=true"
    )

    assert doi == "10.22541/essoar.177245874.45134681/v2"
    assert method == "essoar-preprint-versioned"
    assert verify_skip is False


def test_title_similarity_accepts_specific_truncated_prefix():
    assert resolver._title_similar(
        "Recent Temperature and Energy Imbalance Trends",
        "Recent Temperature and Energy Imbalance Trends Point to Higher "
        "Estimates of Future Warming",
    ) is True


def test_title_similarity_rejects_too_short_prefix():
    assert resolver._title_similar(
        "Recent Temperature",
        "Recent Temperature and Energy Imbalance Trends Point to Higher "
        "Estimates of Future Warming",
    ) is False


def test_theconversation_is_nonpub():
    # News/explainer outlet — must be skipped before it ever reaches the add
    # path (regression: a The Conversation heatwave explainer by a followed
    # author was auto-added via the Scholar-alert pipeline, which has no
    # relevance filter).
    paper = resolver.Paper(
        title="Too hot, too humid: why the sustained heatwave is dangerous",
        authors_line="Adeyeri, Oluwafemi; Perkins-Kirkpatrick, Sarah",
        publisher_url="https://theconversation.com/too-hot-too-humid-283762",
    )
    assert resolver.classify(paper) == "nonpub"


def test_work_type_blacklist_blocks_reviews_and_proceedings_but_not_book_chapters():
    assert resolver.blacklisted_work_type_reason({"type": "book-review"})
    assert resolver.blacklisted_work_type_reason({
        "type": "journal-article",
        "title": "Book Review: Dynamics of the Tropical Atmosphere",
    })
    assert resolver.blacklisted_work_type_reason({"type": "proceedings-article"})
    assert resolver.blacklisted_work_type_reason({"type": "proceedings-series"})
    assert resolver.blacklisted_work_type_reason({"type": "proceedings"})

    assert resolver.blacklisted_work_type_reason({"type": "book-chapter"}) is None
    assert resolver.blacklisted_work_type_reason({"type": "journal-article"}) is None


def test_archival_cs_proceedings_are_not_work_type_skipped():
    ieee = {
        "type": "proceedings-article",
        "title": "Radio-Zenith Interferometry",
        "journal": "IGARSS 2021",
        "doi": "10.1109/IGARSS47720.2021.9553249",
    }
    pmlr = {
        "type": "proceedings-article",
        "title": "A learning paper",
        "journal": "Proceedings of Machine Learning Research",
        "publisher": "PMLR",
    }
    neurips = {
        "type": "proceedings-article",
        "title": "Attention",
        "journal": "Advances in Neural Information Processing Systems",
    }

    assert resolver.blacklisted_work_type_reason(ieee) is None
    assert resolver.blacklisted_work_type_reason(pmlr) is None
    assert resolver.blacklisted_work_type_reason(neurips) is None


def test_climate_meeting_proceedings_stay_skipped_even_if_the_title_says_ieee():
    ams = {
        "type": "proceedings-article",
        "title": "An IEEE-style benchmark for heat extremes",
        "journal": "104th American Meteorological Society Annual Meeting",
        "doi": "10.1175/AMSANNUAL.2024.1",
        "publisher": "American Meteorological Society",
    }

    assert resolver.blacklisted_work_type_reason(ams) == (
        "conference/proceedings work type: proceedings-article"
    )
    assert resolver.blacklisted_work_type_reason({
        "type": "proceedings-article",
        "title": "We compared this with an arXiv preprint",
        "journal": "104th American Meteorological Society Annual Meeting",
    }) == "conference/proceedings work type: proceedings-article"


def test_arxiv_proceedings_record_is_not_work_type_skipped():
    assert resolver.blacklisted_work_type_reason({
        "type": "proceedings-article",
        "title": "A method",
        "journal": "arXiv",
        "doi": "10.48550/arXiv.2401.00001",
    }) is None


def test_arxiv_metadata_parses_atom_and_crossref_falls_back(monkeypatch):
    atom = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <title>  A learning   method </title>
    <published>2024-03-15T00:00:00Z</published>
    <summary> The abstract. </summary>
    <author><name>Ada Lovelace</name></author>
    <author><name>Alan Turing</name></author>
    <arxiv:primary_category term="cs.LG"/>
  </entry>
</feed>
"""

    class Response:
        def read(self):
            return atom

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(resolver.urllib.request, "urlopen", lambda *a, **k: Response())

    meta = resolver.arxiv_metadata("2401.00001")

    assert meta["title"] == "A learning method"
    assert meta["authors"] == "Lovelace, Ada\nTuring, Alan"
    assert meta["journal"] == "arXiv (cs.LG)"
    assert meta["year"] == "2024"
    assert meta["published_at"] == "2024-03-15"
    assert meta["type"] == "posted-content"

    monkeypatch.setattr(resolver, "_crossref_work_metadata", lambda *a, **k: None)
    fallen_back = resolver.crossref_metadata("10.48550/arXiv.2401.00001v2")
    assert fallen_back["title"] == "A learning method"
    assert resolver._arxiv_id_from_doi("10.48550/arXiv.2401.00001v2") == "2401.00001"
    assert resolver.blacklisted_work_type_reason({
        "type": "proceedings-series",
        "doi": "10.1109/IGARSS.series",
        "publisher": "IEEE",
    }) == "conference/proceedings work type: proceedings-series"


def test_crossref_publication_date_prefers_complete_date_without_inventing_months():
    message = {
        "published": {"date-parts": [[2026]]},
        "published-online": {"date-parts": [[2026, 5, 3]]},
        "published-print": {"date-parts": [[2026, 6, 1]]},
    }

    assert resolver._crossref_publication_date(message) == "2026-05-03"
    assert resolver._crossref_publication_date({
        "issued": {"date-parts": [[1995]]},
    }) is None


def test_investigate_normalizes_legacy_doi_format_suffix(monkeypatch):
    calls = []

    def fake_verify(doi, title):
        calls.append(doi)
        if doi == "10.1515/zna-2026-0041":
            return True, title
        return False, "crossref error: HTTP Error 404: Not Found"

    monkeypatch.setattr(resolver, "verify_doi", fake_verify)

    result = resolver.investigate_doi(
        "10.1515/zna-2026-0041/html",
        "Finite observability, conservation laws, and state-dependent effective laws",
        "G Lohmann - Zeitschrift für Naturforschung A, 2026",
    )

    assert calls[0] == "10.1515/zna-2026-0041"
    assert result.doi == "10.1515/zna-2026-0041"
    assert result.source == "crossref"


def test_unresolved_investigate_message_matches_manual_horizon(monkeypatch):
    monkeypatch.setattr(resolver, "verify_doi", lambda doi, title: (False, "missing"))
    monkeypatch.setattr(resolver, "doi_from_crossref", lambda title, surname="": None)
    monkeypatch.setattr(resolver, "_title_from_openalex", lambda doi: None)
    monkeypatch.setattr(resolver, "_title_from_europepmc", lambda doi: None)

    result = resolver.investigate_doi("10.1000/missing", "Missing paper")

    assert "45 days" in result.notes
    assert "6 months" not in result.notes
