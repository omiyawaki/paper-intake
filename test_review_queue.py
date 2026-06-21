from __future__ import annotations

import textwrap
import tempfile
import unittest
from pathlib import Path

import review_queue


def _entry(title: str, doi: str) -> str:
    return textwrap.dedent(
        f"""
        ## {title}

        - **DOI**: `{doi}` — <https://doi.org/{doi}>
        - **Authors**: Ada Lovelace
        - **Journal**: Journal of Tests
        - **Verdict**: maybe (medium) — 2026-05-17 12:00 UTC
        - **Reasoning**: Worth a look.

        To accept: `python3 ~/tools/paper_intake/worker.py --add "{doi}"`
        """
    )


class ReviewQueueReconcileTests(unittest.TestCase):
    def test_canonicalize_doi_strips_url_wrapper_and_trailing_punctuation(self):
        self.assertEqual(
            review_queue.canonicalize_doi(
                " <https://doi.org/10.1175/JCLI-D-25-0416.1/>. "
            ),
            "10.1175/jcli-d-25-0416.1",
        )
        self.assertEqual(
            review_queue.canonicalize_doi(
                "http://dx.doi.org/10.1029/2026GL122625"
            ),
            "10.1029/2026gl122625",
        )

    def test_reconcile_dedupes_and_drops_known_dois(self):
        old_queue_path = review_queue.QUEUE_PATH
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "review_queue.md"
            review_queue.QUEUE_PATH = queue
            try:
                queue.write_text(
                    _entry("Keep first", "10.1/KEEP")
                    + _entry("Drop duplicate", "10.1/keep")
                    + _entry("Already in library", "10.2/LIBRARY")
                    + _entry("Already decided", "10.3/DECIDED")
                    + _entry("Keep second", "10.4/KEEP")
                )

                stats = review_queue.reconcile(
                    library_dois={"10.2/library"},
                    decision_dois={"10.3/decided"},
                )

                self.assertEqual(
                    stats,
                    {
                        "kept": 2,
                        "removed": 3,
                        "removed_duplicates": 1,
                        "removed_library": 1,
                        "removed_decided": 1,
                    },
                )
                self.assertEqual(
                    [entry["doi"] for entry in review_queue.parse()],
                    ["10.1/KEEP", "10.4/KEEP"],
                )
                text = queue.read_text()
                self.assertNotIn("Drop duplicate", text)
                self.assertNotIn("Already in library", text)
                self.assertNotIn("Already decided", text)
            finally:
                review_queue.QUEUE_PATH = old_queue_path

    def test_reconcile_uses_canonical_dois_for_known_rows(self):
        old_queue_path = review_queue.QUEUE_PATH
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "review_queue.md"
            review_queue.QUEUE_PATH = queue
            try:
                queue.write_text(
                    _entry("Already in library", "https://doi.org/10.2/LIBRARY/")
                    + _entry("Already decided", "HTTP://DX.DOI.ORG/10.3/DECIDED.")
                    + _entry("Keep", "10.4/KEEP")
                )

                stats = review_queue.reconcile(
                    library_dois={"10.2/library"},
                    decision_dois={"https://doi.org/10.3/decided"},
                )

                self.assertEqual(stats["removed_library"], 1)
                self.assertEqual(stats["removed_decided"], 1)
                self.assertEqual(
                    [entry["doi"] for entry in review_queue.parse()],
                    ["10.4/KEEP"],
                )
            finally:
                review_queue.QUEUE_PATH = old_queue_path

    def test_remove_by_doi_returns_terminal_status_for_canonical_match(self):
        old_queue_path = review_queue.QUEUE_PATH
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "review_queue.md"
            review_queue.QUEUE_PATH = queue
            try:
                queue.write_text(_entry("Remove", "10.1/REMOVE"))

                result = review_queue.remove_by_doi("https://doi.org/10.1/remove/")

                self.assertEqual(result["status"], "removed")
                self.assertTrue(result["removed"])
                self.assertEqual(result["matched_doi"], "10.1/REMOVE")
                self.assertEqual(review_queue.parse(), [])
            finally:
                review_queue.QUEUE_PATH = old_queue_path

    def test_remove_by_doi_reports_already_decided_when_missing_from_queue(self):
        old_queue_path = review_queue.QUEUE_PATH
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "review_queue.md"
            review_queue.QUEUE_PATH = queue
            try:
                queue.write_text("")

                result = review_queue.remove_by_doi(
                    "https://doi.org/10.1/DECIDED/",
                    decision_dois={"10.1/decided"},
                    library_dois=set(),
                )

                self.assertEqual(result["status"], "already_decided")
                self.assertFalse(result["removed"])
            finally:
                review_queue.QUEUE_PATH = old_queue_path


if __name__ == "__main__":
    unittest.main()
