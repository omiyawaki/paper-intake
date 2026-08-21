# paper_intake

Automates getting academic papers into glean from multiple sources, with an LLM-based relevance filter that decides what's worth saving. `home` is the sole backend for polling, publisher and open-access retrieval, the backlog API, digests, and the archive lane. Older paywalled papers that miss the publisher path are handed to the archive worker for Sci-Hub, LibGen, and Anna's Archive retrieval.

## Sources

| Trigger | Mechanism |
|---|---|
| Google Scholar email alerts | launchd ticks every 5 min, polls iCloud INBOX directly via IMAP without a Mail.app dependency; routes new alerts through the worker |
| Journal RSS feeds | launchd same tick, polls per-feed-cadence with conditional GET; runs items through LLM relevance filter before the worker |
| Manual / LLM CLI | `worker.py --add <DOI \| arXiv ID \| URL>`, or via the `add-paper` skill |

All three converge on the same `_process_paper` pipeline: classify → dedup (against glean's index) → quick-add to glean → strip noise (abstract, bogus pages) → fetch PDF → supersession check → inventory regen.

If DOI extraction succeeds but CrossRef verification temporarily 404s, the worker queues the item in `pending_verify.json` and retries later with exponential backoff instead of leaving the source alert in the inbox forever. Exhausted retries move to `pending_verify_gaveup.json` for manual review.

## Relevance filter

For RSS items and any future source that needs filtering, an LLM classifies papers as `save`, `maybe`, or `skip`. The default configuration uses only Grok (xAI CLI, sandboxed read-only). Legacy backends (Claude, Codex, Gemini) remain available for backward compatibility but are no longer required.

To use multiple backends for consensus voting, pass `--backend-allowlist grok,claude` (or any combination). Majority wins. Ties / save-vs-skip disagreements demote to `maybe` for human review.

The filter reads two profile files:

- `interests.md`: auto-generated topic profile. Regenerate it from the library with `build_interests.py --cli grok`.
- `interests_context.md`: hand-curated philosophical preferences. Do not auto-regenerate this file.

User decisions on `maybe` items are captured in `decisions.jsonl` and replayed as few-shot calibration in subsequent filter calls.

## Layout

```
worker.py              core add pipeline
resolver.py            DOI extraction, normalization, CrossRef metadata
pdf_fetch.py           headless Chromium PDF acquisition (publisher / OA)
archive_mirrors.py     live Sci-Hub / LibGen / Anna's Archive mirror discovery
archive_fetch.py       home-side archive PDF downloaders
archive_worker.py      home LaunchAgent: drain the local archive queue → /attach
migrate_archive_pending.py  one-shot: route existing backlog to archive
supersession.py        preprint→journal merge logic
retry_queue.py         delayed re-check queue for not-yet-indexed DOIs
publishers.json        URL→DOI patterns (data-driven, editable)
inventory.py           regenerate library_publishers.md
build_interests.py     regenerate interests.md from library via LLM (default: grok)
relevance_filter.py    LLM-based consensus classifier (default: grok only)
routing.py             shared save/maybe/skip + journal name helpers (used by poller)
custom_poller.py       active direct RSS poller (feeds.json + conditional GET + cadence)
cadence.py             per-feed poll cadence learning
feeds.json             list of monitored journal RSS/Atom feeds (edit freely)
decisions.py           user-decision capture (CLI: accept / reject / show)
eval_filter.py         labeled-set evaluation harness for the filter
recover_state.py       rebuild feed_state.json from live feed contents
deploy.sh              rsync code/config to the home backend without runtime state

interests.md           auto-generated
interests_context.md   hand-curated
library_publishers.md  local generated DOI-prefix inventory (git-ignored)

install/
  com.miyawaki.paperintake.plist      home launchd polling job
  mb/*.plist                          legacy local-frontend plists for mb only
  home/*.plist                        backlog, digest, inbox, and archive jobs
  skills/add-paper/SKILL.md           LLM skill for Grok/Cursor/Claude
  install.sh                          installs by host role
```

## PDF acquisition lanes

1. **Publisher / OA:** `glean add` and `glean backfill-pdfs` call `pdf_fetch.py` on `home`.
2. On first miss, if publication year ≤ current year − 1 → mark `archive_pending` in `pdf_backlog.json`.
3. **Archive:** `archive_worker.py` polls the colocated loopback API, tries Sci-Hub for articles or LibGen for books and chapters, then Anna's Archive, and posts the PDF to the local `/attach` endpoint.

Mirror lists are refreshed from sci-hub.pub and open-slum.org (with static seed fallbacks).

## Install on a new machine

```bash
git clone <repo> ~/tools/paper_intake
cd ~/tools/paper_intake
~/tools/bringup/bin/setup-python-env.sh
~/tools/bringup/python-env/.pixi/envs/tools/bin/python -m playwright install chromium
./install/install.sh
```

Then per `SETUP.md`:
- Edit `interests_context.md` to your preferences
- Generate first `interests.md`: `paper-intake build-interests --bootstrap 3 --cli grok`

Only `home` should run the backend LaunchAgents. Running the installer on
`work` or `mm` removes and disables the retired jobs.

## Known machine-specific paths

The code currently has hardcoded paths under `/Users/miyawaki/`. To port to another username, search-and-replace those paths or set up symlinks.

See `SETUP.md` for full operational details.
