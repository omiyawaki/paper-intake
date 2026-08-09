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
