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


if __name__ == "__main__":
    unittest.main()
