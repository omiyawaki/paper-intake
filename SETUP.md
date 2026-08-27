# Paper intake workflow — setup

`home` is the sole backend. It runs the poller, publisher and open-access
retrieval, backlog server, digest, inbox watcher, and archive worker. The
Documents-based Glean library remains the source of truth.

Two intake sources, one downstream pipeline:

- **Google Scholar email alerts** — reactive (Mail rule fires worker per alert)
- **Journal RSS/Atom feeds** — active direct polling via custom_poller.py (launchd --tick, conditional GET, per-feed cadence, LLM relevance filter)
- **Direct CLI** (`worker.py --add <doi>` or via the `add-paper` skill for Grok/Cursor)

## Files

```
~/tools/paper_intake/
  resolver.py              DOI extraction; data-driven via publishers.json
  pdf_fetch.py             PDF acquisition via headless Chromium (Playwright)
  worker.py                core add pipeline (--eml / --message-id / --scan / --add)
  relevance_filter.py      LLM-based save|maybe|skip classifier (default: grok only)
  routing.py               shared verdict routing (save/maybe/skip) + journal name helper
  custom_poller.py         active RSS poller (direct feeds.json, conditional GET, cadence)
  cadence.py               per-feed polling cadence logic
  feeds.json               monitored journal RSS/Atom feeds (the source of truth)
  feed_state.json          per-feed last-poll / cadence state (git-ignored)
  build_interests.py       regenerate interests.md from library via Claude CLI
  decisions.py             user-decision capture for the learning loop
  inventory.py             regenerate local library_publishers.md
  publishers.json          per-publisher URL patterns (human-editable)
  interests.md             auto-generated topic profile from library
  interests_context.md     hand-curated philosophical preferences
  decisions.jsonl          append-only log of user save/skip overrides
  review_queue.md          maybe-verdict items awaiting your decision
  fixtures/*.eml           saved sample alerts for dev/regression testing
  worker.log               worker decisions
  custom_poller.log        RSS poller decisions (main one you watch)
  launchd.{out,err}.log    launchd-level stdout/stderr (env / path failures)
  failures.log             emails retained because of errors
  unknown_publishers.log   breadcrumbs for new publishers
  pending_verify.json      queued DOI-verification retries
  pending_verify_gaveup.json entries that exhausted retries
  mail_handler.log         Mail-rule-fired background worker output
  SETUP.md                 this file
```

## Backend host

`install/install.sh` dispatches by `LocalHostName`:

- `home`: installs every backend LaunchAgent.
- `work` or `mm`: removes and disables every retired backend job.
- `mb`: keeps the legacy local frontend role if that machine name is used.

### Archive lane

After deploying on home:

```bash
paper-intake migrate_archive_pending.py   # route existing pile
# restart backlog server launchd so /api/archive-queue is live

./install/install.sh   # installs all home backend jobs
paper-intake archive_worker.py --dry-run
paper-intake archive_worker.py --once
tail -f ~/Library/Logs/paper-intake-archive-worker.stdout.log
```

Queue API: `GET http://127.0.0.1:8765/api/archive-queue`

The installed home launchd job (`com.miyawaki.paperintake.plist`) runs
`custom_poller.py --tick` every 5 minutes. The poller:

1. Reads `feeds.json` (your list of journal RSS/Atom feed URLs + display names).
2. For each feed whose `next_poll_at` is due, does a conditional GET and parses
   new entries.
3. Extracts DOI + metadata (with CrossRef fallback).
4. Runs candidates through the LLM relevance filter (default: grok only).
5. Routes:
   - `save`  → `worker.py --add <doi>`
   - `maybe` → appended to `review_queue.md` for your review
   - `skip`  → logged

Cadence per feed is learned from the publication timestamps you have already
seen (stored in `feed_state.json`). Sleep catch-up works automatically.

```bash
# Force a poll right now
paper-intake custom_poller.py --tick

# Inspect the current schedule for all your feeds
paper-intake custom_poller.py --status

# Recompute cadences from observed history after a while
paper-intake custom_poller.py --learn-cadence
```

## Continuous learning loop

When you accept a `maybe` (via `worker.py --add <doi>`), the worker writes the override to `decisions.jsonl`. To explicitly reject:
```bash
paper-intake decisions reject <doi>
paper-intake decisions show -n 20
```
The relevance filter reads the most recent ~12 decisions on every call as few-shot calibration. To regenerate the topic profile after substantial library growth:
```bash
paper-intake build-interests --bootstrap 3 --cli grok
```
The default CLI is `grok`. Use `--cli claude` if you have Claude installed and prefer it.
`interests_context.md` is hand-curated and never auto-regenerated.

## Dependencies

```bash
~/tools/bringup/bin/setup-python-env.sh
~/tools/bringup/python-env/.pixi/envs/tools/bin/python -m playwright install chromium
```

Paper Intake, Playwright, feedparser, Glean, and their dependencies stay in the
locked Pixi `tools` environment. LaunchAgents run that interpreter directly
through the signed `~/Applications/ToolsPythonRunner.app`, which supplies a
stable macOS privacy identity while keeping Python as a replaceable child
runtime. After installing the app, grant it Full Disk Access once and verify
the actual launchd context with:

```bash
~/tools/bringup/bin/check-python-runtime-migration --launchd-privacy-probe
```

## Scholar alerts: IMAP setup (one-time on home)

Scholar alert intake polls directly via IMAP. Mail.app does not need to be open or even installed.

### iCloud (default)

1. Generate an app-specific password at <https://appleid.apple.com/account/manage> → Sign-In and Security → App-Specific Passwords. Label it `paper_intake`.
2. Store it in the macOS Keychain:
   ```bash
   security add-generic-password -s "paper_intake.imap" \
       -a "omiyawaki@icloud.com" -w "XXXX-XXXX-XXXX-XXXX" -U
   ```
3. Verify auth:
   ```bash
   paper-intake mail_imap.py --test-auth
   ```

### Gmail (environment-variable override)

For Gmail (e.g., `contact.omiyawaki@gmail.com`):

1. Generate a Gmail app password at <https://myaccount.google.com/apppasswords>. Label it `paper_intake`.

2. On **macOS**, store in Keychain with the Gmail address:
   ```bash
   security add-generic-password -s "paper_intake.imap" \
       -a "contact.omiyawaki@gmail.com" -w "XXXX-XXXX-XXXX-XXXX" -U
   ```

3. On **Linux**, write the app password to a 0600 file:
   ```bash
   echo 'XXXX-XXXX-XXXX-XXXX' > ~/.paper_intake_gmail_password
   chmod 0600 ~/.paper_intake_gmail_password
   ```

4. Set environment variables in your shell profile or LaunchAgent plist:
   ```bash
   export PAPER_INTAKE_IMAP_HOST=imap.gmail.com
   export PAPER_INTAKE_IMAP_PORT=993
   export PAPER_INTAKE_IMAP_USER=contact.omiyawaki@gmail.com
   export PAPER_INTAKE_IMAP_TRASH='[Gmail]/Trash'
   export PAPER_INTAKE_IMAP_FOLDERS='INBOX,[Gmail]/Spam'
   # Linux only:
   export PAPER_INTAKE_IMAP_PASSWORD_FILE=~/.paper_intake_gmail_password
   ```

5. Verify auth:
   ```bash
   paper-intake mail_imap.py --test-auth
   ```

The launchd polling job runs `worker.py --scan` (via `custom_poller.py --tick`) every 5 minutes — same cadence as RSS. Scholar alerts arriving via IMAP are pulled, classified, and the glean pipeline runs. Successful messages are moved to the trash folder; failures stay in the scan folders for re-attempt on the next tick.

## Day-to-day use

### The home poller runs automatically

The launchd job ticks every 5 minutes on `home` and handles both RSS and Scholar alerts. Watch `worker.log` and `custom_poller.log` there for activity.

### Manual catch-up of Scholar alerts
```bash
paper-intake worker --scan
```
Add `--dry-run` to preview.

### Add one paper directly by DOI / arXiv ID / URL

```bash
paper-intake add "10.1175/JCLI-D-25-0001.1"
paper-intake add "arXiv:2401.12345"
paper-intake add "https://doi.org/10.1038/s41586-023-06185-3"
```

Goes through the same pipeline as the email-triggered flow: dedup, quick-add, field cleanup, PDF fetch, supersession check, bibmatch sync. There's also an `add-paper` skill installed at `~/.claude/skills/add-paper/` and `~/.grok/skills/add-paper/` so LLM sessions can invoke this when the user asks naturally ("add this paper to my library").

### Process a saved .eml (no Mail interaction, good for tests)

```bash
paper-intake worker --eml fixtures/01.eml --dry-run
```

## What happens to each email

For every message matching the rule, the worker classifies each paper link inside:

| Classification       | Action                                        |
|----------------------|-----------------------------------------------|
| journal, new         | quick-add to glean; clear abstract; strip bogus pages; fetch PDF; supersession check |
| preprint, new        | same as journal — added with preprint marker via DOI prefix |
| duplicate            | no-op (skip — paper already in library)       |
| abstract (EGU etc.)  | skip                                          |
| unknown publisher    | **pause**: breadcrumb written, email retained |
| verify failed (temporary CrossRef lag) | queue for retry, email deleted |
| verify failed (all retries exhausted) | give up to manual review file |

The email is moved to **Deleted Messages** only when every paper inside was handled cleanly (added / duplicate / skipped / queued for retry). Unknown-publisher and hard-failure cases leave the email in the inbox and append to `failures.log`.

## Supersession (preprint → journal merge)

Preprints are added as regular glean entries. When the journal version of the same paper later arrives, the worker detects this and **rewrites the preprint entry's fields in place** with the journal metadata, preserving anything you'd attached to the preprint (citekey, notes, group memberships, downloaded PDF if no journal PDF was fetched). The redundant new entry gets deleted.

Detection (per candidate found by author last-name overlap):

1. **Companion-paper guard**: titles with different "Part I" / "Part II" markers → distinct, never merge.
2. **Reply / erratum guard**: titles starting with "Erratum:", "Comment on", "Reply to" → distinct.
3. **Asymmetric author rule**: the older entry's author surnames must be a subset of the newer entry's. Catches the typical preprint→journal pattern (often gains 0–2 authors during revision).
4. **Title fuzzy similarity** (`difflib.SequenceMatcher` ratio):
   - ≥ 0.50 → same paper
   - < 0.50 → fall back to PDF content comparison
5. **PDF content check** (when both PDFs available): token Jaccard on first ~4 KB of body text. ≥ 0.55 → same paper.
6. **Otherwise**: log "SUPERSESSION REVIEW: ... No action taken" — you decide manually.

Direction:
- New journal version + existing preprint → in-place merge into preprint entry.
- New preprint + existing journal → drop the new preprint (journal wins).
- Both same kind → drop the new one (existing wins; avoids churn).

Performance note: supersession sources candidate citekeys directly from glean's SQLite index by author-surname overlap, so it runs in well under a second regardless of library size.

## PDF fetching

After a successful add, the worker tries to fetch the PDF using a headless Chromium browser via Playwright. The chain (per paper):

1. Build candidate PDF URLs from the publisher (AMS xml→pdf swap, Wiley/AGU `/doi/pdf/`, PNAS `/doi/pdf/`, Nature `/articles/<id>.pdf`).
2. Augment with any direct PDF URLs from Unpaywall.
3. Augment with PDF URLs from CrossRef's `link` field.
4. For each candidate: load the landing page (clears WAF challenges, sets cookies), then fetch the PDF via the browser's session.
5. Validate it's a real PDF (`%PDF-` magic, ≥ 20 KB).
6. Save to `~/Library/Caches/paper_intake/pdf-staging/<Title>.pdf`, then hand off to glean via `glean attach` (move=True), which relocates the file into `~/Documents/glean/attachments/`.

PDF fetch failure is **non-fatal** — the reference is still added, the email still deletes. The worker logs `PDF NOT FETCHED for <DOI>: tried=[...]. Fetch manually and run \`glean attach <citekey> <path>\`.` so you can pick those up by hand.

### Known coverage

| Publisher    | Headless chain works? | Notes                                          |
|--------------|-----------------------|------------------------------------------------|
| AMS journals | ✓ (xml→pdf via Chromium) | AWS WAF challenge clears with landing-first |
| Wiley/AGU    | ✗ (Cloudflare blocks) | Fetch manually and `glean attach`             |
| PNAS         | ✗ (Cloudflare blocks) | Same — fetch manually and `glean attach`      |
| Nature       | unknown (no sample yet) |                                              |

OA journals without bot protection (eLife, Frontiers, Copernicus-final-publications) generally work. Cloudflare-protected publishers will need manual handling.

## When an unknown publisher shows up

`unknown_publishers.log` grows with a breadcrumb entry per unseen publisher. Each entry includes a **copy-paste prompt** ready to drop into a new Claude Code session. That session will read `publishers.json` and `resolver.py`, work out the right regex + DOI template for the new publisher, validate against CrossRef, commit the entry, and re-run the worker.

## Testing after edits

The handler is compiled from source:
```bash
osacompile -o ~/Library/Application\ Scripts/com.apple.mail/scholar_alerts_handler.scpt \
           ~/Library/Application\ Scripts/com.apple.mail/scholar_alerts_handler.applescript
```

For rapid iteration without waiting for a real alert, move an old alert back to INBOX and use Mail's **Message → Apply Rules** (⌃⌘L) — that re-fires the rule deterministically. Note: moving a message between mailboxes does NOT auto-fire the rule; Apply Rules is required.
