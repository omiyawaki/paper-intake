---
name: add-paper
description: Add an academic paper to Osamu's Bookends library by DOI, arXiv ID, PMID, ISBN, or publisher URL. Use when the user asks something like "add this paper to my library", "add 10.1175/X to bookends", "save this arxiv paper", or shares a DOI/arxiv link with the intent to file it. The skill runs the full pipeline: dedup against the existing library, fetch metadata, strip noise (abstract, bogus pages), download PDF when possible, detect supersession against existing preprints, and update the bibmatch index.
---

# Add a paper to Bookends

The user has a workflow at `~/Documents/Work/tools/paper_intake/` that handles adding papers end-to-end. To add by identifier, invoke:

```bash
/usr/bin/python3 ~/Documents/Work/tools/paper_intake/worker.py --add "<IDENTIFIER>"
```

Accepted identifiers (the worker normalizes them to a DOI):
- bare DOI: `10.1175/JCLI-D-25-0001.1`
- DOI URL: `https://doi.org/10.1175/JCLI-D-25-0001.1`
- arXiv ID: `2401.12345` or `arXiv:2401.12345`
- arXiv URL: `https://arxiv.org/abs/2401.12345`
- publisher landing pages whose host appears in `~/Documents/Work/tools/paper_intake/publishers.json` (AMS, EGUsphere, Research Square, etc.)

## What the pipeline does

1. **Normalize** the identifier to a canonical DOI.
2. **Fetch metadata** (title, authors) from CrossRef.
3. **Dedup** against Bookends (fast path via the bibmatch index → completes in <1 second for known DOIs).
4. **Quick-add** to Bookends (uses Bookends' own DOI/arXiv import).
5. **Clean up fields**: clear the abstract; strip bogus single-integer page values (e.g. `0`, `5`).
6. **Fetch PDF** via headless Chromium. Coverage:
   - AMS journals (xml→pdf swap): works.
   - Open-access publishers without bot protection: usually works.
   - Cloudflare-protected (Wiley, PNAS, Nature, etc.): blocked. Worker logs `PDF NOT FETCHED` so the user can grab it manually via `Bookends > References > Get PDF > From Internet`.
   - For an `--add` invocation specifically, the AMS xml→pdf swap path is **not exercised** (it requires the AMS landing URL, which the email flow has but `--add` doesn't). AMS adds via this skill will fall through to "fetch manually".
7. **Supersession check**: if the new entry looks like the journal version of an existing preprint in the library (or vice versa), merge in place to preserve any user-attached notes / citekey / PDF.
8. **Sync** the bibmatch index incrementally and regenerate `library_publishers.md`.

## Reading the output

The worker prints a summary line per paper:

```
ADDED        <DOI>   <Title>            (fresh add)
DUPLICATE    <DOI>   <Title>            (already in library)
FAILED_*     <DOI>   <Title>            (something went wrong; see log)
```

Plus follow-up lines per paper:
- `pdf: <filename>` — PDF fetched and attached
- `pdf: NOT FETCHED — tried [...]; fetch manually via Bookends`
- `supersession: merged into existing entry id=<N>` — the just-added entry was merged into a pre-existing preprint
- `supersession: dropped (existing duplicate id=<N>)` — the existing entry won; new entry deleted

If the worker reports `FAILED_UNKNOWN_PUBLISHER`, it has appended a copy-paste prompt to `~/Documents/Work/tools/paper_intake/unknown_publishers.log`. Use that prompt to extend `publishers.json`, then re-run.

## Common interactions

- **"add this paper"** + a DOI/arxiv link → run the command.
- **"add 10.1175/X and 10.1038/Y"** → invoke the command once per DOI; the worker handles single papers.
- **"is this paper in my library?"** → don't run `--add`; use the `bookends` skill (`sql search` for the DOI or title) instead. Adding would still work and report DUPLICATE quickly via the bibmatch index, but a direct lookup is more honest if the user just wants to check.
- **Logs** for any add live in `~/Documents/Work/tools/paper_intake/worker.log`.

## Errors

- "Could not parse <X> as DOI, arXiv ID, or URL" — identifier didn't match any pattern. Ask the user for a DOI or arxiv ID.
- "CrossRef has no metadata for <DOI>" — DOI is malformed or not registered. Verify the DOI exists at `https://doi.org/<DOI>`.
