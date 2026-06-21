import resolver


def test_essoar_doi_is_preprint():
    assert resolver.is_preprint_doi("10.22541/essoar.15002298/v1") is True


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
