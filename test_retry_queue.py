"""Tests for the retry queue + watchlist phase machine.

Exercises retry_queue in isolation by pointing its file constants at a
tmp dir, so we don't touch real intake state. The exact times we'd wait
for in production (1h, 7d, 6mo) are too long for tests, so we manipulate
first_seen / next_retry directly.
"""
from __future__ import annotations

import os
import sys
import time
import unittest
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import retry_queue


class TestRetryQueuePhases(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig = (
            retry_queue.QUEUE_PATH,
            retry_queue.INVESTIGATE_PATH,
            retry_queue.MANUAL_PATH,
            retry_queue.LEGACY_GAVEUP_PATH,
        )
        retry_queue.QUEUE_PATH = os.path.join(self.tmp, 'pending_verify.json')
        retry_queue.INVESTIGATE_PATH = os.path.join(
            self.tmp, 'pending_verify_investigate.json')
        retry_queue.MANUAL_PATH = os.path.join(
            self.tmp, 'pending_verify_manual.json')
        retry_queue.LEGACY_GAVEUP_PATH = os.path.join(
            self.tmp, 'pending_verify_gaveup.json')

    def tearDown(self):
        (retry_queue.QUEUE_PATH,
         retry_queue.INVESTIGATE_PATH,
         retry_queue.MANUAL_PATH,
         retry_queue.LEGACY_GAVEUP_PATH) = self._orig
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _enqueue(self, key='m1', doi='10.1/foo'):
        return retry_queue.enqueue(
            message_id=key, doi=doi, method='url:test',
            title='Test Paper', authors_line='A Author',
            publisher_url='https://example.com/x',
            alert_author='A Author', subject='A Author',
            reason='initial 404',
        )

    def test_enqueue_starts_in_fast_phase(self):
        e = self._enqueue()
        self.assertEqual(e.retry_count, 0)
        self.assertEqual(retry_queue.phase_of(e), 'fast')
        # next_retry should be ~1h out
        self.assertAlmostEqual(
            e.next_retry - time.time(), retry_queue.RETRY_DELAYS_S[0],
            delta=5)

    def test_fast_phase_uses_existing_schedule(self):
        self._enqueue()
        # Six failures → still in fast on the first five, transitions to
        # watchlist on the sixth.
        for i in range(retry_queue.FAST_RETRY_COUNT - 1):
            phase, entry = retry_queue.reschedule_failure(
                'm1', '10.1/foo', f'fail {i}')
            self.assertEqual(phase, 'fast')
            self.assertEqual(entry.retry_count, i + 1)
        phase, entry = retry_queue.reschedule_failure(
            'm1', '10.1/foo', 'fail final-fast')
        self.assertEqual(phase, 'watchlist')
        self.assertEqual(entry.retry_count, retry_queue.FAST_RETRY_COUNT)

    def test_watchlist_polls_silently_forever_until_investigate_horizon(self):
        self._enqueue()
        # Burn fast retries
        for _ in range(retry_queue.FAST_RETRY_COUNT):
            retry_queue.reschedule_failure('m1', '10.1/foo', 'fail')
        # Several more failures should stay in watchlist phase
        for _ in range(5):
            phase, entry = retry_queue.reschedule_failure(
                'm1', '10.1/foo', 'still 404')
            self.assertEqual(phase, 'watchlist')
            # Watchlist delay is weekly
            self.assertAlmostEqual(
                entry.next_retry - time.time(),
                retry_queue.WATCHLIST_INTERVAL_S,
                delta=5)

    def test_investigate_handoff_at_6_month_mark(self):
        self._enqueue()
        # Backdate first_seen past the investigate horizon
        import json
        with open(retry_queue.QUEUE_PATH) as f:
            data = json.load(f)
        key = list(data.keys())[0]
        data[key]['first_seen'] = (
            time.time() - retry_queue.INVESTIGATE_AFTER_S - 60)
        with open(retry_queue.QUEUE_PATH, 'w') as f:
            json.dump(data, f)

        phase, entry = retry_queue.reschedule_failure(
            'm1', '10.1/foo', 'still 404')
        self.assertEqual(phase, 'investigate')
        # And it should have moved to the investigate file
        inv = retry_queue.all_investigate_entries()
        self.assertEqual(len(inv), 1)
        self.assertEqual(inv[0].doi, '10.1/foo')
        # Removed from the active queue
        self.assertEqual(retry_queue.all_entries(), [])

    def test_investigate_failure_moves_to_manual(self):
        # Seed an investigate entry directly
        self._enqueue()
        import json
        with open(retry_queue.QUEUE_PATH) as f:
            data = json.load(f)
        key = list(data.keys())[0]
        data[key]['first_seen'] = (
            time.time() - retry_queue.INVESTIGATE_AFTER_S - 60)
        with open(retry_queue.QUEUE_PATH, 'w') as f:
            json.dump(data, f)
        retry_queue.reschedule_failure('m1', '10.1/foo', 'still 404')

        entry = retry_queue.reschedule_investigate_failure(
            'm1', '10.1/foo', 'no source matched')
        self.assertIsNotNone(entry)
        self.assertEqual(len(retry_queue.all_manual_entries()), 1)
        self.assertEqual(len(retry_queue.all_investigate_entries()), 0)

    def test_mark_success_removes_from_any_queue(self):
        self._enqueue()
        retry_queue.mark_success('m1', '10.1/foo')
        self.assertEqual(retry_queue.all_entries(), [])
        # Now seed in investigate file and ensure it's also reachable
        import json
        with open(retry_queue.INVESTIGATE_PATH, 'w') as f:
            json.dump({'m2|10.2/bar': {
                'message_id': 'm2', 'doi': '10.2/bar',
                'method': 'url:test', 'title': 't', 'authors_line': '',
                'publisher_url': '', 'alert_author': '', 'subject': '',
                'first_seen': 1.0, 'last_retry': 1.0, 'next_retry': 1.0,
                'retry_count': 7, 'last_reason': '',
            }}, f)
        retry_queue.mark_success('m2', '10.2/bar')
        self.assertEqual(retry_queue.all_investigate_entries(), [])

    def test_migrate_legacy_gaveup(self):
        # Create a legacy gaveup file and confirm migration moves entries
        import json
        with open(retry_queue.LEGACY_GAVEUP_PATH, 'w') as f:
            json.dump({'m3|10.3/baz': {
                'message_id': 'm3', 'doi': '10.3/baz',
                'method': 'url:test', 'title': 'Old', 'authors_line': '',
                'publisher_url': '', 'alert_author': '', 'subject': '',
                'first_seen': 1.0, 'last_retry': 1.0, 'next_retry': 1e10,
                'retry_count': 6, 'last_reason': 'gave up',
            }}, f)
        moved = retry_queue.migrate_legacy_gaveup()
        self.assertEqual(moved, 1)
        self.assertFalse(os.path.exists(retry_queue.LEGACY_GAVEUP_PATH))
        inv = retry_queue.all_investigate_entries()
        self.assertEqual(len(inv), 1)
        # next_retry should be ~now so the next investigate sweep picks it up
        self.assertAlmostEqual(inv[0].next_retry, time.time(), delta=5)

    def test_migrate_legacy_gaveup_idempotent(self):
        moved1 = retry_queue.migrate_legacy_gaveup()
        moved2 = retry_queue.migrate_legacy_gaveup()
        self.assertEqual(moved1, 0)
        self.assertEqual(moved2, 0)


class TestDoiFormatSuffixStrip(unittest.TestCase):
    def test_strips_known_format_suffixes(self):
        from resolver import _strip_doi_format_suffix
        cases = [
            ('10.1515/zna-2026-0041/html', '10.1515/zna-2026-0041'),
            ('10.1175/JCLI-D-25-0001/pdf', '10.1175/JCLI-D-25-0001'),
            ('10.5194/acp-2026-1/full', '10.5194/acp-2026-1'),
            ('10.1029/2025GL118822', '10.1029/2025GL118822'),
            ('', ''),
        ]
        for inp, want in cases:
            self.assertEqual(_strip_doi_format_suffix(inp), want, inp)

    def test_nature_url_pattern_keeps_trailing_letter(self):
        from resolver import doi_from_url
        # The trailing -y / -z / -x on Nature s41xxx DOIs was being dropped.
        # See publishers.json notes for context.
        cases = [
            ('https://www.nature.com/articles/s41586-026-10474-y',
             '10.1038/s41586-026-10474-y'),
            ('https://www.nature.com/articles/s41598-026-49505-z',
             '10.1038/s41598-026-49505-z'),
            ('https://www.nature.com/articles/s43247-026-03484-1',
             '10.1038/s43247-026-03484-1'),
            ('https://www.nature.com/articles/nature03284',
             '10.1038/nature03284'),
        ]
        for url, want in cases:
            doi, _, _ = doi_from_url(url)
            self.assertEqual(doi, want, url)


if __name__ == '__main__':
    unittest.main()
