import types
from pathlib import Path

import worker


def test_process_verified_paper_skips_blacklisted_work_type_before_glean_add(
    monkeypatch,
):
    monkeypatch.setattr(
        worker,
        "crossref_metadata",
        lambda doi: {
            "type": "book-review",
            "title": "Book review",
            "authors": "Reviewer, Ada",
            "journal": "Journal of Tests",
        },
    )
    monkeypatch.setattr(worker, "log", lambda *_, **__: None)

    def fail_side_effect(*_, **__):
        raise AssertionError("blacklisted work types should not touch glean")

    monkeypatch.setattr(worker, "glean_find_by_title_and_doi", fail_side_effect)
    monkeypatch.setattr(worker, "glean_quick_add", fail_side_effect)

    outcome = worker._process_verified_paper(
        worker.Paper(
            title="Book review",
            authors_line="Reviewer, Ada",
            publisher_url="https://doi.org/10.1000/review",
        ),
        "10.1000/review",
        "test",
        set(),
        False,
        None,
    )

    assert outcome.status == "skipped_work_type"
    assert "book review" in outcome.detail


def test_process_verified_paper_allows_archival_proceedings_with_blacklist_on(
    monkeypatch,
):
    """The venue exception has to see the DOI. The container title here is
    only 'IGARSS 2021', which is not itself an allowlisted name."""
    add_calls = []

    monkeypatch.setattr(
        worker,
        "crossref_metadata",
        lambda doi: {
            "type": "proceedings-article",
            "title": "Radio-Zenith Interferometry",
            "authors": "Bastian, Blossom Treesa",
            "journal": "IGARSS 2021",
            "publisher": "Institute of Electrical and Electronics Engineers",
        },
    )
    monkeypatch.setattr(worker, "glean_find_by_title_and_doi", lambda *_: None)
    monkeypatch.setattr(
        worker,
        "glean_quick_add",
        lambda *args: add_calls.append(args) or ("Bastian2021Radiozenith", True),
    )
    monkeypatch.setattr(worker, "glean_get_pages", lambda *_: "")
    monkeypatch.setattr(worker, "glean_clear_fields", lambda *_, **__: True)
    monkeypatch.setattr(worker, "_glean_main_attachment_path", lambda *_: None)
    monkeypatch.setattr(worker, "_check_supersession", lambda *_, **__: None)
    monkeypatch.setattr(worker, "log", lambda *_, **__: None)
    monkeypatch.setattr(worker.pdf_backlog, "tried_for", lambda **__: [])

    outcome = worker._process_verified_paper(
        worker.Paper(
            title="Radio-Zenith Interferometry",
            authors_line="Bastian, Blossom Treesa",
            publisher_url="https://doi.org/10.1109/IGARSS47720.2021.9553249",
        ),
        "10.1109/IGARSS47720.2021.9553249",
        "identifier",
        set(),
        False,
        None,
    )

    assert outcome.status == "added"
    assert add_calls == [
        ("10.1109/IGARSS47720.2021.9553249", "Radio-Zenith Interferometry")
    ]


def test_process_verified_paper_adds_proceedings_when_blacklist_is_off(
    monkeypatch,
):
    add_calls = []

    monkeypatch.setattr(
        worker,
        "crossref_metadata",
        lambda doi: {
            "type": "proceedings-article",
            "title": "Radio-Zenith Interferometry",
            "authors": "Bastian, Blossom Treesa",
            "journal": "IGARSS",
        },
    )
    monkeypatch.setattr(worker, "glean_find_by_title_and_doi", lambda *_: None)
    monkeypatch.setattr(
        worker,
        "glean_quick_add",
        lambda *args: add_calls.append(args) or ("Bastian2021Radiozenith", True),
    )
    monkeypatch.setattr(worker, "glean_get_pages", lambda *_: "")
    monkeypatch.setattr(worker, "glean_clear_fields", lambda *_, **__: True)
    monkeypatch.setattr(worker, "_glean_main_attachment_path", lambda *_: None)
    monkeypatch.setattr(worker, "_check_supersession", lambda *_, **__: None)
    monkeypatch.setattr(worker, "log", lambda *_, **__: None)
    monkeypatch.setattr(worker.pdf_backlog, "tried_for", lambda **__: [])

    outcome = worker._process_verified_paper(
        worker.Paper(
            title="Radio-Zenith Interferometry",
            authors_line="Bastian, Blossom Treesa",
            publisher_url="https://doi.org/10.1109/IGARSS47720.2021.9553249",
        ),
        "10.1109/IGARSS47720.2021.9553249",
        "identifier",
        set(),
        False,
        None,
        apply_work_type_blacklist=False,
    )

    assert outcome.status == "added"
    assert add_calls == [
        ("10.1109/IGARSS47720.2021.9553249", "Radio-Zenith Interferometry")
    ]


def test_explicit_add_does_not_treat_work_type_skip_as_success():
    outcome = worker.EmailOutcome(
        message_id=None,
        eml_path="<cli add>",
        subject="CLI add",
        paper_outcomes=[
            worker.PaperOutcome(
                worker.Paper(
                    title="Proceedings paper",
                    authors_line="Bastian",
                    publisher_url="https://doi.org/10.1109/x",
                ),
                "skipped_work_type",
                doi="10.1109/x",
                detail="conference/proceedings work type: proceedings-article",
            )
        ],
    )

    assert outcome.all_clean is True
    assert worker._explicit_add_succeeded(outcome) is False


def test_process_verified_paper_allows_book_chapter_work_type(
    monkeypatch,
    tmp_path: Path,
):
    attached = tmp_path / "Chapter.pdf"
    attached.write_bytes(b"%PDF-1.4\nfake\n")
    add_calls = []

    monkeypatch.setattr(
        worker,
        "crossref_metadata",
        lambda doi: {
            "type": "book-chapter",
            "title": "Useful chapter",
            "authors": "Author, Ada",
            "journal": "Edited Volume",
        },
    )
    monkeypatch.setattr(worker, "glean_find_by_title_and_doi", lambda *_: None)
    monkeypatch.setattr(
        worker,
        "glean_quick_add",
        lambda *args: add_calls.append(args) or ("Author2026Useful", True),
    )
    monkeypatch.setattr(worker, "glean_get_pages", lambda *_: "")
    monkeypatch.setattr(worker, "glean_clear_fields", lambda *_, **__: True)
    monkeypatch.setattr(worker, "_glean_main_attachment_path", lambda *_: str(attached))
    monkeypatch.setattr(worker, "_check_supersession", lambda *_, **__: None)
    monkeypatch.setattr(worker, "log", lambda *_, **__: None)

    outcome = worker._process_verified_paper(
        worker.Paper(
            title="Useful chapter",
            authors_line="Author, Ada",
            publisher_url="https://doi.org/10.1000/chapter",
        ),
        "10.1000/chapter",
        "test",
        set(),
        False,
        None,
    )

    assert outcome.status == "added"
    assert add_calls == [("10.1000/chapter", "Useful chapter")]


def test_process_verified_paper_skips_fetch_when_glean_add_attached_pdf(
    monkeypatch,
    tmp_path: Path,
):
    attached = tmp_path / "Berkes.pdf"
    attached.write_bytes(b"%PDF-1.4\nfake\n")

    monkeypatch.setattr(worker, "glean_find_by_title_and_doi", lambda *_: None)
    monkeypatch.setattr(worker, "glean_quick_add", lambda *_: ("Berkes2017Situ", True))
    monkeypatch.setattr(worker, "glean_get_pages", lambda *_: "")
    monkeypatch.setattr(worker, "glean_clear_fields", lambda *_, **__: True)
    monkeypatch.setattr(worker, "_glean_main_attachment_path", lambda *_: str(attached))
    monkeypatch.setattr(worker, "_check_supersession", lambda *_, **__: None)
    monkeypatch.setattr(worker, "log", lambda *_, **__: None)

    def fail_fetch(*_, **__):
        raise AssertionError("worker should not fetch when glean add already attached")

    monkeypatch.setattr(worker, "fetch_pdf", fail_fetch)

    outcome = worker._process_verified_paper(
        worker.Paper(
            title="In situ temperature measurements",
            authors_line="Berkes, Florian",
            publisher_url="https://doi.org/10.5194/acp-17-12495-2017",
        ),
        "10.5194/acp-17-12495-2017",
        "test",
        set(),
        False,
        None,
    )

    assert outcome.status == "added"
    assert outcome.pdf_filename == "Berkes.pdf"
    assert outcome.pdf_tried == []


def test_process_verified_paper_no_refetch_when_glean_add_queued_backlog(
    monkeypatch,
):
    """quick_add path: `glean add` already fetched-or-queued. When it failed
    to attach, worker must NOT re-fetch; it surfaces the tried candidates from
    the backlog entry `glean add` wrote."""
    monkeypatch.setattr(worker, "glean_find_by_title_and_doi", lambda *_: None)
    monkeypatch.setattr(worker, "glean_quick_add", lambda *_: ("Smith2024Fresh", True))
    monkeypatch.setattr(worker, "glean_get_pages", lambda *_: "")
    monkeypatch.setattr(worker, "glean_clear_fields", lambda *_, **__: True)
    monkeypatch.setattr(worker, "_glean_main_attachment_path", lambda *_: None)
    monkeypatch.setattr(worker, "_check_supersession", lambda *_, **__: None)
    monkeypatch.setattr(worker, "log", lambda *_, **__: None)
    monkeypatch.setattr(
        worker.pdf_backlog, "tried_for",
        lambda **__: ["doi.org-meta", "unpaywall"],
    )

    def fail_fetch(*_, **__):
        raise AssertionError("worker should not re-fetch on the quick_add path")

    monkeypatch.setattr(worker, "fetch_pdf", fail_fetch)

    outcome = worker._process_verified_paper(
        worker.Paper(
            title="A fresh paper",
            authors_line="Smith, Jane",
            publisher_url="https://doi.org/10.1000/fresh",
        ),
        "10.1000/fresh",
        "test",
        set(),
        False,
        None,
    )

    assert outcome.status == "added"
    assert outcome.pdf_filename is None
    assert outcome.pdf_tried == ["doi.org-meta", "unpaywall"]


def test_process_verified_paper_clears_backlog_when_new_duplicate_is_dropped(
    monkeypatch,
):
    """When `glean add` queues a PDF backlog entry, a later duplicate drop
    deletes that new Glean record. The backlog entry must go too or the
    backfill worker retries a citekey that no longer exists."""
    removed = []

    monkeypatch.setattr(worker, "glean_find_by_title_and_doi", lambda *_: None)
    monkeypatch.setattr(
        worker,
        "glean_quick_add",
        lambda *_: ("Wang2026Mechanisms", True),
    )
    monkeypatch.setattr(worker, "glean_get_pages", lambda *_: "")
    monkeypatch.setattr(worker, "glean_clear_fields", lambda *_, **__: True)
    monkeypatch.setattr(worker, "_glean_main_attachment_path", lambda *_: None)
    monkeypatch.setattr(
        worker,
        "_check_supersession",
        lambda *_, **__: "dropped (existing duplicate id=Huang2024Arctic)",
    )
    monkeypatch.setattr(
        worker.pdf_backlog,
        "tried_for",
        lambda **__: ["ams-xml-to-pdf"],
    )
    monkeypatch.setattr(
        worker.pdf_backlog,
        "remove",
        lambda identifier: removed.append(identifier) or True,
    )
    monkeypatch.setattr(worker, "log", lambda *_, **__: None)

    outcome = worker._process_verified_paper(
        worker.Paper(
            title=(
                "Mechanisms Driving CO2 Instantaneous Radiative Forcing "
                "Enhancement in Warmer Climates"
            ),
            authors_line="Wang, Jane",
            publisher_url="https://doi.org/10.1175/JCLI-D-25-0569.1",
        ),
        "10.1175/JCLI-D-25-0569.1",
        "test",
        set(),
        False,
        None,
    )

    assert outcome.status == "added"
    assert outcome.supersession == "dropped (existing duplicate id=Huang2024Arctic)"
    assert "10.1175/JCLI-D-25-0569.1" in removed


def test_digest_does_not_requeue_pdf_backlog_for_dropped_supersession(monkeypatch):
    backlog_adds = []
    digest_events = []

    monkeypatch.setattr(worker.digest_state, "append", lambda **kwargs: digest_events.append(kwargs))
    monkeypatch.setattr(worker.pdf_backlog, "citekey_for_doi", lambda doi: "")
    monkeypatch.setattr(
        worker.pdf_backlog,
        "add",
        lambda doi, **kwargs: backlog_adds.append((doi, kwargs)),
    )

    outcome = worker.EmailOutcome(
        message_id="msg-1",
        eml_path="<test>",
        subject="Scholar",
        paper_outcomes=[
            worker.PaperOutcome(
                worker.Paper(
                    title="Stationary Rossby-wave propagation in a baroclinic atmosphere",
                    authors_line="Ambrizzi, Tercio; Hoskins, Brian J",
                    publisher_url="https://doi.org/10.1256/smsqj.54006",
                ),
                "added",
                doi="10.1256/smsqj.54006",
                pdf_filename=None,
                pdf_tried=["no-candidates"],
                supersession="dropped (existing duplicate id=Hoskins1997Stationary)",
            )
        ],
    )

    worker._emit_digest_events([outcome])

    assert digest_events
    assert backlog_adds == []


def test_process_verified_paper_manual_add_still_fetches(monkeypatch):
    """manual_add (review-queue fallback) bypasses `glean add`, which never
    fetches a PDF — so worker must still fetch inline on that path."""
    calls = []

    monkeypatch.setattr(worker, "glean_find_by_title_and_doi", lambda *_: None)
    monkeypatch.setattr(worker, "glean_manual_add", lambda *_, **__: ("Smith2024Fresh", True))
    monkeypatch.setattr(worker, "glean_get_pages", lambda *_: "")
    monkeypatch.setattr(worker, "glean_clear_fields", lambda *_, **__: True)
    monkeypatch.setattr(worker, "_glean_main_attachment_path", lambda *_: None)
    monkeypatch.setattr(worker, "glean_get_title", lambda *_: "A fresh paper")
    monkeypatch.setattr(worker, "glean_set_attachment", lambda *_, **__: True)
    monkeypatch.setattr(worker, "_check_supersession", lambda *_, **__: None)
    monkeypatch.setattr(worker, "log", lambda *_, **__: None)

    def fake_fetch(*_, **__):
        calls.append(True)
        return types.SimpleNamespace(
            filename="Smith.pdf", tried=["publisher"],
            candidate_label="publisher", reason="",
        )

    monkeypatch.setattr(worker, "fetch_pdf", fake_fetch)

    outcome = worker._process_verified_paper(
        worker.Paper(
            title="A fresh paper",
            authors_line="Smith, Jane",
            publisher_url="https://doi.org/10.1000/fresh",
        ),
        "10.1000/fresh",
        "review-queue",
        set(),
        False,
        None,
        manual_meta={"year": 2024, "journal": "", "url": ""},
    )

    assert calls == [True]  # inline fetch happened
    assert outcome.status == "added"
    assert outcome.pdf_filename == "Smith.pdf"
    assert outcome.pdf_tried == ["publisher"]


def test_run_add_keeps_known_doi_when_landing_url_is_unparsed(monkeypatch):
    """Legacy AMS landing URLs carry :443 and a SICI slug. The DOI is already
    known from the identifier, so the add must not re-parse that URL."""
    seen = {}
    landing = (
        "https://journals.ametsoc.org:443/view/journals/mwre/94/9/"
        "1520-0493_1966_094_0543_napcot_2_3_co_2.xml"
    )

    monkeypatch.setattr(worker, "normalize_identifier", lambda _s: "10.1175/legacy")
    monkeypatch.setattr(
        worker,
        "crossref_metadata",
        lambda _doi: {"title": "Legacy paper", "authors": "Namias, Jerome"},
    )
    monkeypatch.setattr(worker, "resolve_ams_landing_url", lambda _doi: landing)
    monkeypatch.setattr(worker, "log", lambda *_a, **_k: None)
    monkeypatch.setattr(worker, "_emit_digest_events", lambda *_a, **_k: None)
    monkeypatch.setattr(worker, "_maybe_regen_inventory", lambda *_a, **_k: None)
    monkeypatch.setattr(worker, "_report", lambda *_a, **_k: None)

    def fail_resolve(_paper):
        raise AssertionError("landing URL must not be re-resolved")

    monkeypatch.setattr(worker, "resolve_doi", fail_resolve)

    def fake_verified(paper, doi, method, added, dry_run, fetcher, manual_meta=None, **kwargs):
        seen["doi"] = doi
        seen["method"] = method
        seen["url"] = paper.publisher_url
        seen["added"] = added
        seen["dry_run"] = dry_run
        seen["apply_work_type_blacklist"] = kwargs.get("apply_work_type_blacklist")
        return worker.PaperOutcome(paper, "added", doi=doi, method=method)

    monkeypatch.setattr(worker, "_process_verified_paper", fake_verified)

    worker.run_add("10.1175/legacy", dry_run=True)

    assert seen == {
        "doi": "10.1175/legacy",
        "method": "identifier",
        "url": landing,
        "added": set(),
        "dry_run": True,
        "apply_work_type_blacklist": False,
    }
