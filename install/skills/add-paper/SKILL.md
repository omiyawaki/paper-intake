---
name: add-paper
description: Add an academic paper to Osamu's `glean` library by DOI, arXiv ID, PMID, ISBN, or publisher URL. Use when the user asks something like "add this paper to my library", "add 10.1175/X to glean", "save this arxiv paper", or uses old Bookends wording for the same task. The skill runs the full pipeline: dedup against the existing library, fetch metadata, strip noise (abstract, bogus pages), download PDF when possible, detect supersession against existing preprints, and update the bibmatch index.
---

# Add a paper to glean

The user has a workflow at `~/tools/paper_intake/` that handles adding papers end-to-end. To add by identifier, invoke:

```bash
paper-intake add "<IDENTIFIER>"
```

Accepted identifiers (the worker normalizes them to a DOI):
- bare DOI: `10.1175/JCLI-D-25-0001.1`
- DOI URL: `https://doi.org/10.1175/JCLI-D-25-0001.1`
- arXiv ID: `2401.12345` or `arXiv:2401.12345`
- arXiv URL: `https://arxiv.org/abs/2401.12345`
- publisher landing pages whose host appears in `~/tools/paper_intake/publishers.json` (AMS, EGUsphere, Research Square, etc.)

## What the pipeline does

1. **Normalize** the identifier to a canonical DOI.
2. **Fetch metadata** (title, authors) from CrossRef.
3. **Dedup** against glean (fast path via glean's SQLite index → completes in <1 second for known DOIs).
4. **Add** through glean (the worker shells out to `glean add --quiet`).
5. **Clean up fields**: clear the abstract; strip bogus single-integer page values (e.g. `0`, `5`).
6. **Fetch PDF**. Public publisher URLs (AMS xml→pdf, Copernicus, arXiv, many Unpaywall publishedVersion links) are fetched with a cheap HTTP GET. Chromium is only the fallback for cookie/WAF walls.
   - AMS journals: DOI-only adds resolve the `.xml` landing URL and swap to `.pdf`.
   - Open-access publishers without bot protection: usually work on the direct GET.
   - Cloudflare-protected (Wiley, PNAS, Nature, etc.): blocked. Worker logs `PDF NOT FETCHED`; attach manually afterward via `glean attach <citekey> <path>` if needed.
7. **Supersession check**: if the new entry looks like the journal version of an existing preprint in the library (or vice versa), merge in place to preserve any user-attached notes / citekey / PDF.
8. **Regenerate** the local, git-ignored `library_publishers.md` if any paper was added this run.

## Reading the output

The worker prints a summary line per paper:

```
ADDED        <DOI>   <Title>            (fresh add)
DUPLICATE    <DOI>   <Title>            (already in library)
FAILED_*     <DOI>   <Title>            (something went wrong; see log)
```

Plus follow-up lines per paper:
- `pdf: <filename>` — PDF fetched and attached
- `pdf: NOT FETCHED — tried [...]; fetch manually and \`glean attach\``
- `supersession: merged into existing entry id=<N>` — the just-added entry was merged into a pre-existing preprint
- `supersession: dropped (existing duplicate id=<N>)` — the existing entry won; new entry deleted

If the worker reports `FAILED_UNKNOWN_PUBLISHER`, it has appended a copy-paste prompt to `~/tools/paper_intake/unknown_publishers.log`. Use that prompt to extend `publishers.json`, then re-run.

## Common interactions

- **"add this paper"** + a DOI/arxiv link → run the command.
- **"add 10.1175/X and 10.1038/Y"** → invoke the command once per DOI; the worker handles single papers.
- **"is this paper in my library?"** → don't run `--add`; use the `glean` skill (`glean search`, `glean info`) instead. Adding would still work and report DUPLICATE quickly via the index, but a direct lookup is more honest if the user just wants to check.
- **Logs** for any add live in `~/tools/paper_intake/worker.log`.

## Errors

- "Could not parse <X> as DOI, arXiv ID, or URL" — identifier didn't match any pattern. Ask the user for a DOI or arxiv ID.
- "CrossRef has no metadata for <DOI>" — DOI is malformed or not registered. Verify the DOI exists at `https://doi.org/<DOI>`.
