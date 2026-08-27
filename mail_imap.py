"""iCloud / Gmail IMAP client for paper_intake.

Bypasses Mail.app entirely: connects over TLS, searches for unread messages
from Google Scholar Alerts, fetches the full RFC 822 source, and moves handled
messages to the trash folder.

Configuration is environment-driven with iCloud defaults for backward
compatibility. Override via PAPER_INTAKE_IMAP_* env vars for Gmail or other
IMAP servers. See SETUP.md for details.

Credentials: the app-specific password is read from PAPER_INTAKE_IMAP_PASSWORD_FILE
(first line of a 0600 file, Linux-friendly) or macOS Keychain. The password is
NEVER stored in this repo or in logs.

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

# Configuration with environment variable overrides.
# Defaults preserve existing iCloud setup when env vars are unset.
IMAP_HOST = os.getenv('PAPER_INTAKE_IMAP_HOST', 'imap.mail.me.com')
IMAP_PORT = int(os.getenv('PAPER_INTAKE_IMAP_PORT', '993'))
IMAP_USER = os.getenv('PAPER_INTAKE_IMAP_USER', 'omiyawaki@icloud.com')
TRASH_FOLDER = os.getenv('PAPER_INTAKE_IMAP_TRASH', 'Deleted Messages')

# Folders to scan for Scholar alerts (comma-separated in env var).
_folders_env = os.getenv('PAPER_INTAKE_IMAP_FOLDERS')
SCAN_FOLDERS = tuple(_folders_env.split(',')) if _folders_env else ('INBOX', 'Junk')

KEYCHAIN_SERVICE = os.getenv('PAPER_INTAKE_IMAP_KEYCHAIN_SERVICE', 'paper_intake.imap')
SCHOLAR_SENDER = 'scholaralerts-noreply@google.com'


# ---------- credentials ----------

def _get_app_password() -> str:
    """Fetch the app-specific password.

    Priority:
    1. If PAPER_INTAKE_IMAP_PASSWORD_FILE is set, read the first line
       of that file (expected to be mode 0600).
    2. Otherwise, use macOS Keychain lookup via `security`.

    Password is NEVER logged or written to disk by this module.
    """
    password_file = os.getenv('PAPER_INTAKE_IMAP_PASSWORD_FILE')
    if password_file:
        try:
            with open(password_file, 'r') as f:
                password = f.readline().strip()
            if not password:
                raise RuntimeError(
                    f'Password file {password_file} is empty or unreadable.'
                )
            return password
        except OSError as e:
            raise RuntimeError(
                f'Cannot read password file {password_file}: {e}'
            ) from e
    
    # macOS Keychain fallback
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
    """Open an authenticated IMAP connection. Caller is responsible for
    selecting a mailbox. Uses configured IMAP_HOST, IMAP_PORT, IMAP_USER."""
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
    uid: bytes                 # IMAP UID, stable within source_folder only
    source_folder: str         # which mailbox this message lives in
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


def _fetch_one(conn: imaplib.IMAP4_SSL, uid: bytes,
               source_folder: str) -> Optional[ImapMessage]:
    # BODY.PEEK[] is the modern alternative to RFC822 and is more reliable
    # on some servers (notably iCloud, which returns an empty FETCH response
    # for plain RFC822 in some configurations). PEEK avoids setting \\Seen.
    typ, data = conn.uid('FETCH', uid, '(BODY.PEEK[])')
    if typ != 'OK' or not data or data[0] is None:
        return None
    body_bytes = None
    for item in data:
        if isinstance(item, tuple) and len(item) >= 2:
            body_bytes = item[1]
            break
    if not body_bytes:
        return None
    msg = email.message_from_bytes(body_bytes, policy=policy.default)
    return ImapMessage(
        uid=uid,
        source_folder=source_folder,
        message_id=(msg.get('Message-Id') or '').strip().strip('<>').strip(),
        subject=(msg.get('Subject') or '').strip(),
        source=body_bytes.decode('utf-8', errors='replace'),
    )


def _quote_folder(name: str) -> str:
    """Wire-quote a mailbox name. iCloud rejects unquoted names with
    spaces (e.g. 'Deleted Messages') with BAD Parse Error."""
    return f'"{name}"'


def fetch_unread_scholar_alerts() -> list[ImapMessage]:
    """Return every Scholar alert currently in any scanned folder.

    Scans all folders in SCAN_FOLDERS. For iCloud, this is INBOX and Junk
    (iCloud's spam filter sometimes drops Scholar alerts into Junk). For Gmail,
    this is typically INBOX and [Gmail]/Spam. The canonical 'unhandled' signal
    is presence in one of these folders (handled messages get MOVE'd to
    TRASH_FOLDER by run_scan).

    Each result carries source_folder so we can re-select the right
    mailbox before deleting.
    """
    out: list[ImapMessage] = []
    with imap_connect() as conn:
        for folder in SCAN_FOLDERS:
            typ, _ = conn.select(_quote_folder(folder))
            if typ != 'OK':
                # Folder doesn't exist on this account — silently skip.
                continue
            for uid in _imap_search_from(conn, SCHOLAR_SENDER):
                m = _fetch_one(conn, uid, source_folder=folder)
                if m:
                    out.append(m)
    return out


# ---------- deletion ----------

def _move_uid_set(conn: imaplib.IMAP4_SSL, uid_set: bytes) -> bool:
    """Move a UID set from the currently-selected mailbox to TRASH_FOLDER.

    Tries IMAP MOVE (RFC 6851) first. Falls back to COPY + STORE \\Deleted
    + EXPUNGE for servers that don't advertise MOVE. iCloud is in the
    fallback bucket as of late 2025.
    """
    quoted_folder = _quote_folder(TRASH_FOLDER)
    try:
        typ, _ = conn.uid('MOVE', uid_set, quoted_folder)
        if typ == 'OK':
            return True
    except imaplib.IMAP4.error:
        pass  # MOVE not supported; fall through
    # COPY + flag + EXPUNGE fallback
    try:
        typ, _ = conn.uid('COPY', uid_set, quoted_folder)
    except imaplib.IMAP4.error:
        return False
    if typ != 'OK':
        return False
    typ, _ = conn.uid('STORE', uid_set, '+FLAGS', r'(\Deleted)')
    if typ != 'OK':
        return False
    try:
        typ, _ = conn.uid('EXPUNGE', uid_set)
    except imaplib.IMAP4.error:
        typ, _ = conn.expunge()
    return typ == 'OK'


def move_messages_to_trash(messages: list[ImapMessage]) -> int:
    """Move a heterogeneous batch of messages (potentially from multiple
    source folders) to TRASH_FOLDER. Returns count moved successfully.

    Groups by source_folder so we re-select once per folder rather than
    once per message.
    """
    if not messages:
        return 0
    by_folder: dict[str, list[bytes]] = {}
    for m in messages:
        by_folder.setdefault(m.source_folder, []).append(m.uid)
    moved = 0
    with imap_connect() as conn:
        for folder, uids in by_folder.items():
            typ, _ = conn.select(_quote_folder(folder))
            if typ != 'OK':
                continue
            uid_set = b','.join(uids)
            if _move_uid_set(conn, uid_set):
                moved += len(uids)
    return moved


# Legacy aliases — kept for backwards compatibility with anything that
# imports the old names. Prefer move_messages_to_trash for new code.
def move_many_to_trash(uids: list[bytes]) -> int:
    """Deprecated: assumes all UIDs are in INBOX."""
    if not uids:
        return 0
    fakes = [ImapMessage(uid=u, source_folder='INBOX', message_id='',
                         subject='', source='') for u in uids]
    return move_messages_to_trash(fakes)


def move_to_trash(uid: bytes) -> bool:
    """Deprecated: assumes UID is in INBOX."""
    return move_many_to_trash([uid]) == 1


# ---------- CLI (smoke test) ----------

def main():
    import argparse
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--list', action='store_true',
                   help='list unread Scholar alerts')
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
