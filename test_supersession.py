import supersession


_TENENBAUM_AUTHORS = "Tenenbaum, J\nWilliams, P D"
_TENENBAUM_2022_TITLE = (
    "Aircraft observations and reanalysis depictions of trends in the "
    "North Atlantic winter jet stream"
)
_TENENBAUM_2024_UPDATE = (
    "Update to aircraft observations and reanalysis depictions of trends "
    "in the North Atlantic winter jet stream"
)


def test_update_to_title_is_distinct_from_original_article():
    """Tenenbaum 2022 vs 2024 'Update to' notice must not supersede."""
    verdict = supersession.evaluate_pair(
        new_title=_TENENBAUM_2022_TITLE,
        new_authors=_TENENBAUM_AUTHORS,
        new_doi="10.1002/qj.4342",
        new_pdf_path=None,
        old_title=_TENENBAUM_2024_UPDATE,
        old_authors=_TENENBAUM_AUTHORS,
        old_doi="10.1002/qj.4676",
        old_pdf_path=None,
    )

    assert verdict.same_paper is False
    assert verdict.confidence == "distinct"

    reverse = supersession.evaluate_pair(
        new_title=_TENENBAUM_2024_UPDATE,
        new_authors=_TENENBAUM_AUTHORS,
        new_doi="10.1002/qj.4676",
        new_pdf_path=None,
        old_title=_TENENBAUM_2022_TITLE,
        old_authors=_TENENBAUM_AUTHORS,
        old_doi="10.1002/qj.4342",
        old_pdf_path=None,
    )
    assert reverse.same_paper is False
    assert reverse.confidence == "distinct"

    updates_plural = supersession.evaluate_pair(
        new_title=_TENENBAUM_2022_TITLE,
        new_authors=_TENENBAUM_AUTHORS,
        new_doi="10.1002/qj.4342",
        new_pdf_path=None,
        old_title="Updates to " + _TENENBAUM_2022_TITLE.lower(),
        old_authors=_TENENBAUM_AUTHORS,
        old_doi="10.1002/qj.4676",
        old_pdf_path=None,
    )
    assert updates_plural.same_paper is False
    assert updates_plural.confidence == "distinct"


def test_erratum_and_comment_titles_remain_distinct_from_original():
    orig = "Some paper about the North Atlantic winter jet stream"
    authors = "Smith, A\nJones, B"
    for notice in (
        f"Erratum: {orig}",
        f"Comment on {orig}",
    ):
        verdict = supersession.evaluate_pair(
            new_title=notice,
            new_authors=authors,
            new_doi="10.1002/qj.9999",
            new_pdf_path=None,
            old_title=orig,
            old_authors=authors,
            old_doi="10.1002/qj.1111",
            old_pdf_path=None,
        )
        assert verdict.same_paper is False
        assert verdict.confidence == "distinct"


def test_true_duplicate_journal_titles_still_match():
    verdict = supersession.evaluate_pair(
        new_title=_TENENBAUM_2022_TITLE,
        new_authors=_TENENBAUM_AUTHORS,
        new_doi="10.1002/qj.4342",
        new_pdf_path=None,
        old_title=_TENENBAUM_2022_TITLE,
        old_authors=_TENENBAUM_AUTHORS,
        old_doi="10.1002/qj.0000",
        old_pdf_path=None,
    )

    assert verdict.same_paper is True
    assert verdict.confidence == "high"


def test_medium_title_overlap_without_pdf_is_review_not_same_paper():
    verdict = supersession.evaluate_pair(
        new_title="Stationary Rossby-wave propagation in a baroclinic atmosphere",
        new_authors="AMBRIZZI, TERCIO\nHOSKINS, BRIAN J",
        new_doi="10.1256/smsqj.54006",
        new_pdf_path=None,
        old_title="Rossby Wave Propagation on a Realistic Longitudinally Varying Flow",
        old_authors="Hoskins, Brian J.\nAmbrizzi, Tercio",
        old_doi="10.1175/1520-0469(1993)050<1661:rwpoar2.0.co;2",
        old_pdf_path="/tmp/old.pdf",
    )

    assert verdict.same_paper is False
    assert verdict.confidence == "review"
