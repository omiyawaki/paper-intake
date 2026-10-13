from __future__ import annotations

import tempfile
from pathlib import Path
from subprocess import CompletedProcess

import decisions
import pdf_backlog_server
import review_queue


def _handler() -> pdf_backlog_server.Handler:
    handler = object.__new__(pdf_backlog_server.Handler)
    handler.client_address = ("test-client", 0)
    return handler


def test_review_skip_reports_removed_terminal_status():
    old_queue_path = review_queue.QUEUE_PATH
    old_decisions_path = decisions.DECISIONS_PATH
    with tempfile.TemporaryDirectory() as tmp:
        queue = Path(tmp) / "review_queue.md"
        decision_log = Path(tmp) / "decisions.jsonl"
        review_queue.QUEUE_PATH = queue
        decisions.DECISIONS_PATH = str(decision_log)
        queue.write_text(
            """
## Remove

- **DOI**: `10.1/REMOVE` - <https://doi.org/10.1/REMOVE>
- **Authors**: Ada Lovelace
- **Journal**: Journal of Tests
- **Verdict**: maybe (medium) - 2026-05-17 12:00 UTC
- **Reasoning**: Worth a look.

To accept: `paper-intake add "10.1/REMOVE"`
"""
        )
        try:
            body = _handler()._review_action_skip("https://doi.org/10.1/remove/")

            assert body["ok"] is True
            assert body["review_status"] == "removed"
            assert body["removed_from_queue"] is True
            assert body["decision_logged"] is True
        finally:
            review_queue.QUEUE_PATH = old_queue_path
            decisions.DECISIONS_PATH = old_decisions_path


def test_review_skip_rejects_missing_undecided_doi():
    old_queue_path = review_queue.QUEUE_PATH
    old_decisions_path = decisions.DECISIONS_PATH
    with tempfile.TemporaryDirectory() as tmp:
        queue = Path(tmp) / "review_queue.md"
        decision_log = Path(tmp) / "decisions.jsonl"
        review_queue.QUEUE_PATH = queue
        decisions.DECISIONS_PATH = str(decision_log)
        queue.write_text("")
        decision_log.write_text("")
        try:
            body = _handler()._review_action_skip("10.1/MISSING")

            assert body["ok"] is False
            assert body["review_status"] == "not_found"
            assert body["removed_from_queue"] is False
            assert body["decision_logged"] is False
        finally:
            review_queue.QUEUE_PATH = old_queue_path
            decisions.DECISIONS_PATH = old_decisions_path


def test_review_add_allows_direct_add_when_queue_entry_is_not_required(monkeypatch):
    old_queue_path = review_queue.QUEUE_PATH
    old_decisions_path = decisions.DECISIONS_PATH
    with tempfile.TemporaryDirectory() as tmp:
        queue = Path(tmp) / "review_queue.md"
        decision_log = Path(tmp) / "decisions.jsonl"
        review_queue.QUEUE_PATH = queue
        decisions.DECISIONS_PATH = str(decision_log)
        queue.write_text("")
        decision_log.write_text("")

        def fake_run(*args, **kwargs):
            return CompletedProcess(args=args[0], returncode=0, stdout="added", stderr="")

        events = []
        monkeypatch.setattr(pdf_backlog_server.subprocess, "run", fake_run)
        monkeypatch.setattr(pdf_backlog_server, "_sse_broadcast", events.append)
        try:
            body = _handler()._review_action_add(
                "10.1/DIRECT",
                require_queue_entry=False,
            )

            assert body["ok"] is True
            assert body["review_status"] == "not_queued_added"
            assert body["removed_from_queue"] is False
            assert body["decision_logged"] is False
            assert events == ["library-changed"]
        finally:
            review_queue.QUEUE_PATH = old_queue_path
            decisions.DECISIONS_PATH = old_decisions_path
