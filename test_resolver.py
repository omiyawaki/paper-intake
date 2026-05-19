import resolver


def test_essoar_doi_is_preprint():
    assert resolver.is_preprint_doi("10.22541/essoar.15002298/v1") is True

