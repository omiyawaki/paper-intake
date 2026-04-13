"""iCloud IMAP client for paper_intake.

Bypasses Mail.app entirely: connects to imap.mail.me.com over TLS, searches
for unread messages from Google Scholar Alerts, fetches the full RFC 822
source, and moves handled messages to the iCloud 'Deleted Messages' folder.

Credentials: the app-specific password lives in the macOS Keychain under
the `paper_intake.imap` service. See SETUP.md for one-time setup. The
password is NEVER stored in this repo or in logs.

Design principles:
- Connect on demand, close cleanly. Each scan opens a fresh connection.
- Use UID (IMAP message unique id) for identification — it's stable
  within a mailbox, unlike sequence numbers.
- Use MOVE (RFC 6851) for trash; falls back to COPY + \\Deleted + EXPUNGE
  if the server lacks MOVE support (iCloud has it).
"""
from __future__ import annotations

import email
import imaplib
import os
import re
import ssl
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from email import policy
from typing import Iterator, Optional

IMAP_HOST = 'imap.mail.me.com'
IMAP_PORT = 993
IMAP_USER = 'omiyawaki@icloud.com'
TRASH_FOLDER = 'Deleted Messages'  # iCloud's IMAP trash mailbox name

KEYCHAIN_SERVICE = 'paper_intake.imap'
SCHOLAR_SENDER = 'scholaralerts-noreply@google.com'


# ---------- credentials ----------

def _get_app_password() -> str:
    """Fetch the app-specific password from the macOS Keychain.

    Stored with:
      security add-generic-password -s paper_intake.imap \\
          -a <apple-id> -w <16-char-app-password>
    """
    r = subprocess.run(
        ['security', 'find-generic-password',
         '-s', KEYCHAIN_SERVICE, '-a', IMAP_USER, '-w'],
        capture_output=True, text=True,
    )
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError(
            f'App-specific password not found in Keychain.\n'
            f'Run: security add-generic-password -s {KEYCHAIN_SERVICE} '
            f'-a {IMAP_USER} -w "XXXX-XXXX-XXXX-XXXX" -U'
        )
    return r.stdout.strip()


# ---------- connection ----------

@contextmanager
def imap_connect() -> Iterator[imaplib.IMAP4_SSL]:
    """Open an authenticated IMAP connection to iCloud. Caller is
    responsible for selecting a mailbox."""
    pwd = _get_app_password()
    ctx = ssl.create_default_context()
    conn = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, ssl_context=ctx)
    try:
        conn.login(IMAP_USER, pwd)
        yield conn
    finally:
        try:
            conn.logout()
        except Exception:
            pass


# ---------- scan + fetch ----------

@dataclass
class ImapMessage:
    uid: bytes                 # IMAP UID, stable within the mailbox
    message_id: str            # RFC 822 Message-Id header (cross-store stable)
    subject: str
    source: str                # full RFC 822 text


def _imap_search_from(conn: imaplib.IMAP4_SSL, sender: str) -> list[bytes]:
    """All messages from `sender` currently in the selected mailbox.

    We deliberately do NOT filter on UNSEEN — the right "is this handled"
    signal is location, not read-state. After successful processing we
    move the message to Deleted Messages, so anything still in INBOX is
    by definition unhandled (whether the user has opened it in Mail.app
    or not).
    """
    typ, data = conn.uid('SEARCH', None, '(FROM "{}")'.format(sender))
    if typ != 'OK':
        raise RuntimeError(f'IMAP search failed: {typ} {data!r}')
    if not data or not data[0]:
        return []
    return data[0].split()


def _fetch_one(conn: imaplib.IMAP4_SSL, uid: bytes) -> Optional[ImapMessage]:
    # BODY.PEEK[] is the modern alternative to RFC822 and is more reliable
    # on some servers (notably iCloud, which returns an empty FETCH response
    # for plain RFC822 in some configurations). PEEK avoids setting \\Seen.
    typ, data = conn.uid('FETCH', uid, '(BODY.PEEK[])')
    if typ != 'OK' or not data or data[0] is None:
        return None
    # data[0] is a (info, body) tuple for the first item; downstream tuples
    # may include flags / dividers.
    body_bytes = None
    for item in data:
        if isinstance(item, tuple) and len(item) >= 2:
            body_bytes = item[1]
            break
    if not body_bytes:
        return None
    # Parse headers we need
    msg = email.message_from_bytes(body_bytes, policy=policy.default)
    source = body_bytes.decode('utf-8', errors='replace')
    return ImapMessage(
        uid=uid,
        message_id=(msg.get('Message-Id') or '').strip().strip('<>').strip(),
        subject=(msg.get('Subject') or '').strip(),
        source=source,
    )


def fetch_unread_scholar_alerts() -> list[ImapMessage]:
    """Return every Scholar alert currently in the iCloud INBOX.

    'unread' in the function name is a vestige — we no longer filter on
    \\Seen, since the canonical 'unhandled' signal is INBOX presence
    (handled messages get moved to Deleted Messages by run_scan).
    Each result carries both the IMAP UID (for deletion) and the
    RFC 822 Message-Id (for cross-tool correlation).
    """
    out: list[ImapMessage] = []
    with imap_connect() as conn:
        typ, _ = conn.select('INBOX')
        if typ != 'OK':
            raise RuntimeError('IMAP SELECT INBOX failed')
        uids = _imap_search_from(conn, SCHOLAR_SENDER)
        for uid in uids:
            m = _fetch_one(conn, uid)
            if m:
                out.append(m)
    return out


# ---------- deletion ----------

def _move_uid_set(conn: imaplib.IMAP4_SSL, uid_set: bytes) -> bool:
    """Move a UID set from the currently-selected mailbox to TRASH_FOLDER.

    Tries IMAP MOVE (RFC 6851) first. Falls back to COPY + STORE \\Deleted
    + EXPUNGE for servers that don't advertise MOVE. iCloud is in the
    fallback bucket as of late 2025.

    Mailbox names with spaces (like 'Deleted Messages') MUST be wire-quoted
    or the server returns BAD Parse Error. Python's imaplib doesn't do
    this automatically.
    """
    quoted_folder = f'"{TRASH_FOLDER}"'
    try:
        typ, _ = conn.uid('MOVE', uid_set, quoted_folder)
        if typ == 'OK':
            return True
    except imaplib.IMAP4.error:
        pass  # MOVE not supported; fall through
    # Fallback path
    try:
        typ, _ = conn.uid('COPY', uid_set, quoted_folder)
    except imaplib.IMAP4.error:
        return False
    if typ != 'OK':
        return False
    typ, _ = conn.uid('STORE', uid_set, '+FLAGS', r'(\Deleted)')
    if typ != 'OK':
        return False
    # UID EXPUNGE only removes the specific UIDs, not all flagged-deleted
    # messages. Requires UIDPLUS (iCloud has it).
    try:
        typ, _ = conn.uid('EXPUNGE', uid_set)
    except imaplib.IMAP4.error:
        # Server may not support UID EXPUNGE; fall back to plain EXPUNGE
        typ, _ = conn.expunge()
    return typ == 'OK'


def move_to_trash(uid: bytes) -> bool:
    """Move a single message to the iCloud Deleted Messages mailbox."""
    with imap_connect() as conn:
        typ, _ = conn.select('INBOX')
        if typ != 'OK':
            return False
        return _move_uid_set(conn, uid)


def move_many_to_trash(uids: list[bytes]) -> int:
    """Move multiple messages in a single IMAP session. Returns count moved."""
    if not uids:
        return 0
    with imap_connect() as conn:
        typ, _ = conn.select('INBOX')
        if typ != 'OK':
            return 0
        uid_set = b','.join(uids)
        ok = _move_uid_set(conn, uid_set)
    return len(uids) if ok else 0


# ---------- CLI (smoke test) ----------

def main():
    import argparse
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--list', action='store_true',
                   help='list unread Scholar alerts in iCloud INBOX')
    g.add_argument('--dump-one', action='store_true',
                   help='print the RFC 822 source of the first unread alert')
    g.add_argument('--test-auth', action='store_true',
                   help='verify IMAP auth works (no side effects)')
    args = ap.parse_args()

    if args.test_auth:
        with imap_connect() as conn:
            typ, caps = conn.capability()
            print(f'Authenticated. Server capabilities: {caps}')
        return

    msgs = fetch_unread_scholar_alerts()
    print(f'{len(msgs)} unread Scholar alerts:', file=sys.stderr)
    if args.list:
        for m in msgs:
            uid = m.uid.decode()
            print(f'  uid={uid:<8} msg-id={m.message_id:<60} subject={m.subject[:60]}')
    elif args.dump_one and msgs:
        print(msgs[0].source)


if __name__ == '__main__':
    main()
