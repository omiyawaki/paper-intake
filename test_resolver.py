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

