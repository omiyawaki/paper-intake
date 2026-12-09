# paper-intake

An automated intake pipeline for academic papers. It watches Google Scholar
alert emails and journal RSS feeds, uses an LLM relevance filter to decide
what is worth keeping, resolves each paper to a DOI, and adds it to a
[glean](https://github.com/omiyawaki/glean) library with its PDF.

## Why

I built it because keeping up with the literature meant triaging dozens of
alert emails and feed items by hand every week. The pipeline does the
resolving, de-duplication and fetching, and leaves only the borderline
decisions for a person.

## How it works

```
Scholar alert emails (IMAP) --\
Journal RSS/Atom feeds -------+--> relevance filter --> resolver --> glean add --> PDF fetch
Manual: DOI / arXiv ID / URL -/        (save/maybe/skip)  (DOI + Crossref)
```

1. **Sources.** `mail_imap.py` reads Scholar alerts directly over IMAP.
   `custom_poller.py` polls the feeds in `feeds.json` with conditional GET
   and a per-feed cadence learned over time (`cadence.py`).
2. **Relevance filter.** `relevance_filter.py` asks an LLM to classify each
   item as `save`, `maybe` or `skip`, given a topic profile
   (`interests.md`, regenerated from the library by `build_interests.py`)
   and a hand-written preference file (`interests_context.md`). Several
   backends can vote; ties demote to `maybe`. Decisions on `maybe` items are
   recorded (`decisions.py`) and replayed as few-shot examples later.
   `eval_filter.py` scores the filter against a labeled set.
3. **Resolver.** `resolver.py` extracts and normalizes DOIs and arXiv IDs
   from messy alert text and verifies them against Crossref. If Crossref is
   temporarily unavailable the item goes to a retry queue with exponential
   backoff instead of being dropped (`retry_queue.py`).
4. **Add and de-duplicate.** `worker.py` checks the library for duplicates,
   adds the record, merges preprints into their journal versions
   (`supersession.py`) and regenerates the publisher inventory.
5. **PDF acquisition.** `pdf_fetch.py` drives headless Chromium against
   publisher pages. Papers that cannot be fetched go to a backlog served by
   `pdf_backlog_server.py` and shown in the glean-mac app.
6. **Digest.** `digest.py` emails a periodic summary of what was added and
   what needs attention.

## Layout

```
worker.py            core add pipeline
resolver.py          DOI extraction, normalization, Crossref metadata
relevance_filter.py  LLM classifier with consensus voting
custom_poller.py     RSS/Atom poller with conditional GET
cadence.py           per-feed poll cadence learning
pdf_fetch.py         headless-Chromium PDF acquisition
pdf_backlog*.py      backlog store and HTTP API
supersession.py      preprint -> journal version merging
retry_queue.py       delayed re-check queue
digest.py            email digest
eval_filter.py       evaluation harness for the filter
install/             launchd job definitions
test_*.py            pytest suite (no live network)
```

## Run

This is a personal tool and it assumes a particular environment: a shared Pixi Python
environment, macOS launchd jobs, and a glean library. To try the pieces:

```bash
pip install pytest feedparser httpx playwright   # plus the packages imported by each module
python worker.py --add 10.1000/example-doi        # add one paper by DOI, arXiv ID or URL
python eval_filter.py --help                       # evaluate the relevance filter
```

`SETUP.md` has the full setup, including the mail account, the LLM CLI and
the launchd installation. Several scripts contain absolute paths that need
editing on another machine, and the test suite expects the same shared
environment.

## License

Suggested: MIT. Not yet applied; add a `LICENSE` file when this is made public.
