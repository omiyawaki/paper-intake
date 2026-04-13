# Paper intake workflow — setup

Two intake sources, one downstream pipeline:

- **Google Scholar email alerts** — reactive (Mail rule fires worker per alert)
- **NetNewsWire RSS feeds** — polling (launchd runs reader every 60 min, filtered by 3-LLM consensus before invoking worker)
- **Direct CLI** (`worker.py --add <doi>` or via the `add-paper` Claude skill)

## Files

```
~/Documents/Work/tools/paper_intake/
  resolver.py              DOI extraction; data-driven via publishers.json
  pdf_fetch.py             PDF acquisition via headless Chromium (Playwright)
  worker.py                core add pipeline (--eml / --message-id / --scan / --add)
  relevance_filter.py      LLM-based save|maybe|skip classifier (3-LLM consensus)
  nnw_reader.py            poll NetNewsWire DB and route through filter → worker
  build_interests.py       regenerate interests.md from library via Claude CLI
  decisions.py             user-decision capture for the learning loop
  inventory.py             regenerate library_publishers.md
  publishers.json          per-publisher URL patterns (human-editable)
  interests.md             auto-generated topic profile from library
  interests_context.md     hand-curated philosophical preferences
  decisions.jsonl          append-only log of user save/skip overrides
  review_queue.md          maybe-verdict items awaiting your decision
  nnw_processed.json       state file: NNW article id → filter verdict
  fixtures/*.eml           saved sample alerts for dev/regression testing
  worker.log               worker decisions
  nnw_reader.log           NNW reader decisions
  launchd.{out,err}.log    launchd-level stdout/stderr (env / path failures)
  failures.log             emails retained because of errors
  unknown_publishers.log   breadcrumbs for new publishers
  mail_handler.log         Mail-rule-fired background worker output
  SETUP.md                 this file
```

## RSS pipeline (NetNewsWire)

A launchd agent at `~/Library/LaunchAgents/com.miyawaki.paperintake.plist` runs `nnw_reader.py --scan` every 60 minutes. The reader:

1. Reads unread articles from NNW's iCloud-account SQLite DB (read-only).
2. Extracts DOI + abstract + authors (falls back to CrossRef when contentHTML is sparse, e.g. AMS feeds).
3. Runs each through the 3-LLM consensus relevance filter.
4. Routes verdicts:
   - `save` → `worker.py --add <doi>` (full Bookends pipeline)
   - `maybe` → appended to `review_queue.md` with reasoning + one-line accept command
   - `skip` → logged, no further action
5. Tracks processed article IDs in `nnw_processed.json`.

```bash
# Force a scan now (e.g., after editing interests files)
python3 ~/Documents/Work/tools/paper_intake/nnw_reader.py --scan

# Stop or restart the polling agent
launchctl unload ~/Library/LaunchAgents/com.miyawaki.paperintake.plist
launchctl load -w ~/Library/LaunchAgents/com.miyawaki.paperintake.plist
```

## Continuous learning loop

When you accept a `maybe` (via `worker.py --add <doi>`), the worker writes the override to `decisions.jsonl`. To explicitly reject:
```bash
python3 ~/Documents/Work/tools/paper_intake/decisions.py reject <doi>
python3 ~/Documents/Work/tools/paper_intake/decisions.py show -n 20
```
The relevance filter reads the most recent ~12 decisions on every call as few-shot calibration. To regenerate the topic profile after substantial library growth:
```bash
python3 ~/Documents/Work/tools/paper_intake/build_interests.py --bootstrap 3
```
`interests_context.md` is hand-curated and never auto-regenerated.

## Dependencies

```bash
pip3 install playwright
/usr/bin/python3 -m playwright install chromium

~/Library/Application Scripts/com.apple.mail/
  scholar_alerts_handler.applescript   source (for editing)
  scholar_alerts_handler.scpt          compiled (Mail loads this)
```

## One-time Mail rule setup

The AppleScript handler is already installed. You need to create the Mail rule once via the GUI — this is the only piece that cannot be automated.

1. Open Mail.app → **Mail > Settings > Rules**.
2. Click **Add Rule**.
3. Fill in:
   - **Description**: `Google Scholar Alerts`
   - **If any of the following conditions are met**:
     - `From` `contains` `scholaralerts-noreply@google.com`
   - **Perform the following actions**:
     - `Run AppleScript` → select `scholar_alerts_handler.scpt`
4. Click **OK**. If Mail asks whether to apply the rule to existing messages, say **Don't Apply** (use `worker.py --scan` for backfill instead).

The rule fires on every new Scholar alert that arrives thereafter.

## Day-to-day use

### Let the rule run automatically

As long as Mail.app is running and checking IMAP, new Scholar alerts are processed reactively — no action needed. Watch `worker.log` to see what happened.

### Backfill (manual catch-up)

If Mail was closed when alerts arrived, or you just enabled the rule:
```bash
python3 ~/Documents/Work/tools/paper_intake/worker.py --scan
```
Add `--dry-run` first if you want to preview.

### Process a single message by id

```bash
python3 ~/Documents/Work/tools/paper_intake/worker.py --message-id 18705
```

### Add one paper directly by DOI / arXiv ID / URL

```bash
python3 ~/Documents/Work/tools/paper_intake/worker.py --add "10.1175/JCLI-D-25-0001.1"
python3 ~/Documents/Work/tools/paper_intake/worker.py --add "arXiv:2401.12345"
python3 ~/Documents/Work/tools/paper_intake/worker.py --add "https://doi.org/10.1038/s41586-023-06185-3"
```

Goes through the same pipeline as the email-triggered flow: dedup, quick-add, field cleanup, PDF fetch, supersession check, bibmatch sync. There's also a Claude Code skill at `~/.claude/skills/add-paper/` so any session can invoke this when the user asks naturally ("add this paper to my library").

### Process a saved .eml (no Mail interaction, good for tests)

```bash
python3 ~/Documents/Work/tools/paper_intake/worker.py --eml fixtures/01.eml --dry-run
```

## What happens to each email

For every message matching the rule, the worker classifies each paper link inside:

| Classification       | Action                                        |
|----------------------|-----------------------------------------------|
| journal, new         | quick-add to Bookends; clear abstract; strip bogus pages; fetch PDF; supersession check |
| preprint, new        | same as journal — added with preprint marker via DOI prefix |
| duplicate            | no-op (skip — paper already in library)       |
| abstract (EGU etc.)  | skip                                          |
| unknown publisher    | **pause**: breadcrumb written, email retained |
| verify failed        | skip with warning, email retained             |

The email is moved to **Deleted Messages** only when every paper inside was handled cleanly (added / duplicate / skipped). Any failure leaves the email in the inbox and appends to `failures.log`.

## Supersession (preprint → journal merge)

Preprints are added as regular Bookends entries. When the journal version of the same paper later arrives, the worker detects this and **rewrites the preprint entry's fields in place** with the journal metadata, preserving anything you'd attached to the preprint (citekey, notes, group memberships, downloaded PDF if no journal PDF was fetched). The redundant new entry gets deleted.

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

Performance note: supersession runs in under 1 second by sourcing candidates from the bibmatch JSON index (`/Users/miyawaki/Documents/Work/reviews/tools/library_index.json`) instead of querying Bookends one record at a time. The worker keeps the index current by appending each newly-added entry incrementally, so supersession lookups always see worker-added papers. A full bibmatch rebuild is only needed to pick up papers you added to Bookends *manually* (outside the worker). The worker logs a warning if the index file's overall update timestamp is more than 30 days old; rebuild via `python3 /Users/miyawaki/Documents/Work/reviews/tools/bibmatch.py index`.

## PDF fetching

After a successful add, the worker tries to fetch the PDF using a headless Chromium browser via Playwright. The chain (per paper):

1. Build candidate PDF URLs from the publisher (AMS xml→pdf swap, Wiley/AGU `/doi/pdf/`, PNAS `/doi/pdf/`, Nature `/articles/<id>.pdf`).
2. Augment with any direct PDF URLs from Unpaywall.
3. Augment with PDF URLs from CrossRef's `link` field.
4. For each candidate: load the landing page (clears WAF challenges, sets cookies), then fetch the PDF via the browser's session.
5. Validate it's a real PDF (`%PDF-` magic, ≥ 20 KB).
6. Save to `~/Library/Mobile Documents/iCloud~com~sonnysoftware~bot/Documents/Attachments/<Title>.pdf` and set the publication's `attachments` property.

PDF fetch failure is **non-fatal** — the reference is still added, the email still deletes. The worker logs `PDF NOT FETCHED for <DOI>: tried=[...]. Fetch manually via Bookends > Get PDF > From Internet.` so you can pick those up by hand.

### Known coverage

| Publisher    | Headless chain works? | Notes                                          |
|--------------|-----------------------|------------------------------------------------|
| AMS journals | ✓ (xml→pdf via Chromium) | AWS WAF challenge clears with landing-first |
| Wiley/AGU    | ✗ (Cloudflare blocks) | Bookends' Get PDF > From Internet works       |
| PNAS         | ✗ (Cloudflare blocks) | Same — fetch manually via Bookends            |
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
