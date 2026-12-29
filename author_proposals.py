"""Identify authors who keep showing up as first author on user-accepted
maybes, and propose adding them to interests_context.md's follow list.

We deliberately count only the FIRST author of each accepted paper.
Co-authorship gets too noisy on big-author papers (E3SM v3 alone would
add 20 names per accept), and lead authorship is the strongest signal
that "this person's work consistently lands in your save bucket."

Public surface:
  pending(threshold=3)  -> list[dict] for the backlog page
  count(threshold=3)    -> int (cheap stat)
  follow(author)        -> append to interests_context.md follow list
  dismiss(author)       -> add to dismissed set, won't be re-proposed

State files:
  decisions.jsonl       -> input (read-only here)
  interests_context.md  -> mutated by follow()
  author_proposals.json -> {dismissed: [...], updated_at: ts}
"""
from __future__ import annotations

import json
import re
import unicodedata
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from io_lock import atomic_replace, exclusive_file_lock

TOOL_DIR = Path(__file__).parent
DECISIONS_PATH = TOOL_DIR / 'decisions.jsonl'
INTERESTS_CONTEXT_PATH = TOOL_DIR / 'interests_context.md'
PROPOSALS_PATH = TOOL_DIR / 'author_proposals.json'

DEFAULT_THRESHOLD = 3

# Section headers in interests_context.md that contain followed-author
# bullet lists. Both legacy and new headers are recognized so the rename
# can land independently of this module.
_FOLLOW_SECTION_HEADERS = (
    '## Researchers whose work I follow closely',
    '### Other researchers I follow',
    '### Other researchers whose work I find inspiring',
)

# When follow() inserts a new name, prefer these headers in this order.
_INSERT_TARGET_HEADERS = (
    '### Other researchers I follow',
    '### Other researchers whose work I find inspiring',
)


def _normalize(name: str) -> str:
    """NFKC + collapse whitespace + casefold so 'Gerrit Lohmann' matches
    'gerrit  lohmann' and 'Gerrit Lohmann ' but NOT 'G. Lohmann'."""
    if not name:
        return ''
    s = unicodedata.normalize('NFKC', name).strip()
    s = re.sub(r'\s+', ' ', s)
    return s.casefold()


def _existing_followed_authors() -> set[str]:
    """Set of normalized names already in either follow section. Used
    to filter the proposal list — no point proposing someone you
    already follow."""
    if not INTERESTS_CONTEXT_PATH.exists():
        return set()
    text = INTERESTS_CONTEXT_PATH.read_text()
    out: set[str] = set()
    in_section = False
    for line in text.splitlines():
        if any(line.startswith(h) for h in _FOLLOW_SECTION_HEADERS):
            in_section = True
            continue
        # Any new H2 ends a section. H3 ends only if we entered via H2.
        if in_section and (line.startswith('## ') or line.startswith('### ')):
            in_section = False
            continue
        if in_section and line.startswith('- '):
            entry = line[2:].strip()
            # Bold form: "**Name**" or "**Name** (note)"
            m = re.match(r'\*\*([^*]+)\*\*', entry)
            if m:
                entry = m.group(1).strip()
            # Trailing parenthetical annotations
            entry = re.sub(r'\s*\(.+?\)\s*$', '', entry).strip()
            if entry:
                out.add(_normalize(entry))
    return out


def _load_state() -> dict:
    if not PROPOSALS_PATH.exists():
        return {'dismissed': []}
    try:
        return json.loads(PROPOSALS_PATH.read_text())
    except Exception:
        return {'dismissed': []}


def _save_state(state: dict) -> None:
    state['updated_at'] = datetime.now(timezone.utc).strftime(
        '%Y-%m-%dT%H:%M:%SZ'
    )
    payload = json.dumps(state, indent=2, ensure_ascii=False)
    def writer(tmp):
        Path(tmp).write_text(payload)
    atomic_replace(PROPOSALS_PATH, writer)


def _dismissed_set() -> set[str]:
    return {_normalize(a) for a in _load_state().get('dismissed', [])}


def pending(threshold: int = DEFAULT_THRESHOLD) -> list[dict]:
    """Return authors meeting the threshold who aren't already followed
    or dismissed. Sorted by descending count, then by name."""
    if not DECISIONS_PATH.exists():
        return []
    accepts: dict[str, dict] = defaultdict(
        lambda: {'count': 0, 'samples': [], 'display': ''}
    )
    with open(DECISIONS_PATH) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if rec.get('user') != 'save':
                continue
            first = (rec.get('first_author') or '').strip()
            if not first:
                continue
            key = _normalize(first)
            agg = accepts[key]
            agg['count'] += 1
            if not agg['display']:
                agg['display'] = first
            if len(agg['samples']) < 3:
                agg['samples'].append({
                    'doi': rec.get('doi', ''),
                    'title': rec.get('title', ''),
                })
    followed = _existing_followed_authors()
    dismissed = _dismissed_set()
    out: list[dict] = []
    for key, agg in accepts.items():
        if agg['count'] < threshold:
            continue
        if key in followed or key in dismissed:
            continue
        out.append({
            'author': agg['display'],
            'count': agg['count'],
            'samples': agg['samples'],
        })
    out.sort(key=lambda d: (-d['count'], d['author'].casefold()))
    return out


def count(threshold: int = DEFAULT_THRESHOLD) -> int:
    return len(pending(threshold))


def dismiss(author: str) -> bool:
    """Record that the user said no to this author. Future proposal
    sweeps will skip them."""
    if not author:
        return False
    with exclusive_file_lock(PROPOSALS_PATH):
        state = _load_state()
        dismissed = state.get('dismissed', [])
        target = _normalize(author)
        if any(_normalize(a) == target for a in dismissed):
            return False
        dismissed.append(author)
        state['dismissed'] = dismissed
        _save_state(state)
        return True


def follow(author: str) -> bool:
    """Append the author as a new bullet at the bottom of the
    'Other researchers I follow' (or legacy 'inspiring') section in
    interests_context.md. Atomic via temp + rename."""
    if not author or not INTERESTS_CONTEXT_PATH.exists():
        return False
    with exclusive_file_lock(INTERESTS_CONTEXT_PATH):
        return _follow_unlocked(author)


def _follow_unlocked(author: str) -> bool:
    text = INTERESTS_CONTEXT_PATH.read_text()
    if _normalize(author) in _existing_followed_authors():
        return True
    section_pos = -1
    for h in _INSERT_TARGET_HEADERS:
        section_pos = text.find(h)
        if section_pos >= 0:
            break
    if section_pos < 0:
        return False
    rest = text[section_pos:]
    next_h2 = re.search(r'\n## ', rest)
    section_end = (section_pos + next_h2.start()) if next_h2 else len(text)
    section_text = text[section_pos:section_end]

    # Append the new bullet as the LAST item before the trailing blank
    # lines. Matches the de-facto pattern in the existing list (most
    # recently-added names are at the bottom, not maintained in alpha
    # order).
    section_lines = section_text.rstrip('\n').splitlines()
    section_lines.append(f'- {author}')
    new_section = '\n'.join(section_lines) + '\n\n'
    new_text = text[:section_pos] + new_section + text[section_end:]

    def writer(tmp):
        Path(tmp).write_text(new_text)
    atomic_replace(INTERESTS_CONTEXT_PATH, writer)
    return True
