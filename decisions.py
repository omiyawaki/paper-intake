"""User-decision capture for the relevance filter's continuous learning loop.

When the filter classifies a paper as `maybe`, the user later accepts (via
`worker.py --add <doi>`) or rejects (via `decisions.py reject <doi>`).
Both actions append a structured record to `decisions.jsonl`.

The filter reads the most recent N decisions and injects them as few-shot
examples in its prompt, so its judgments shift over time toward the user's
actual preferences.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from typing import Optional

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
DECISIONS_PATH = os.path.join(TOOL_DIR, 'decisions.jsonl')
NNW_PROCESSED_PATH = os.path.join(TOOL_DIR, 'nnw_processed.json')


def log_decision(doi: str, user_decision: str, *, title: str = '',
                 filter_decision: str = '', filter_reason: str = '',
                 source: str = '', authors: str = ''):
    """Append a (doi, user_verdict) record to decisions.jsonl.

    `authors` is the comma-separated author string from the review
    queue / RSS feed. We also extract the first author into its own
    `first_author` field so the author-proposal loop can count
    lead-authorship signal without re-parsing the full list every time.
    """
    entry = {
        'ts': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'doi': doi,
        'user': user_decision,        # 'save' or 'skip' (user override)
        'filter': filter_decision,    # what filter said before
        'title': title,
        'reason': filter_reason,
        'source': source,             # how decision was captured
    }
    if authors:
        entry['authors'] = authors
        first = authors.split(',')[0].strip()
        if first:
            entry['first_author'] = first
    with open(DECISIONS_PATH, 'a') as f:
        f.write(json.dumps(entry) + '\n')


def load_recent_decisions(n: int = 12) -> list[dict]:
    """Return up to N most recent decisions, newest first."""
    if not os.path.exists(DECISIONS_PATH):
        return []
    with open(DECISIONS_PATH) as f:
        rows = [json.loads(line) for line in f if line.strip()]
    return rows[-n:][::-1]


def lookup_filter_verdict(doi: str) -> Optional[dict]:
    """Find the filter's prior verdict for this DOI in NNW state."""
    if not os.path.exists(NNW_PROCESSED_PATH):
        return None
    with open(NNW_PROCESSED_PATH) as f:
        state = json.load(f)
    doi_lc = doi.lower()
    for art_id, rec in state.get('processed', {}).items():
        if rec.get('doi', '').lower() == doi_lc:
            return rec
    return None


# ---------- CLI ----------

def cmd_reject(args):
    rec = lookup_filter_verdict(args.doi)
    log_decision(
        args.doi,
        user_decision='skip',
        title=(rec or {}).get('title', args.title),
        filter_decision=(rec or {}).get('decision', ''),
        filter_reason=(rec or {}).get('reason', ''),
        source='cli-reject',
    )
    print(f'Recorded reject for {args.doi}')
    if rec:
        print(f'  filter had said: {rec.get("decision")}')


def cmd_accept(args):
    """Capture an explicit accept (separate from the worker --add path which
    captures it automatically). Useful for back-filling decisions on items
    already added to Bookends earlier."""
    rec = lookup_filter_verdict(args.doi)
    log_decision(
        args.doi,
        user_decision='save',
        title=(rec or {}).get('title', args.title),
        filter_decision=(rec or {}).get('decision', ''),
        filter_reason=(rec or {}).get('reason', ''),
        source='cli-accept',
    )
    print(f'Recorded accept for {args.doi}')


def cmd_show(args):
    decs = load_recent_decisions(args.n)
    if not decs:
        print('(no decisions logged yet)')
        return
    for d in decs:
        marker = '✓' if d['user'] == 'save' else '✗'
        flt = f' (filter said {d["filter"]})' if d.get('filter') else ''
        print(f'{marker} {d["ts"][:10]} {d["doi"]:40} → {d["user"]}{flt}')
        if d.get('title'):
            print(f'   {d["title"][:90]}')


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)

    s = sub.add_parser('reject', help='record that a paper was rejected '
                                       '(opposite of worker.py --add)')
    s.add_argument('doi')
    s.add_argument('--title', default='')
    s.set_defaults(func=cmd_reject)

    s = sub.add_parser('accept', help='record an explicit accept '
                                       '(usually captured automatically by worker.py)')
    s.add_argument('doi')
    s.add_argument('--title', default='')
    s.set_defaults(func=cmd_accept)

    s = sub.add_parser('show', help='show recent decisions')
    s.add_argument('-n', type=int, default=20)
    s.set_defaults(func=cmd_show)

    args = ap.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
