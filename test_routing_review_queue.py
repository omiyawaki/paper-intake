from __future__ import annotations

import json
import tempfile
from pathlib import Path

import decisions
import review_queue
import routing
from relevance_filter import PaperMeta, Verdict


def _meta(doi: str) -> PaperMeta:
    return PaperMeta(
        title="Already Decided",
        authors="Ada Lovelace",
        journal="Journal of Tests",
        doi=doi,
    )


def _verdict() -> Verdict:
    return Verdict(decision="maybe", confidence="medium", reason="Worth a look.")


def test_route_maybe_does_not_append_already_decided_doi():
    old_routing_path = routing.REVIEW_QUEUE_PATH
    old_queue_path = review_queue.QUEUE_PATH
    old_decisions_path = decisions.DECISIONS_PATH
    with tempfile.TemporaryDirectory() as tmp:
        queue = Path(tmp) / "review_queue.md"
        decision_log = Path(tmp) / "decisions.jsonl"
        routing.REVIEW_QUEUE_PATH = str(queue)
        review_queue.QUEUE_PATH = queue
        decisions.DECISIONS_PATH = str(decision_log)
        decision_log.write_text(
            json.dumps({"doi": "10.1/decided", "user": "skip"}) + "\n"
        )
        try:
            queued = routing.route_maybe(
                _meta("https://doi.org/10.1/DECIDED/"),
                _verdict(),
                "https://doi.org/10.1/DECIDED",
            )

            assert queued is False
            assert not queue.exists() or queue.read_text() == ""
        finally:
            routing.REVIEW_QUEUE_PATH = old_routing_path
            review_queue.QUEUE_PATH = old_queue_path
            decisions.DECISIONS_PATH = old_decisions_path


def test_route_maybe_does_not_append_duplicate_queue_doi():
    old_routing_path = routing.REVIEW_QUEUE_PATH
    old_queue_path = review_queue.QUEUE_PATH
    old_decisions_path = decisions.DECISIONS_PATH
    with tempfile.TemporaryDirectory() as tmp:
        queue = Path(tmp) / "review_queue.md"
        decision_log = Path(tmp) / "decisions.jsonl"
        routing.REVIEW_QUEUE_PATH = str(queue)
        review_queue.QUEUE_PATH = queue
        decisions.DECISIONS_PATH = str(decision_log)
        decision_log.write_text("")
        queue.write_text(
            """
## Existing

- **DOI**: `10.1/DUPLICATE` - <https://doi.org/10.1/DUPLICATE>
- **Authors**: Ada Lovelace
- **Journal**: Journal of Tests
- **Verdict**: maybe (medium) - 2026-05-17 12:00 UTC
- **Reasoning**: Worth a look.

To accept: `python3 ~/tools/paper_intake/worker.py --add "10.1/DUPLICATE"`
"""
        )
        try:
            queued = routing.route_maybe(_meta("https://doi.org/10.1/duplicate/"), _verdict())

            assert queued is False
            assert queue.read_text().count("## Existing") == 1
        finally:
            routing.REVIEW_QUEUE_PATH = old_routing_path
            review_queue.QUEUE_PATH = old_queue_path
            decisions.DECISIONS_PATH = old_decisions_path
