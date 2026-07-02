import supersession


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
