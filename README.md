# paper_intake

Automates getting academic papers into glean from multiple sources, with an LLM-based relevance filter that decides what's worth saving. The active **publisher** backend runs on `work` so institutional PDF fetches originate from Union's network. Older paywalled papers that miss the publisher path are handed to a **home** archive worker (Sci-Hub / LibGen / Anna's Archive) because campus blacklists those hosts.

## Sources

| Trigger | Mechanism |
|---|---|
| Google Scholar email alerts | launchd ticks every 5 min, polls iCloud INBOX directly via IMAP without a Mail.app dependency; routes new alerts through the worker |
| Journal RSS feeds | launchd same tick, polls per-feed-cadence with conditional GET; runs items through 4-LLM council relevance filter before the worker |
| Manual / Claude Code | `worker.py --add <DOI \| arXiv ID \| URL>`, or via the `add-paper` skill |

All three converge on the same `_process_paper` pipeline: classify → dedup (against glean's index) → quick-add to glean → strip noise (abstract, bogus pages) → fetch PDF → supersession check → inventory regen.

If DOI extraction succeeds but CrossRef verification temporarily 404s, the worker queues the item in `pending_verify.json` and retries later with exponential backoff instead of leaving the source alert in the inbox forever. Exhausted retries move to `pending_verify_gaveup.json` for manual review.

## Relevance filter

For RSS items and any future source that needs filtering, four LLMs vote in parallel (the "council"):

- Claude (Sonnet/Haiku) via `claude --print` (Max subscription)
- Codex via `codex exec` (OpenAI subscription)
- Gemini via `agy --print` (Google Antigravity CLI)
- Grok via `grok -p` (xAI / local ~/.grok CLI, sandboxed read-only)

Majority wins. Ties / save-vs-skip disagreements demote to `maybe` for human review. The filter reads two profile files:

- `interests.md`: auto-generated topic profile. Regenerate it from the library with `build_interests.py`.
- `interests_context.md`: hand-curated philosophical preferences. Do not auto-regenerate this file.

User decisions on `maybe` items are captured in `decisions.jsonl` and replayed as few-shot calibration in subsequent filter calls.

## Layout

```
worker.py              core add pipeline
resolver.py            DOI extraction, normalization, CrossRef metadata
pdf_fetch.py           headless Chromium PDF acquisition (publisher / OA)
archive_mirrors.py     live Sci-Hub / LibGen / Anna's Archive mirror discovery
archive_fetch.py       home-side archive PDF downloaders
archive_worker.py      home LaunchAgent: drain work archive queue → /attach
migrate_archive_pending.py  one-shot: route existing backlog to archive
supersession.py        preprint→journal merge logic
retry_queue.py         delayed re-check queue for not-yet-indexed DOIs
publishers.json        URL→DOI patterns (data-driven, editable)
inventory.py           regenerate library_publishers.md
build_interests.py     regenerate interests.md from library
relevance_filter.py    4-LLM (claude+codex+gemini+grok) consensus classifier
routing.py             shared save/maybe/skip + journal name helpers (used by poller)
custom_poller.py       active direct RSS poller (feeds.json + conditional GET + cadence)
cadence.py             per-feed poll cadence learning
feeds.json             list of monitored journal RSS/Atom feeds (edit freely)
decisions.py           user-decision capture (CLI: accept / reject / show)
eval_filter.py         labeled-set evaluation harness for the filter
recover_state.py       rebuild feed_state.json from live feed contents
deploy.sh              rsync code/config to the backend host work without runtime state

interests.md           auto-generated
interests_context.md   hand-curated
library_publishers.md  local generated DOI-prefix inventory (git-ignored)

install/
  com.miyawaki.paperintake.plist      work-only launchd polling job
  mm/*.plist                          legacy backend plists, installed on work
  mb/*.plist                          legacy local-frontend plists for mb only
  home/*.plist                        home-only archive worker
  skills/add-paper/SKILL.md           Claude Code skill
  install.sh                          installs by host role
```

## PDF acquisition lanes

1. **work (publisher / OA):** `glean add` / `glean backfill-pdfs` → `pdf_fetch.py` (institutional IP).
2. On first miss, if publication year ≤ current year − 1 → mark `archive_pending` in `pdf_backlog.json`.
3. **home (archive):** `archive_worker.py` polls `http://work…:8765/api/archive-queue`, tries Sci-Hub (articles) or LibGen (books/chapters), then Anna's Archive, POSTs PDF to work `/attach`.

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
- Generate first `interests.md`: `paper-intake build-interests --bootstrap 3`

Only `work` should run the publisher backend LaunchAgents. Running the
installer on `home` installs the archive worker and disables stale
publisher-backend jobs.

## Known machine-specific paths

The code currently has hardcoded paths under `/Users/miyawaki/`. To port to another username, search-and-replace those paths or set up symlinks.

See `SETUP.md` for full operational details.
