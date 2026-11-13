import types
import sys

import custom_poller
from relevance_filter import PaperMeta, Verdict


def test_entry_to_paper_meta_preserves_crossref_work_type(monkeypatch):
    monkeypatch.setattr(
        custom_poller,
        "extract_doi_from_entry",
        lambda entry: "10.1000/review",
    )
    monkeypatch.setattr(
        custom_poller,
        "crossref_metadata",
        lambda doi: {
            "title": "Book review",
            "authors": "Reviewer, Ada",
            "journal": "Journal of Tests",
            "abstract": "",
            "type": "book-review",
        },
    )

    meta, doi = custom_poller.entry_to_paper_meta(
        {"title": "Book review"},
        {"url": "https://example.test/feed"},
    )

    assert doi == "10.1000/review"
    assert getattr(meta, "work_type", "") == "book-review"


def test_poll_one_feed_skips_blacklisted_work_type_before_classifier(monkeypatch):
    monkeypatch.setattr(
        custom_poller,
        "_conditional_get",
        lambda url, fs: (200, b"<feed />", {}),
    )

    def fake_parse(_body):
        return types.SimpleNamespace(entries=[{"id": "entry-1", "link": "https://example.test/paper"}])

    monkeypatch.setitem(
        sys.modules, "feedparser", types.SimpleNamespace(parse=fake_parse))

    meta = PaperMeta(
        title="Conference abstract",
        authors="Author, Ada",
        journal="Conference Proceedings",
        doi="10.1000/proceedings",
    )
    meta.work_type = "proceedings-article"
    monkeypatch.setattr(
        custom_poller,
        "entry_to_paper_meta",
        lambda entry, feed: (meta, "10.1000/proceedings"),
    )

    def fail_classifier(*_, **__):
        raise AssertionError("blacklisted work types should skip before LLM classification")

    routed = []
    monkeypatch.setattr(custom_poller, "classify_paper", fail_classifier)
    monkeypatch.setattr(
        custom_poller,
        "_route",
        lambda meta, doi, verdict, art_url, dry_run: routed.append(verdict) or "skip",
    )

    result = custom_poller.poll_one_feed(
        {"url": "https://example.test/feed"},
        {},
        dry_run=False,
    )

    assert result["skip"] == 1
    assert routed == [
        Verdict(
            decision="skip",
            confidence="high",
            reason="conference/proceedings work type: proceedings-article",
        )
    ]


def test_poll_one_feed_classifies_archival_proceedings(monkeypatch):
    monkeypatch.setattr(
        custom_poller,
        "_conditional_get",
        lambda url, fs: (200, b"<feed />", {}),
    )

    def fake_parse(_body):
        return types.SimpleNamespace(entries=[{"id": "entry-1", "link": "https://example.test/paper"}])

    monkeypatch.setitem(
        sys.modules, "feedparser", types.SimpleNamespace(parse=fake_parse))

    meta = PaperMeta(
        title="A vision paper",
        authors="Author, Ada",
        journal="2024 IEEE/CVF Conference on Computer Vision and Pattern Recognition",
        doi="10.1109/CVPR52733.2024.00001",
    )
    meta.work_type = "proceedings-article"
    monkeypatch.setattr(
        custom_poller,
        "entry_to_paper_meta",
        lambda entry, feed: (meta, meta.doi),
    )

    classified = []

    def classify(paper, backend="consensus"):
        classified.append(paper)
        return Verdict(decision="maybe", confidence="medium", reason="on topic")

    routed = []
    monkeypatch.setattr(custom_poller, "classify_paper", classify)
    monkeypatch.setattr(
        custom_poller,
        "_route",
        lambda meta, doi, verdict, art_url, dry_run: routed.append(verdict) or "maybe",
    )

    result = custom_poller.poll_one_feed(
        {"url": "https://example.test/feed"},
        {},
        dry_run=False,
    )

    assert classified == [meta]
    assert result["maybe"] == 1
    assert result["skip"] == 0
    assert routed == [
        Verdict(decision="maybe", confidence="medium", reason="on topic")
    ]
